"""The public API for the bus map. Each path returns JSON.

GET /buses              every bus's latest position and lateness
GET /arrivals?stop=ID   the next buses due at a stop, with predicted times
"""

import json
import os
import tempfile
import time

import boto3

import schedule

BUCKET = "pitt-bus-data-deep-2026"
LIVE_KEY = "live/buses.json"
STATE_KEY = "live/tracker_state.json"
DB_KEY = "static/schedule.db"

# Lambda can only write files under its temporary folder.
DB_PATH = os.path.join(tempfile.gettempdir(), "schedule.db")

s3 = boto3.client("s3")
db = None       # opened on first use, reused while the function stays warm


def respond(status, body):
    """Build the reply in the shape Lambda expects for a web request."""
    if not isinstance(body, str):
        body = json.dumps(body)
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": body,
    }


def read_text(key):
    """Read a file from the bucket as text."""
    return s3.get_object(Bucket=BUCKET, Key=key)["Body"].read().decode("utf-8")


def get_db():
    """Return the schedule database, downloading it if needed."""
    global db
    if db is None:
        if not os.path.exists(DB_PATH):
            s3.download_file(BUCKET, DB_KEY, DB_PATH)
        db = schedule.open_db(DB_PATH)
    return db


def arrivals(stop_id):
    """The reply for GET /arrivals?stop=ID."""
    if not stop_id:
        return respond(400, {"error": "give a stop, for example /arrivals?stop=26"})

    database = get_db()
    found = database.execute(
        "SELECT stop_name FROM stops WHERE stop_id = ?", (stop_id,)
    ).fetchone()
    if found is None:
        return respond(404, {"error": "no such stop"})

    state = json.loads(read_text(STATE_KEY))
    now = time.time()
    return respond(200, {
        "stop": {"id": stop_id, "name": found[0]},
        "as_of": int(now),
        "arrivals": schedule.next_arrivals(database, stop_id, now, state),
    })


def lambda_handler(event, context):
    path = event.get("rawPath", "/")
    query = event.get("queryStringParameters") or {}

    if path == "/buses":
        return respond(200, read_text(LIVE_KEY))

    if path == "/arrivals":
        return arrivals(query.get("stop"))

    return respond(404, {"error": "not found"})