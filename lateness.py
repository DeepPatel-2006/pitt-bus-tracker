import json
from pathlib import Path
import pandas as pd

rows = []

for path in Path("data/raw").rglob("*.json"):
    with open(path) as f:
        rows.extend(json.load(f))

buses = pd.DataFrame(rows)

print(len(buses), "rows")
print(buses["trip_id"].nunique(), "different trips")
print(buses.head())


stop_times = pd.read_csv(
    "gtfs/stop_times.txt",
    usecols = ["trip_id", "arrival_time", "stop_id", "stop_sequence"],
    dtype = {"trip_id": str, "stop_id": str},
)
stops = pd.read_csv(
    "gtfs/stops.txt",
    usecols=["stop_id", "stop_name", "stop_lat", "stop_lon"],
    dtype={"stop_id": str},
)


stop_times = stop_times[stop_times["trip_id"].isin(buses["trip_id"])]

schedule = stop_times.merge(stops, on = "stop_id")

print(len(schedule))
print(schedule.head())

pairs = schedule.merge(buses, on = "trip_id" )

print(len(pairs))
print(pairs.columns.tolist())

north_south = ((pairs["lon"] - pairs["stop_lon"]) * 84700) ** 2
east_west = ((pairs["lat"] - pairs["stop_lat"]) * 111320) ** 2
pairs["distance_m"] = (north_south + east_west) ** 0.5
pairs.sort_values



nearest = (pairs.sort_values("distance_m").drop_duplicates(["vehicle_id", "reported_at"]))

at_stop = nearest[nearest["distance_m"] <= 100]
print(pairs["distance_m"].describe())

print(len(nearest), "sightings with a nearest stop")
print(len(at_stop), "of those are at a stop")
print(nearest["distance_m"].describe())

at_stop = at_stop.copy()

local = pd.to_datetime(at_stop["reported_at"], unit="s", utc=True).dt.tz_convert("America/New_York")
at_stop["bus_secs"] = local.dt.hour * 3600 + local.dt.minute * 60 + local.dt.second

parts = at_stop["arrival_time"].str.split(":", expand=True).astype(int)
at_stop["sched_secs"] = parts[0] * 3600 + parts[1] * 60 + parts[2]

arrivals = (
    at_stop.sort_values("reported_at").drop_duplicates(["trip_id", "stop_id"]).copy()
)

arrivals["late_min"] = (arrivals["bus_secs"] - arrivals["sched_secs"]) / 60

clean = arrivals[arrivals["late_min"].abs() <= 30].copy()

clean = clean.sort_values(["trip_id", "stop_sequence"])
print(len(at_stop), "sightings at a stop")
print(len(arrivals), "arrivals (one per trip per stop)")
print(arrivals["late_min"].describe())

for stops_ahead in [1, 5, 10]:
    predicted = clean.groupby("trip_id")["late_min"].shift(stops_ahead)
    has_guess = predicted.notna()

    actual = clean["late_min"][has_guess]
    guess = predicted[has_guess]

    print(f"\n{stops_ahead} stops ahead ({has_guess.sum()} tests)")
    for fraction in [0, 0.25, 0.5, 0.75, 1]:
        error = (actual - fraction * guess).abs().mean()
        print(f"  keep {fraction:.0%} of current lateness: off by {error:.2f} min")