"""Measure how late PRT buses run, and test simple lateness forecasts.

Reads bus position snapshots (saved by the collector Lambda) and the GTFS
schedule, works out when each bus reached each stop, and compares that with
the timetable.
"""

import json
from pathlib import Path

import pandas as pd

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

SNAPSHOT_FOLDER = "data/raw"
GTFS_FOLDER = "gtfs"

MAX_DISTANCE_M = 100        # a bus this close to a stop counts as "at the stop"
MAX_LATE_MIN = 30           # anything beyond this is treated as a bad match

METRES_PER_DEG_LAT = 111_320    # the same everywhere on Earth
METRES_PER_DEG_LON = 84_700     # at Pittsburgh's latitude (about 40.44 degrees)

LOCAL_TIMEZONE = "America/New_York"


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def load_snapshots(folder):
    """Read every snapshot file under a folder into one table of bus sightings."""
    rows = []
    for path in Path(folder).rglob("*.json"):
        with open(path) as f:
            rows.extend(json.load(f))
    return pd.DataFrame(rows)


def load_schedule(gtfs_folder, trip_ids):
    """Load the timetable for the given trips, with each stop's name and location.

    Returns one row per scheduled stop of each trip.
    """
    stop_times = pd.read_csv(
        Path(gtfs_folder) / "stop_times.txt",
        usecols=["trip_id", "arrival_time", "stop_id", "stop_sequence"],
        dtype={"trip_id": str, "stop_id": str},
    )
    stops = pd.read_csv(
        Path(gtfs_folder) / "stops.txt",
        usecols=["stop_id", "stop_name", "stop_lat", "stop_lon"],
        dtype={"stop_id": str},
    )

    # The file covers every trip on every day; keep only the trips we saw.
    stop_times = stop_times[stop_times["trip_id"].isin(trip_ids)]

    return stop_times.merge(stops, on="stop_id")


# ---------------------------------------------------------------------------
# Matching buses to stops
# ---------------------------------------------------------------------------

def add_distance(pairs):
    """Add a distance_m column: metres between the bus and the stop in each row."""
    east_west = (pairs["lon"] - pairs["stop_lon"]) * METRES_PER_DEG_LON
    north_south = (pairs["lat"] - pairs["stop_lat"]) * METRES_PER_DEG_LAT
    pairs["distance_m"] = (east_west ** 2 + north_south ** 2) ** 0.5
    return pairs


def find_nearest_stops(buses, schedule):
    """For each sighting, find the closest stop on that bus's trip.

    Returns one row per sighting, with the stop's details and distance_m.
    """
    # Pair every sighting with every stop on its trip.
    pairs = schedule.merge(buses, on="trip_id")
    pairs = add_distance(pairs)

    # Sort so the closest stop comes first, then keep the first row per sighting.
    return pairs.sort_values("distance_m").drop_duplicates(
        subset=["vehicle_id", "reported_at"]
    )


def keep_sightings_at_stops(nearest, max_distance_m):
    """Keep only the sightings where the bus is within max_distance_m of its stop."""
    return nearest[nearest["distance_m"] <= max_distance_m].copy()



def drop_backward_stops(arrivals):
    """Drop arrivals where a trip appears to go back to an earlier stop."""
    arrivals = arrivals.sort_values(["trip_id", "reported_at"])
    highest_so_far = arrivals.groupby("trip_id")["stop_sequence"].cummax()
    return arrivals[arrivals["stop_sequence"] >= highest_so_far]

# ---------------------------------------------------------------------------
# Lateness
# ---------------------------------------------------------------------------

def add_seconds_since_midnight(at_stop):
    """Add bus_secs and sched_secs: both times as seconds since local midnight."""
    # The bus reports Unix time in UTC; convert it to Pittsburgh local time.
    local = pd.to_datetime(
        at_stop["reported_at"], unit="s", utc=True
    ).dt.tz_convert(LOCAL_TIMEZONE)
    at_stop["bus_secs"] = (
        local.dt.hour * 3600 + local.dt.minute * 60 + local.dt.second
    )

    # The schedule gives local time as text, such as "14:51:48".
    parts = at_stop["arrival_time"].str.split(":", expand=True).astype(int)
    at_stop["sched_secs"] = parts[0] * 3600 + parts[1] * 60 + parts[2]

    return at_stop


def find_arrivals(at_stop):
    """Reduce sightings to one arrival per trip per stop, with late_min added.

    A bus waiting at a stop is seen there several times; the earliest sighting
    is its arrival. late_min is positive when the bus is late.
    """
    at_stop = add_seconds_since_midnight(at_stop)

    arrivals = (
        at_stop.sort_values("reported_at")
               .drop_duplicates(subset=["trip_id", "stop_id"])
               .copy()
    )
    arrivals["late_min"] = (arrivals["bus_secs"] - arrivals["sched_secs"]) / 60
    return arrivals


def remove_outliers(arrivals, max_late_min):
    """Drop arrivals whose lateness is too extreme to be real, and order them.

    The result is sorted by trip and then by stop order, ready for forecasting.
    """
    clean = arrivals[arrivals["late_min"].abs() <= max_late_min].copy()
    return clean.sort_values(["trip_id", "stop_sequence"])


# ---------------------------------------------------------------------------
# Forecasting
# ---------------------------------------------------------------------------

def test_forecast(clean, stops_ahead, fraction):
    """Test the forecast "lateness in stops_ahead stops = fraction x lateness now".

    fraction=1 assumes the bus keeps its whole delay; fraction=0 assumes it
    will be on time. Returns (average error in minutes, number of tests).
    """
    # The lateness seen stops_ahead rows earlier in the same trip.
    earlier_lateness = clean.groupby("trip_id")["late_min"].shift(stops_ahead)
    has_guess = earlier_lateness.notna()

    actual = clean["late_min"][has_guess]
    guess = fraction * earlier_lateness[has_guess]

    error = (actual - guess).abs().mean()
    return error, int(has_guess.sum())


# ---------------------------------------------------------------------------
# Run everything
# ---------------------------------------------------------------------------

def main():
    # 1. Load the data.
    buses = load_snapshots(SNAPSHOT_FOLDER)
    print(len(buses), "sightings")
    print(buses["trip_id"].nunique(), "different trips")

    schedule = load_schedule(GTFS_FOLDER, buses["trip_id"])
    print(len(schedule), "scheduled stops for those trips")

    # 2. Work out which stop each bus was at.
    nearest = find_nearest_stops(buses, schedule)
    at_stop = keep_sightings_at_stops(nearest, MAX_DISTANCE_M)
    print(len(nearest), "sightings with a nearest stop")
    print(len(at_stop), "of those are at a stop")

    # 3. Work out how late each arrival was.
    arrivals = find_arrivals(at_stop)
    print(len(arrivals), "arrivals (one per trip per stop)")
    print(arrivals["late_min"].describe())

    # 3. Work out how late each arrival was.
    arrivals = find_arrivals(at_stop)
    print(len(arrivals), "arrivals (one per trip per stop)")
    print(arrivals["late_min"].describe())

    arrivals = drop_backward_stops(arrivals)
    print(len(arrivals), "arrivals after dropping backward jumps")
    print(arrivals["late_min"].describe())

    # 4. Test the forecasts.
    clean = remove_outliers(arrivals, MAX_LATE_MIN)
    # 4. Test the forecasts.
    clean = remove_outliers(arrivals, MAX_LATE_MIN)
    for stops_ahead in [1, 5, 10]:
        for fraction in [0, 0.25, 0.5, 0.75, 1]:
            error, tests = test_forecast(clean, stops_ahead, fraction)
            if fraction == 0:
                print(f"\n{stops_ahead} stops ahead ({tests} tests)")
            print(f"  keep {fraction:.0%} of current lateness: off by {error:.2f} min")


if __name__ == "__main__":
    main()