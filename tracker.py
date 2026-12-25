"""Track each bus forward through its stops, one snapshot at a time.

For every trip the tracker remembers the last stop the bus reached. When a new
snapshot arrives it checks only the next few stops, so it is fast and it cannot
match a stop the bus has already passed.

This module uses only Python's standard library, so it can run inside the
collector Lambda. It reads the timetable from schedule.db.
"""

import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

MAX_DISTANCE_M = 100        # a bus this close to a stop counts as "at the stop"
STOPS_TO_LOOK_AHEAD = 5     # after stop N, look for the bus at stops N+1 to N+5
RESYNC_AFTER_S = 300        # no match for this long: search all later stops
MAX_FIRST_MATCH_LATE_MIN = 30   # when placing a bus from scratch, ignore stops
                                # scheduled more than this far from now
FORGET_AFTER_S = 1800       # drop a trip that has not reached a stop for this long

METRES_PER_DEG_LAT = 111_320    # the same everywhere on Earth
METRES_PER_DEG_LON = 84_700     # at Pittsburgh's latitude (about 40.44 degrees)

LOCAL_TZ = ZoneInfo("America/New_York")
HALF_DAY_S = 12 * 3600
DAY_S = 24 * 3600


# ---------------------------------------------------------------------------
# D1: schedule lookup
# ---------------------------------------------------------------------------

class ScheduleLookup:
    """Gives a trip's stops, in order, from schedule.db.

    Each stop is a dictionary with stop_sequence, stop_id, stop_name,
    stop_lat, stop_lon and sched_secs (scheduled time, seconds since
    midnight). Trips are read from the database the first time they are asked
    for and remembered after that.
    """

    def __init__(self, db_path):
        self.db = sqlite3.connect(db_path)
        self.trips = {}

    def get(self, trip_id):
        """Return the trip's stops in order, or None if the trip is unknown."""
        if trip_id not in self.trips:
            rows = self.db.execute(
                "SELECT s.stop_sequence, s.stop_id, p.stop_name, "
                "       p.stop_lat, p.stop_lon, s.arrival_secs "
                "FROM stop_times s JOIN stops p ON p.stop_id = s.stop_id "
                "WHERE s.trip_id = ? ORDER BY s.stop_sequence",
                (trip_id,),
            ).fetchall()
            stops = [
                {
                    "stop_sequence": sequence,
                    "stop_id": stop_id,
                    "stop_name": name,
                    "stop_lat": lat,
                    "stop_lon": lon,
                    "sched_secs": secs,
                }
                for sequence, stop_id, name, lat, lon, secs in rows
            ]
            self.trips[trip_id] = stops or None
        return self.trips[trip_id]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def distance_m(lat, lon, stop):
    """Metres between a bus position and a stop."""
    east_west = (lon - stop["stop_lon"]) * METRES_PER_DEG_LON
    north_south = (lat - stop["stop_lat"]) * METRES_PER_DEG_LAT
    return (east_west ** 2 + north_south ** 2) ** 0.5


def seconds_since_local_midnight(unix_time):
    """Convert a Unix timestamp to seconds since midnight in Pittsburgh."""
    local = datetime.fromtimestamp(unix_time, LOCAL_TZ)
    return local.hour * 3600 + local.minute * 60 + local.second


def minutes_late(unix_time, stop):
    """Minutes between when the bus was seen and when it was due at the stop.

    Positive means late. The difference is wrapped into the range -12 to +12
    hours, so a bus seen just after midnight is compared correctly with a stop
    scheduled just before it.
    """
    difference = seconds_since_local_midnight(unix_time) - stop["sched_secs"]
    difference = (difference + HALF_DAY_S) % DAY_S - HALF_DAY_S
    return difference / 60


# ---------------------------------------------------------------------------
# D2: the tracker
# ---------------------------------------------------------------------------

def find_stop(sighting, stops, candidates, by_schedule_time):
    """Pick which of the candidate stops the bus is at, or None if at none.

    candidates is a list of positions in the trip's stop list. Only stops
    within MAX_DISTANCE_M count. If several qualify, choose the one whose
    scheduled time is closest to now (by_schedule_time=True, used when we do
    not know where the bus is on its trip) or the nearest one (False). When
    choosing by schedule time, a stop scheduled too far from now is ignored.
    """
    best_index = None
    best_score = None
    for index in candidates:
        stop = stops[index]
        distance = distance_m(sighting["lat"], sighting["lon"], stop)
        if distance > MAX_DISTANCE_M:
            continue
        if by_schedule_time:
            score = abs(minutes_late(sighting["reported_at"], stop))
            if score > MAX_FIRST_MATCH_LATE_MIN:
                continue                # near the stop, but at the wrong time
        else:
            score = distance
        if best_score is None or score < best_score:
            best_index, best_score = index, score
    return best_index


def update(state, snapshot, lookup):
    """Apply one snapshot to the tracker.

    state maps trip_id to that trip's latest record and is changed in place.
    snapshot is a list of sightings (one dictionary per bus). lookup is a
    ScheduleLookup. Returns the arrivals detected in this snapshot: one
    dictionary per bus that reached a new stop.
    """
    arrivals = []
    newest_time = 0

    for sighting in snapshot:
        trip_id = sighting["trip_id"]
        seen_at = sighting["reported_at"]
        newest_time = max(newest_time, seen_at)

        stops = lookup.get(trip_id)
        if stops is None:
            continue                    # this trip is not in the schedule

        record = state.get(trip_id)

        if record is None:
            # New trip: we do not know where it is, so consider every stop.
            candidates = range(len(stops))
            by_schedule_time = True
        elif seen_at <= record["reported_at"]:
            continue                    # the bus has not reported since last time
        elif seen_at - record["reported_at"] > RESYNC_AFTER_S:
            # Lost track of it: consider every stop after the last one reached.
            candidates = range(record["index"] + 1, len(stops))
            by_schedule_time = True
        else:
            # Normal case: consider only the next few stops.
            first = record["index"] + 1
            candidates = range(first, min(first + STOPS_TO_LOOK_AHEAD, len(stops)))
            by_schedule_time = False

        index = find_stop(sighting, stops, candidates, by_schedule_time)
        if index is None:
            continue                    # between stops; nothing to record

        stop = stops[index]
        arrival = {
            "trip_id": trip_id,
            "route_id": sighting["route_id"],
            "vehicle_id": sighting["vehicle_id"],
            "stop_id": stop["stop_id"],
            "stop_name": stop["stop_name"],
            "stop_sequence": stop["stop_sequence"],
            "reported_at": seen_at,
            "late_min": round(minutes_late(seen_at, stop), 2),
        }
        arrivals.append(arrival)
        state[trip_id] = {**arrival, "index": index}

    # Forget trips that have not reached a new stop for a long time.
    for trip_id in list(state):
        if newest_time - state[trip_id]["reported_at"] > FORGET_AFTER_S:
            del state[trip_id]

    return arrivals