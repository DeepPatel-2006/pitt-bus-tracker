import requests
from google.transit import gtfs_realtime_pb2
from datetime import datetime, timezone
import json

import boto3

URL = "https://truetime.portauthority.org/gtfsrt-bus/vehicles"


response = requests.get(URL, timeout = 10)

feed = gtfs_realtime_pb2.FeedMessage()
feed.ParseFromString(response.content)

print(response.status_code)
print(len(response.content))
print(len(feed.entity), "Veihcles")

# print(feed.entity[0])
route_id_dict = {}

rows = []

for entity in feed.entity:
    
    v = entity.vehicle
    if not v.trip.route_id:
        continue

    rows.append({
        "vehicle_id": v.vehicle.id,
        "route_id": v.trip.route_id,
        "trip_id": v.trip.trip_id,
        "lat": v.position.latitude,
        "lon": v.position.longitude,
        "speed": v.position.speed,
        "bearing": v.position.bearing,
        "reported_at": v.timestamp
    })

now = datetime.now(timezone.utc)

BUCKET = "pitt-bus-data-deep-2026"

key = now.strftime("raw/%Y/%m/%d/%H%M%S.json")

s3 = boto3.client("s3")
s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(rows))

print(f"saved {len(rows)} buses to s3://{BUCKET}/{key}")