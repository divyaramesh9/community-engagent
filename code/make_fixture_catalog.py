"""Create a small synthetic data/events.sqlite for Stage 1 development.

This is NOT Person 1's real catalog snapshot — it exists so the agent and UI
can be exercised before the bundled database is available. It never
overwrites an existing catalog and performs no scraping or network calls.
Because the fixture publisher is not a real source, start the demo server
with --no-verify when using this catalog:

    .venv/bin/python code/make_fixture_catalog.py
    .venv/bin/python code/server.py --no-verify

Delete data/events.sqlite to replace it with the real snapshot later.
"""

from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from event_retrieval import DB_PATH, NY
import scrape_events

SOURCE = "Demo Fixture"


def upcoming(weekday, hour, minute=0, weeks=1):
    """The next occurrence of a weekday at a local time, `weeks` weeks out."""
    today = datetime.now(NY).date()
    day = today + timedelta(days=(weekday - today.weekday()) % 7 + 7 * (weeks - 1))
    if day <= today:
        day += timedelta(days=7)
    return day


def fixtures():
    sat1, sat2 = upcoming(5, 9), upcoming(5, 9, weeks=2)
    sun = upcoming(6, 13)
    tue = upcoming(1, 18, 30)
    wed = upcoming(2, 12)
    thu = upcoming(3, 19)
    sat_m = upcoming(5, 10)
    mon = upcoming(0, 17)
    return [
        dict(title="Prospect Park Volunteer Cleanup",
             description="Join neighbors to remove litter and maintain trails "
                         "in Prospect Park.",
             organizer="Park Stewardship", event_type="volunteer_shift",
             venue_name="Prospect Park", location_text="Prospect Park, Brooklyn",
             borough="Brooklyn", attendance_mode="in_person", setting="outdoor",
             start_date=sat1.isoformat(), start_time="09:00",
             end_date=sat1.isoformat(), end_time="12:00",
             source_url="https://demo.invalid/cleanup/prospect-1"),
        dict(title="Prospect Park Volunteer Cleanup",
             description="Join neighbors to remove litter and maintain trails "
                         "in Prospect Park.",
             organizer="Park Stewardship", event_type="volunteer_shift",
             venue_name="Prospect Park", location_text="Prospect Park, Brooklyn",
             borough="Brooklyn", attendance_mode="in_person", setting="outdoor",
             start_date=sat2.isoformat(), start_time="09:00",
             end_date=sat2.isoformat(), end_time="12:00",
             source_url="https://demo.invalid/cleanup/prospect-2"),
        dict(title="Food Pantry Packing Shift",
             description="Pack and sort grocery bags for distribution.",
             organizer="Community Kitchen", event_type="volunteer_shift",
             venue_name="Community Kitchen", street_address="120 W 14th Street",
             location_text="120 W 14th Street, Manhattan",
             borough="Manhattan", attendance_mode="in_person", setting="indoor",
             start_date=sun.isoformat(), start_time="13:00",
             end_date=sun.isoformat(), end_time="16:00",
             source_url="https://demo.invalid/pantry/sunday"),
        dict(title="Community Board 4 Monthly Meeting",
             description="Regular monthly meeting of Manhattan Community "
                         "Board 4. Agenda includes land use and transportation.",
             organizer="Manhattan CB4", event_type="meeting",
             venue_name="CB4 District Office", location_text="Manhattan",
             borough="Manhattan", attendance_mode="hybrid",
             start_date=tue.isoformat(), start_time="18:30",
             end_date=tue.isoformat(), end_time="20:30",
             source_url="https://demo.invalid/cb4/monthly"),
        dict(title="River Trail Restoration Day",
             description="Remove invasive plants and repair trail surfaces "
                         "along the Bronx River.",
             organizer="Bronx River Alliance", event_type="volunteer_shift",
             venue_name="Bronx River Greenway", location_text="Bronx River",
             borough="Bronx", attendance_mode="in_person", setting="outdoor",
             start_date=sat_m.isoformat(), start_time="10:00",
             end_date=sat_m.isoformat(), end_time="13:00",
             source_url="https://demo.invalid/bronx/river-trail"),
        dict(title="Civic Engagement Workshop (Online)",
             description="Learn how to testify at city hearings and contact "
                         "your council member. Held on Zoom.",
             organizer="Civic Lab", event_type="workshop",
             attendance_mode="online", location_text="Online",
             start_date=wed.isoformat(), start_time="12:00",
             end_date=wed.isoformat(), end_time="13:00",
             registration_url="https://demo.invalid/register/workshop",
             source_url="https://demo.invalid/workshop/online"),
        dict(title="Town Hall on School Funding",
             description="Public town hall with the district education council.",
             organizer="District 15", event_type="town_hall",
             venue_name="PS 32 Auditorium", location_text="PS 32, Brooklyn",
             borough="Brooklyn", attendance_mode="in_person", setting="indoor",
             start_date=thu.isoformat(), start_time="19:00",
             end_date=thu.isoformat(), end_time="21:00",
             source_url="https://demo.invalid/townhall/school-funding"),
        dict(title="Queens Garden Volunteer Day",
             description="Help maintain the community garden beds and compost.",
             organizer="Forest Park Trust", event_type="volunteer_shift",
             location_text="Forest Park, Queens",
             start_date=sat2.isoformat(), start_time="10:00",
             end_date=sat2.isoformat(), end_time="13:00",
             source_url="https://demo.invalid/queens/garden"),
        dict(title="Neighborhood Mutual Aid Sorting",
             description="Sort donated clothing and supplies for distribution.",
             organizer="Mutual Aid Hub", event_type="volunteer_shift",
             location_text="Staten Island",
             start_date=mon.isoformat(), start_time="17:00",
             end_date=mon.isoformat(), end_time="19:00",
             source_url="https://demo.invalid/si/mutual-aid"),
    ]


def main():
    if DB_PATH.exists():
        sys.exit(f"Refusing to overwrite existing catalog: {DB_PATH}\n"
                 "Delete it first only if it is itself a fixture.")
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as db:
        db.row_factory = sqlite3.Row
        scrape_events.prepare_database(db)
        scrape_events.save(db, SOURCE, fixtures())
        scrape_events.update_statuses(db)
        count = db.execute(
            "SELECT COUNT(*) FROM events WHERE status='scheduled'").fetchone()[0]
    print(f"Created fixture catalog at {DB_PATH} with {count} scheduled rows.")
    print("These are synthetic demo events (source: 'Demo Fixture').")
    print("Serve with: .venv/bin/python code/server.py --no-verify")


if __name__ == "__main__":
    main()
