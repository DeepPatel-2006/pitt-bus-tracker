import json
from datetime import datetime, timezone

import boto3
import requests
from google.transit import gtfs_realtime_pb2

URL = "https://truetime.portauthority.org/gtfsrt-bus/vehicles"
BUCKET = "pitt-bus-data-deep-2026"

s3 = boto3.client("s3")


def lambda_handler(event, context):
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

    now = datetime.now(timezone.utc)
    key = now.strftime("raw/%Y/%m/%d/%H%M%S.json")
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(rows))

    # Also overwrite the "latest" file that the map reads.
    latest = {"updated_at": int(now.timestamp()), "buses": rows}
    s3.put_object(
        Bucket=BUCKET,
        Key="live/buses.json",
        Body=json.dumps(latest),
        ContentType="application/json",
    )

    return {"saved": len(rows), "key": key}