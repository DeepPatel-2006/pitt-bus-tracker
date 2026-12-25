"""Turn PRT's GTFS timetable files into small files for the web page,
and into a schedule database for the cloud functions."""

import json
import sqlite3
from pathlib import Path

import pandas as pd

GTFS_FOLDER = "gtfs"
OUTPUT_FOLDER = "web/data"          # map files, served with the web page
DB_PATH = "data/schedule.db"        # timetable database, uploaded to S3 later
KEEP_EVERY = 5                      # keep every 5th point of each route line


# ---------------------------------------------------------------------------
# A1: map files
# ---------------------------------------------------------------------------

def build_stops(gtfs_folder, output_folder):
    """Write stops.json: every stop's id, name and position."""
    stops = pd.read_csv(
        Path(gtfs_folder) / "stops.txt",
        usecols=["stop_id", "stop_name", "stop_lat", "stop_lon"],
        dtype={"stop_id": str},
    )
    stops = stops.rename(columns={
        "stop_id": "id",
        "stop_name": "name",
        "stop_lat": "lat",
        "stop_lon": "lon",
    })
    stops.to_json(Path(output_folder) / "stops.json", orient="records")
    return len(stops)


def build_routes(gtfs_folder, output_folder):
    """Write routes.json: every route's id, names and colour."""
    routes = pd.read_csv(
        Path(gtfs_folder) / "routes.txt",
        usecols=["route_id", "route_short_name", "route_long_name", "route_color"],
        dtype={"route_id": str, "route_short_name": str, "route_color": str},
    )
    routes = routes.rename(columns={
        "route_id": "id",
        "route_short_name": "short_name",
        "route_long_name": "long_name",
        "route_color": "color",
    })
    routes.to_json(Path(output_folder) / "routes.json", orient="records")
    return len(routes)


def choose_shapes(gtfs_folder):
    """Pick the most used path for each route in each direction.

    Returns a table with route_id, direction_id, shape_id and trips (the
    number of trips that follow that path).
    """
    trips = pd.read_csv(
        Path(gtfs_folder) / "trips.txt",
        usecols=["route_id", "direction_id", "shape_id"],
        dtype={"route_id": str, "shape_id": str},
    )

    # Count how many trips use each shape.
    counts = (
        trips.groupby(["route_id", "direction_id", "shape_id"])
             .size()
             .reset_index(name="trips")
    )

    # Keep the shape with the most trips for each route and direction.
    return (
        counts.sort_values("trips", ascending=False)
              .drop_duplicates(subset=["route_id", "direction_id"])
              .sort_values(["route_id", "direction_id"])
    )


def build_shapes(gtfs_folder, output_folder, chosen, keep_every):
    """Write shapes.json: for each route, the lines to draw on the map.

    The file maps route id to a list of lines; each line is a list of
    [lat, lon] points. Returns (points before thinning, points after).
    """
    points = pd.read_csv(
        Path(gtfs_folder) / "shapes.txt",
        usecols=["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"],
        dtype={"shape_id": str},
    )

    # Keep only the shapes we chose, with each shape's points in order.
    points = points[points["shape_id"].isin(chosen["shape_id"])]
    points = points.sort_values(["shape_id", "shape_pt_sequence"])
    points_before = len(points)

    # Thin: keep every Nth point of each shape, and always its last point.
    position = points.groupby("shape_id").cumcount()
    last_position = points.groupby("shape_id")["shape_id"].transform("size") - 1
    points = points[(position % keep_every == 0) | (position == last_position)]

    # Five decimal places is about one metre.
    points = points.round({"shape_pt_lat": 5, "shape_pt_lon": 5})

    # Attach each shape's route, then build {route: [line, line]}.
    points = points.merge(chosen[["route_id", "shape_id"]], on="shape_id")
    lines_by_route = {}
    for (route_id, shape_id), line in points.groupby(["route_id", "shape_id"], sort=False):
        coordinates = line[["shape_pt_lat", "shape_pt_lon"]].values.tolist()
        lines_by_route.setdefault(route_id, []).append(coordinates)

    with open(Path(output_folder) / "shapes.json", "w") as f:
        json.dump(lines_by_route, f, separators=(",", ":"))

    return points_before, len(points)


# ---------------------------------------------------------------------------
# A2: schedule database
# ---------------------------------------------------------------------------

def build_schedule_db(gtfs_folder, db_path):
    """Write schedule.db: the timetable as a SQLite database with indexes.

    Returns (number of stop-time rows, number of trips).
    """
    gtfs = Path(gtfs_folder)
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    Path(db_path).unlink(missing_ok=True)       # start from an empty file
    db = sqlite3.connect(db_path)

    # When each trip is due at each stop. Times are stored as seconds since
    # midnight so they can be compared and sorted as numbers.
    stop_times = pd.read_csv(
        gtfs / "stop_times.txt",
        usecols=["trip_id", "arrival_time", "stop_id", "stop_sequence"],
        dtype={"trip_id": str, "stop_id": str},
    )
    parts = stop_times["arrival_time"].str.split(":", expand=True).astype(int)
    stop_times["arrival_secs"] = parts[0] * 3600 + parts[1] * 60 + parts[2]
    stop_times = stop_times.drop(columns="arrival_time")
    stop_times.to_sql("stop_times", db, index=False)

    # Which route, direction and service each trip belongs to.
    trips = pd.read_csv(
        gtfs / "trips.txt",
        usecols=["trip_id", "route_id", "service_id", "direction_id", "trip_headsign"],
        dtype={"trip_id": str, "route_id": str, "service_id": str},
    )
    trips.to_sql("trips", db, index=False)

    # Where each stop is, and what it is called.
    stops = pd.read_csv(
        gtfs / "stops.txt",
        usecols=["stop_id", "stop_name", "stop_lat", "stop_lon"],
        dtype={"stop_id": str},
    )
    stops.to_sql("stops", db, index=False)

    # Which services run on which days.
    calendar = pd.read_csv(gtfs / "calendar.txt", dtype=str)
    calendar.to_sql("calendar", db, index=False)
    calendar_dates = pd.read_csv(gtfs / "calendar_dates.txt", dtype=str)
    calendar_dates.to_sql("calendar_dates", db, index=False)

    # Indexes: these are what make lookups fast.
    db.execute("CREATE INDEX by_stop ON stop_times (stop_id, arrival_secs)")
    db.execute("CREATE INDEX by_trip ON stop_times (trip_id, stop_sequence)")
    db.execute("CREATE INDEX trips_by_id ON trips (trip_id)")
    db.execute("CREATE INDEX stops_by_id ON stops (stop_id)")
    db.commit()
    db.close()

    return len(stop_times), len(trips)


# ---------------------------------------------------------------------------
# Run everything
# ---------------------------------------------------------------------------

def main():
    Path(OUTPUT_FOLDER).mkdir(parents=True, exist_ok=True)

    count = build_stops(GTFS_FOLDER, OUTPUT_FOLDER)
    print(count, "stops written")

    count = build_routes(GTFS_FOLDER, OUTPUT_FOLDER)
    print(count, "routes written")

    chosen = choose_shapes(GTFS_FOLDER)
    print(len(chosen), "shapes chosen")

    before, after = build_shapes(GTFS_FOLDER, OUTPUT_FOLDER, chosen, KEEP_EVERY)
    print(f"{before} route points thinned to {after}")

    rows, trips = build_schedule_db(GTFS_FOLDER, DB_PATH)
    print(f"schedule.db written: {rows} stop times, {trips} trips")


if __name__ == "__main__":
    main()
