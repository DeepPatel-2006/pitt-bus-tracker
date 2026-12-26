"""The collector. Runs every minute on AWS Lambda.

1. Downloads the position of every PRT bus and saves it as a snapshot.
2. Runs the tracker to work out each bus's latest stop and lateness.
3. Overwrites live/buses.json, the file the map reads.
"""

import gzip
import json
import os
import tempfile
from datetime import datetime, timezone

import boto3
import requests
from google.transit import gtfs_realtime_pb2

import tracker

URL = "https://truetime.portauthority.org/gtfsrt-bus/vehicles"
PREDICTIONS_URL = "https://truetime.portauthority.org/gtfsrt-bus/trips"
BUCKET = "pitt-bus-data-deep-2026"

DB_KEY = "static/schedule.db"               # the timetable, uploaded by you
STATE_KEY = "live/tracker_state.json"       # the tracker's memory
LIVE_KEY = "live/buses.json"                # what the map reads

# Lambda can only write files under its temporary folder.
DB_PATH = os.path.join(tempfile.gettempdir(), "schedule.db")

s3 = boto3.client("s3")

# Lambda keeps these between runs while the function stays "warm", so the
# timetable is downloaded and the state is loaded only on a cold start.
lookup = None
state = None


def fetch_buses():
    """Download PRT's live feed and return one dictionary per bus on a trip."""
    response = requests.get(URL, timeout=10)
    response.raise_for_status()

    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(response.content)

    rows = []
    for entity in feed.entity:
        v = entity.vehicle
        if not v.trip.trip_id:
            continue
        rows.append({
            "vehicle_id": v.vehicle.id,
            "route_id": v.trip.route_id,
            "trip_id": v.trip.trip_id,
            "lat": v.position.latitude,
            "lon": v.position.longitude,
            "speed": v.position.speed,
            "bearing": v.position.bearing,
            "reported_at": v.timestamp,
        })
    return rows


def get_lookup():
    """Return the schedule lookup, downloading the timetable if needed."""
    global lookup
    if lookup is None:
        if not os.path.exists(DB_PATH):
            s3.download_file(BUCKET, DB_KEY, DB_PATH)
        lookup = tracker.ScheduleLookup(DB_PATH)
    return lookup


def get_state():
    """Return the tracker's memory, loading it from S3 if needed."""
    global state
    if state is None:
        try:
            saved = s3.get_object(Bucket=BUCKET, Key=STATE_KEY)
            state = json.loads(saved["Body"].read())
        except s3.exceptions.NoSuchKey:
            state = {}                      # first ever run: nothing remembered
    return state


def add_lateness(rows):
    """Run the tracker on this snapshot and add its results to each bus.

    Each bus whose trip is being tracked gains stop_name, stop_sequence,
    late_min and stop_reached_at (when it reached that stop). Returns how many
    buses gained them.
    """
    current = get_state()
    tracker.update(current, rows, get_lookup())
    s3.put_object(Bucket=BUCKET, Key=STATE_KEY, Body=json.dumps(current))

    tracked = 0
    for row in rows:
        record = current.get(row["trip_id"])
        if record is None:
            continue
        row["stop_name"] = record["stop_name"]
        row["stop_sequence"] = record["stop_sequence"]
        row["late_min"] = record["late_min"]
        row["stop_reached_at"] = record["reported_at"]
        tracked += 1
    return tracked


def save_predictions(now):
    """Download PRT's predicted arrival times and save them, compressed.

    Each prediction is stored as [trip_id, stop_sequence, stop_id,
    predicted arrival (Unix time)]. Returns how many were saved.
    """
    response = requests.get(PREDICTIONS_URL, timeout=10)
    response.raise_for_status()

    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(response.content)

    predictions = []
    for entity in feed.entity:
        if not entity.HasField("trip_update"):
            continue
        trip_id = entity.trip_update.trip.trip_id
        for update in entity.trip_update.stop_time_update:
            if not update.arrival.time:
                continue                    # no predicted time for this stop
            predictions.append([
                trip_id,
                update.stop_sequence,
                update.stop_id,
                update.arrival.time,
            ])

    body = json.dumps(
        {"fetched_at": int(now.timestamp()), "predictions": predictions},
        separators=(",", ":"),
    )
    key = now.strftime("predictions/%Y/%m/%d/%H%M%S.json.gz")
    s3.put_object(Bucket=BUCKET, Key=key, Body=gzip.compress(body.encode("utf-8")))
    return len(predictions)


def lambda_handler(event, context):
    rows = fetch_buses()

    # 1. Save the raw snapshot first. This is the part that can never be
    #    redone later, so nothing below is allowed to stop it.
    now = datetime.now(timezone.utc)
    key = now.strftime("raw/%Y/%m/%d/%H%M%S.json")
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(rows))

    # 2. Work out lateness. If this fails, log it and carry on: the map still
    #    gets positions, just without lateness.
    tracked = 0
    try:
        tracked = add_lateness(rows)
    except Exception as error:
        print("Tracker failed:", repr(error))

    # 3. Overwrite the "latest" file that the map reads.
    latest = {"updated_at": int(now.timestamp()), "buses": rows}
    s3.put_object(
        Bucket=BUCKET,
        Key=LIVE_KEY,
        Body=json.dumps(latest),
        ContentType="application/json",
    )

    # 4. Save PRT's own predictions. Done last, and allowed to fail, so it
    #    can never hold up the snapshot or the map.
    predictions = 0
    try:
        predictions = save_predictions(now)
    except Exception as error:
        print("Saving predictions failed:", repr(error))

    return {
        "saved": len(rows),
        "key": key,
        "with_lateness": tracked,
        "predictions": predictions,
    }
