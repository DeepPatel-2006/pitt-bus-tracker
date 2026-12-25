"""Timetable lookups against schedule.db.

build_static.py writes the database; the functions here read it. This is the
module the API will use to answer questions about the schedule.
"""

import sqlite3
from datetime import date

DB_PATH = "data/schedule.db"

# calendar.txt has one column per weekday, in this order (Monday = 0).
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday",
            "friday", "saturday", "sunday"]

SERVICE_ADDED = "1"         # exception_type values in calendar_dates.txt
SERVICE_REMOVED = "2"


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


if __name__ == "__main__":
    db = open_db()
    today = date.today()
    print(today.strftime("%A %d %B %Y"), "->", sorted(services_running(db, today)))