"""Timetable lookups against schedule.db.

build_static.py writes the database; the functions here read it. This is the
module the API will use to answer questions about the schedule.
"""

import sqlite3
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

DB_PATH = "data/schedule.db"

# calendar.txt has one column per weekday, in this order (Monday = 0).
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday",
            "friday", "saturday", "sunday"]

SERVICE_ADDED = "1"         # exception_type values in calendar_dates.txt
SERVICE_REMOVED = "2"

LOCAL_TZ = ZoneInfo("America/New_York")
DAY_S = 24 * 3600

LOOK_AHEAD_S = 60 * 60          # show buses due within the next hour
LOOK_BACK_S = 30 * 60           # a bus this overdue may still be on its way
JUST_LEFT_S = 60                # keep a bus predicted up to a minute ago
UNTRACKED_GRACE_S = 2 * 60      # an untracked bus this overdue is dropped

METRES_PER_DEG_LAT = 111_320    # the same everywhere on Earth
METRES_PER_DEG_LON = 84_700     # at Pittsburgh's latitude (about 40.44 degrees)
WALK_RADIUS_M = 400             # how far someone will walk to or from a stop
WALK_M_PER_MIN = 80             # an ordinary walking pace
MAX_NEARBY_STOPS = 8
MAX_TRIP_OPTIONS = 5


def open_db(db_path=DB_PATH):
    """Open the schedule database."""
    return sqlite3.connect(db_path)


def services_running(db, day):
    """Return the set of service_ids that run on a date.

    day is a datetime.date. A trip runs on that date if its service_id is in
    the returned set.
    """
    day_text = day.strftime("%Y%m%d")           # the format the tables use
    weekday = WEEKDAYS[day.weekday()]           # for example "friday"

    # 1. The weekly pattern: services that run on this weekday, and whose
    #    date range includes this date.
    rows = db.execute(
        f"SELECT service_id FROM calendar "
        f"WHERE {weekday} = '1' AND start_date <= ? AND end_date >= ?",
        (day_text, day_text),
    )
    services = {service_id for (service_id,) in rows}

    # 2. The exceptions for this exact date: holidays and special days.
    rows = db.execute(
        "SELECT service_id, exception_type FROM calendar_dates WHERE date = ?",
        (day_text,),
    )
    for service_id, exception_type in rows:
        if exception_type == SERVICE_ADDED:
            services.add(service_id)
        elif exception_type == SERVICE_REMOVED:
            services.discard(service_id)

    return services


def predict(scheduled_at, stop_sequence, record, now):
    """When a bus is expected at a stop, given what the tracker knows.

    record is the tracker's latest record for the trip, or None. Returns
    (predicted_at, late_min, live), or None if the bus has already passed the
    stop or there is no sign of it.
    """
    if record is not None:
        if record["stop_sequence"] >= stop_sequence:
            return None                     # the bus has already passed this stop
        late_min = record["late_min"]
        predicted_at = scheduled_at + late_min * 60
        if predicted_at < now - JUST_LEFT_S:
            # Overdue even after its known delay: it is running later still,
            # so the soonest it can arrive is now.
            predicted_at = now
        return predicted_at, late_min, True

    if scheduled_at < now - UNTRACKED_GRACE_S:
        return None                         # no sign of it and already overdue
    return scheduled_at, None, False


def next_arrivals(db, stop_id, now, state):
    """Return the buses due at a stop soon, soonest first.

    now is a Unix timestamp. state is the tracker's memory (trip_id -> latest
    record), used to predict: a bus is expected at its scheduled time plus
    however late it was at the last stop it reached. A trip the tracker has
    not placed is shown at its scheduled time.

    Each result is a dictionary with route_id, headsign, trip_id,
    scheduled_at and predicted_at (Unix timestamps), minutes_away, late_min
    (None if not tracked) and live (True if the prediction uses the tracker).
    """
    local_now = datetime.fromtimestamp(now, LOCAL_TZ)
    today = local_now.date()

    arrivals = []
    # A timetable day can run past midnight (times of 24:00:00 and later), so
    # look at yesterday's timetable as well as today's.
    for service_day in (today - timedelta(days=1), today):
        services = sorted(services_running(db, service_day))
        if not services:
            continue
        midnight = datetime.combine(service_day, time(0, 0), LOCAL_TZ).timestamp()
        now_secs = now - midnight           # seconds since that day's midnight
        marks = ",".join("?" * len(services))

        rows = db.execute(
            f"SELECT s.trip_id, s.stop_sequence, s.arrival_secs, "
            f"       t.route_id, t.trip_headsign "
            f"FROM stop_times s JOIN trips t ON t.trip_id = s.trip_id "
            f"WHERE s.stop_id = ? AND s.arrival_secs BETWEEN ? AND ? "
            f"  AND t.service_id IN ({marks}) "
            # Leave out trips that end here: nobody can board them.
            f"  AND s.stop_sequence < (SELECT MAX(stop_sequence) FROM stop_times "
            f"                         WHERE trip_id = s.trip_id)",
            [stop_id, now_secs - LOOK_BACK_S, now_secs + LOOK_AHEAD_S] + services,
        )

        for trip_id, stop_sequence, arrival_secs, route_id, headsign in rows:
            scheduled_at = midnight + arrival_secs
            record = state.get(trip_id)
            prediction = predict(scheduled_at, stop_sequence, record, now)
            if prediction is None:
                continue
            predicted_at, late_min, live = prediction

            if predicted_at > now + LOOK_AHEAD_S:
                continue

            arrivals.append({
                "route_id": route_id,
                "headsign": headsign,
                "trip_id": trip_id,
                "scheduled_at": int(scheduled_at),
                "predicted_at": int(predicted_at),
                "minutes_away": max(0, round((predicted_at - now) / 60)),
                "late_min": late_min,
                "live": live,
            })

    arrivals.sort(key=lambda arrival: arrival["predicted_at"])
    return arrivals


def nearby_stops(db, lat, lon, radius_m=WALK_RADIUS_M, limit=MAX_NEARBY_STOPS):
    """Return the stops within radius_m of a point, nearest first.

    Each is a dictionary with stop_id, name, lat, lon and distance_m.
    """
    # First let the database discard everything outside a square around the
    # point, then measure the real distance to what is left.
    lat_margin = radius_m / METRES_PER_DEG_LAT
    lon_margin = radius_m / METRES_PER_DEG_LON
    rows = db.execute(
        "SELECT stop_id, stop_name, stop_lat, stop_lon FROM stops "
        "WHERE stop_lat BETWEEN ? AND ? AND stop_lon BETWEEN ? AND ?",
        (lat - lat_margin, lat + lat_margin, lon - lon_margin, lon + lon_margin),
    )

    found = []
    for stop_id, name, stop_lat, stop_lon in rows:
        east_west = (stop_lon - lon) * METRES_PER_DEG_LON
        north_south = (stop_lat - lat) * METRES_PER_DEG_LAT
        distance = (east_west ** 2 + north_south ** 2) ** 0.5
        if distance <= radius_m:
            found.append({
                "stop_id": stop_id,
                "name": name,
                "lat": stop_lat,
                "lon": stop_lon,
                "distance_m": round(distance),
            })

    found.sort(key=lambda stop: stop["distance_m"])
    return found[:limit]


def direct_trips(db, origin_stops, destination_stops, now, state):
    """Return buses that go from near the origin to near the destination.

    origin_stops and destination_stops come from nearby_stops. A trip
    qualifies if it calls at one of the origin stops and, later on the same
    trip, at one of the destination stops, so buses going the wrong way are
    never offered. Only buses the rider can still walk to are included.

    Results are sorted by when the rider would reach the destination. Each is
    a dictionary with route_id, headsign, trip_id, board and alight (stop_id,
    name, walk_m), depart_at, arrive_at and scheduled_depart_at (Unix
    timestamps), leave_in_min, ride_min, late_min and live.
    """
    if not origin_stops or not destination_stops:
        return []

    origins = {stop["stop_id"]: stop for stop in origin_stops}
    destinations = {stop["stop_id"]: stop for stop in destination_stops}
    origin_marks = ",".join("?" * len(origins))
    destination_marks = ",".join("?" * len(destinations))

    local_now = datetime.fromtimestamp(now, LOCAL_TZ)
    today = local_now.date()

    best = {}       # trip_id -> its best option so far
    for service_day in (today - timedelta(days=1), today):
        services = sorted(services_running(db, service_day))
        if not services:
            continue
        midnight = datetime.combine(service_day, time(0, 0), LOCAL_TZ).timestamp()
        now_secs = now - midnight
        service_marks = ",".join("?" * len(services))

        # a is the stop where the rider boards, b where they get off.
        rows = db.execute(
            f"SELECT a.trip_id, a.stop_id, a.stop_sequence, a.arrival_secs, "
            f"       b.stop_id, b.arrival_secs, t.route_id, t.trip_headsign "
            f"FROM stop_times a "
            f"JOIN stop_times b ON b.trip_id = a.trip_id "
            f"                 AND b.stop_sequence > a.stop_sequence "
            f"JOIN trips t ON t.trip_id = a.trip_id "
            f"WHERE a.stop_id IN ({origin_marks}) "
            f"  AND a.arrival_secs BETWEEN ? AND ? "
            f"  AND b.stop_id IN ({destination_marks}) "
            f"  AND t.service_id IN ({service_marks})",
            list(origins) + [now_secs - LOOK_BACK_S, now_secs + LOOK_AHEAD_S]
            + list(destinations) + services,
        )

        for (trip_id, board_id, board_sequence, board_secs,
             alight_id, alight_secs, route_id, headsign) in rows:
            board = origins[board_id]
            alight = destinations[alight_id]
            walk_m = board["distance_m"] + alight["distance_m"]

            # A trip can match several pairs of stops; keep the one with the
            # least walking.
            if trip_id in best and best[trip_id]["walk_m"] <= walk_m:
                continue

            scheduled_depart_at = midnight + board_secs
            prediction = predict(scheduled_depart_at, board_sequence,
                                 state.get(trip_id), now)
            if prediction is None:
                continue
            depart_at, late_min, live = prediction

            # Can the rider reach the stop before the bus leaves?
            walk_to_stop_s = board["distance_m"] / WALK_M_PER_MIN * 60
            if depart_at < now + walk_to_stop_s:
                continue

            # Assume the bus keeps the same delay to the destination.
            arrive_at = midnight + alight_secs + (depart_at - scheduled_depart_at)
            walk_from_stop_s = alight["distance_m"] / WALK_M_PER_MIN * 60

            best[trip_id] = {
                "route_id": route_id,
                "headsign": headsign,
                "trip_id": trip_id,
                "board": {"stop_id": board_id, "name": board["name"],
                          "walk_m": board["distance_m"]},
                "alight": {"stop_id": alight_id, "name": alight["name"],
                           "walk_m": alight["distance_m"]},
                "scheduled_depart_at": int(scheduled_depart_at),
                "depart_at": int(depart_at),
                "arrive_at": int(arrive_at),
                "leave_in_min": max(0, int((depart_at - walk_to_stop_s - now) // 60)),
                "ride_min": max(1, round((arrive_at - depart_at) / 60)),
                "late_min": late_min,
                "live": live,
                "walk_m": walk_m,
                "there_at": int(arrive_at + walk_from_stop_s),
            }

    options = sorted(best.values(), key=lambda option: option["there_at"])
    return options[:MAX_TRIP_OPTIONS]


if __name__ == "__main__":
    db = open_db()
    today = date.today()
    print(today.strftime("%A %d %B %Y"), "->", sorted(services_running(db, today)))
