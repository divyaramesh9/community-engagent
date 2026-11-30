"""Run integration checks against temporary databases.

python3 tests/check_integration.py
python3 tests/check_integration.py --live
python3 tests/check_integration.py --models path/to/encoder path/to/cross-encoder

--live uses the configured Google Maps key for one route and one forecast.
--models runs the actual hybrid ranker against the local event database.
Pass both options to run all checks. The local event DB is opened read-only.
"""

from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))


import argparse
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import patch

import scrape_events
from event_retrieval import DB_PATH, NY, search_events
from tools import CalendarTools, EventSearchTools, get_travel_time, get_weather_forecast
import calendar_approval
from user_db import DB_PATH as USER_DB_PATH, UserStore


def approved(calendar, action, **fields):
    before = calendar.store.list_calendar_entries()
    proposal = calendar.preview_calendar_edit(action, **fields)
    assert proposal["status"] == "approval_required"
    assert calendar.store.list_calendar_entries() == before
    ref = proposal["preview_id"]
    assert calendar_approval.read_preview(calendar.store, ref)["action"] == action
    token = calendar_approval.confirm_preview(calendar.store, ref)
    return calendar.edit_calendar(action, approval_token=token, **fields)


def fixture_check(directory, live):
    source_dir = Path(__file__).resolve().parent
    repo_dir = source_dir.parent if source_dir.name in {"code", "tests"} else source_dir
    assert scrape_events.DB == DB_PATH == repo_dir / "data" / "events.sqlite"
    assert USER_DB_PATH == repo_dir / "data" / "users.sqlite"
    first = (datetime.now(NY) + timedelta(hours=2)).replace(
        minute=0, second=0, microsecond=0
    )
    path = directory / "events.sqlite"
    records = []
    for i, title in enumerate(("Busy", "Available", "Cancelled event")):
        start = first + timedelta(hours=i)
        records.append({
            "title": title, "description": "Volunteer to clean Bryant Park",
            "source_url": f"https://example.com/shift/{i}", "start_date": start.date().isoformat(),
            "start_time": start.strftime("%H:%M"), "end_date": start.date().isoformat(),
            "end_time": (start + timedelta(minutes=30)).strftime("%H:%M"),
            "attendance_mode": "in_person", "venue_name": "Bryant Park", "borough": "Manhattan",
        })
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        scrape_events.prepare_database(db)
        for _ in range(2):
            scrape_events.save(db, "Fixture", records)
            scrape_events.update_statuses(db)
        assert db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 3
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"

    user_db = directory / "users.sqlite"
    store = UserStore(user_db)
    store.update_preferences({"interests": ["parks"], "transport_mode": "public transit"})
    store.set_event_feedback(2, "like")
    appointment = approved(CalendarTools(store),
        "add", title="Appointment", location="Online",
        starts_at=first.isoformat(), ends_at=(first + timedelta(minutes=30)).isoformat(),
    )["entry_id"]
    store = UserStore(user_db)
    calendar = CalendarTools(store)
    assert store.get_preferences()["interests"] == ["parks"]
    assert store.get_event_feedback() == {2: "like"}
    assert calendar.check_calendar_conflict(
        first.isoformat(), (first + timedelta(minutes=30)).isoformat()
    )["has_conflict"]
    assert approved(calendar, "edit", entry_id=appointment, location="Library")["status"] == "edited"
    assert store.list_calendar_entries()[0]["location"] == "Library"

    search = EventSearchTools(store, db_path=path, ranker=lambda query, rows, limit: rows[:limit])
    kwargs = dict(
        filters={"avoid_calendar_conflicts": True, "max_travel_minutes": 180,
                 "max_precipitation_probability": 100},
        origin="Columbia University, Manhattan", method="public transit",
    )
    publisher_calls = []
    def publisher(*_):
        publisher_calls.append(True)
        return records[:2]

    with patch.object(scrape_events, "SOURCES", [("Fixture", "https://example.com", publisher, None)]):
        with patch("tools.get_travel_time", return_value={"duration_minutes": 22}) as route, patch(
            "tools.get_weather_forecast",
            return_value={"status": "ok", "precipitation": {"probability": {"percent": 10}}},
        ) as weather:
            result = search.search_events("park cleanup", **kwargs)
            route.assert_called_once()
            weather.assert_called_once()
        assert len(publisher_calls) == 1
        assert search.search_events("park cleanup")["eligible_count"] == 2
        records[1]["status"] = "cancelled"
        rejected = search.search_events("park cleanup", filters={"avoid_calendar_conflicts": True})
        assert rejected["events"] == [] and rejected["unverified_counts"] == {"source_status": 1}
        for listing in (
            [],
            [dict(records[1], status="scheduled", start_time="00:01")],
            [dict(records[1], status="scheduled", venue_name="Other venue")],
            [dict(records[1], status="unconfirmed")],
        ):
            with patch.object(scrape_events, "SOURCES", [
                ("Fixture", "https://example.com", lambda *_: listing, None)
            ]):
                rejected = search.search_events("park cleanup", filters={"avoid_calendar_conflicts": True})
                assert rejected["events"] == [] and rejected["unverified_counts"] == {"source_status": 1}
    if live:
        route = get_travel_time("Columbia University, Manhattan", "Bryant Park, Manhattan",
                                "public transit")
        assert route["status"] == "ok", route
        forecast = get_weather_forecast("Bryant Park, Manhattan", first.isoformat())
        assert forecast["status"] == "ok", forecast
    assert not result["unverified_counts"], result["unverified_counts"]
    assert [event["title"] for event in result["events"]] == ["Available"], result
    assert result["events"][0]["source_urls"] == ["https://example.com/shift/1"]
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        scrape_events.save(db, "Fixture", [dict(
            records[1], title="Lower ranked", status="scheduled",
            source_url="https://example.com/shift/unused",
        )])
        scrape_events.update_statuses(db)
    calls = []
    def rank(query, events, limit):
        calls.append("rank")
        assert {event["title"] for event in events} == {"Busy", "Available", "Lower ranked"}
        return events

    def route_minutes(event):
        calls.append(event["title"])
        return 200 if event["title"] == "Busy" else 20

    ranked_search = EventSearchTools(
        store, db_path=path, ranker=rank, travel_time=route_minutes,
        source_verifier_factory=lambda: lambda event, refs: [ref[2] for ref in refs],
    )
    ranked_result = ranked_search.search_events(
        "park cleanup", filters={"max_travel_minutes": 30}, limit=1,
    )
    assert calls == ["rank", "Busy", "Available"], calls
    assert [event["title"] for event in ranked_result["events"]] == ["Available"]
    assert not search_events("lunar spacecraft", db_path=path).events
    assert approved(calendar, "remove", entry_id=appointment)["status"] == "removed"
    print("PASS: refresh path, repeat ingestion, cancellation, profile, calendar, "
          "source revalidation and search filters")


def model_check(directory, models):
    from hybrid_event_ranker import HybridRanker

    ranker = HybridRanker(*models)
    workspace = EventSearchTools(
        UserStore(directory / "model-users.sqlite"), ranker=ranker,
        source_verifier_factory=lambda: lambda event, refs: [ref[2] for ref in refs],
    )
    result = workspace.search_events("volunteer at a food pantry and pack groceries")
    assert 1 <= len(result["events"]) <= 8, result
    assert all(event["source_urls"] and event["occurrences"] for event in result["events"])
    assert not workspace.search_events("repair a lunar spacecraft")["events"]
    print("PASS: real hybrid ranking, shift options, source links, and no-match query")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--models", nargs=2, metavar=("ENCODER_DIRECTORY", "RERANKER_DIRECTORY"))
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        fixture_check(Path(tmp), args.live)
        if args.models:
            model_check(Path(tmp), args.models)
