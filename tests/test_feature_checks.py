"""Offline checks for the stage-2 feature additions.

Covers the subway-station origin vocabulary, multi-topic OR retrieval, synonym
canonicalization, earlier-result reference memory, and conversational calendar
undo. Same harness style as test_part3_checks.py: real backends with temporary
databases, external providers mocked at the boundary.
"""

from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from datetime import timedelta
import unittest

import calendar_approval
from event_retrieval import (LexicalRanker, canonicalize_topic_text,
                             merge_topic_rankings, search_events,
                             split_topic_list)
from subway_stations import STATIONS, lookup_by_origin, station_options
from test_part3_checks import BackendCase


class TestSubwayStations(unittest.TestCase):
    def test_station_list_covers_all_complexes_with_boroughs(self):
        self.assertGreater(len(STATIONS), 400)
        boroughs = {station["borough"] for station in STATIONS}
        self.assertEqual(boroughs, {"Manhattan", "Queens", "Brooklyn", "Bronx", "Staten Island"})

    def test_same_name_stations_are_disambiguated_by_routes(self):
        labels = [label for label, _value in station_options()]
        values = [value for _label, value in station_options()]
        self.assertEqual(len(values), len(set(values)))
        eightysix = [label for label in labels if label.startswith("86 St")]
        self.assertGreater(len(eightysix), 1)
        for label in eightysix:
            self.assertIn("(", label)  # routes disambiguate the shared name

    def test_origin_round_trip(self):
        label, value = station_options()[0]
        station = lookup_by_origin(value)
        self.assertIsNotNone(station)
        self.assertIn("subway station", value)
        self.assertIsNone(lookup_by_origin("some random place"))


class TestTopicSemantics(unittest.TestCase):
    def test_split_comma_and_or_lists(self):
        self.assertEqual(split_topic_list("food, housing, politics"),
                         ["food", "housing", "politics"])
        self.assertEqual(split_topic_list("voter registration or campaigning events"),
                         ["voter registration", "campaigning events"])

    def test_no_split_for_single_topic_or_and_phrases(self):
        self.assertEqual(split_topic_list("park cleanups"), [])
        self.assertEqual(split_topic_list("macaroni and cheese"), [])
        self.assertEqual(split_topic_list(""), [])

    def test_list_framing_is_stripped(self):
        self.assertEqual(split_topic_list("events related to food, housing"),
                         ["food", "housing"])

    def test_merge_is_union_with_shared_events_first(self):
        food = [{"event_id": 1}, {"event_id": 2}, {"event_id": 3}]
        housing = [{"event_id": 4}, {"event_id": 3}, {"event_id": 5}]
        merged = merge_topic_rankings([food, housing], 10)
        ids = [event["event_id"] for event in merged]
        self.assertEqual(sorted(ids), [1, 2, 3, 4, 5])  # union, no duplicates
        self.assertEqual(ids[0], 3)  # relevant to both topics fuses highest


class TestSynonyms(unittest.TestCase):
    def test_canonicalization_merges_wording_variants(self):
        self.assertEqual(canonicalize_topic_text("public hearing"), "hearing")
        self.assertEqual(canonicalize_topic_text("political hearings"), "hearing")
        self.assertEqual(canonicalize_topic_text("town hall"), "hearing")
        self.assertEqual(canonicalize_topic_text("soup kitchen"), "foodassist")

    def test_lexical_retrieval_matches_synonym_titles(self):
        events = [
            {"event_id": 1, "title": "General Board/Public Hearing Meeting",
             "description": "Monthly civic meeting"},
            {"event_id": 2, "title": "Totally Unrelated Picnic",
             "description": "Casual social gathering"},
        ]
        ranked = LexicalRanker().rank_candidates("town hall", events, 5)
        self.assertEqual([event["event_id"] for event in ranked], [1])


class TestRetrievalIntegration(BackendCase):
    def lexical_tools(self):
        from tools import EventSearchTools
        return EventSearchTools(
            self.store, db_path=self.catalog_path, ranker=LexicalRanker(),
            source_verifier_factory=lambda: (lambda event, refs: [ref[2] for ref in refs]))

    def test_multi_topic_query_is_or_not_single_topic(self):
        self.add_record("Distribute Food Bags", suffix="food")
        self.add_record("Committee on Public Housing", suffix="housing",
                        description="Housing committee meeting")
        tools = self.lexical_tools()
        result = tools.search_events("food, housing")
        titles = " ".join(event["title"] for event in result["events"])
        self.assertIn("Food", titles)
        self.assertIn("Housing", titles)
        # Each single-topic search returns only its own topic.
        food_only = tools.search_events("food")
        self.assertTrue(all("Food" in event["title"] or "food" in event["title"]
                            for event in food_only["events"]))


class TestUndoFlow(BackendCase):
    def commit(self, action, **fields):
        ref = self.calendar.preview_calendar_edit(action, **fields)["preview_id"]
        token = calendar_approval.confirm_preview(self.store, ref)
        return self.calendar.edit_calendar(action, approval_token=token, **fields)

    def test_undo_add_proposes_remove_then_undo_proposes_readd(self):
        self.add_record("Park Cleanup")
        agent = self.make_agent()
        session = agent.new_session()
        start = self.day.isoformat() + "T10:00:00-05:00"
        end = self.day.isoformat() + "T12:00:00-05:00"
        self.commit("add", title="Park Cleanup", starts_at=start, ends_at=end,
                    location="Prospect Park")
        self.assertEqual(len(self.store.list_calendar_entries()), 1)

        undo = agent.handle(session, "can you undo that")
        self.assertEqual((undo.get("proposal") or {}).get("action"), "remove")
        self.assertEqual(self.store.list_calendar_entries()[0]["title"], "Park Cleanup")
        ref, mutation, result = self.commit_current_preview(session)
        self.assertEqual(result["status"], "removed")
        self.assertEqual(self.store.list_calendar_entries(), [])

        again = agent.handle(session, "undo")
        self.assertEqual((again.get("proposal") or {}).get("action"), "add")
        _ref, mutation, result = self.commit_current_preview(session)
        self.assertEqual(result["status"], "added")
        entries = self.store.list_calendar_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["title"], "Park Cleanup")
        self.assertEqual(entries[0]["location"], "Prospect Park")

    def test_undo_edit_restores_previous_times(self):
        agent = self.make_agent()
        session = agent.new_session()
        start = self.day.isoformat() + "T10:00:00-05:00"
        end = self.day.isoformat() + "T12:00:00-05:00"
        added = self.commit("add", title="Busy", starts_at=start, ends_at=end)
        entry_id = added["entry_id"]
        new_start = self.day.isoformat() + "T14:00:00-05:00"
        new_end = self.day.isoformat() + "T15:00:00-05:00"
        self.commit("edit", entry_id=entry_id, starts_at=new_start, ends_at=new_end)

        undo = agent.handle(session, "undo that")
        self.assertEqual((undo.get("proposal") or {}).get("action"), "edit")
        _ref, mutation, result = self.commit_current_preview(session)
        entry = self.store.list_calendar_entries()[0]
        self.assertIn("T15:00:00", entry["starts_at"])  # 10am NYC == 15:00 UTC
        self.assertNotIn("T19:00:00", entry["starts_at"])

    def test_undo_without_history_explains(self):
        agent = self.make_agent()
        session = agent.new_session()
        response = agent.handle(session, "undo that")
        self.assertIn("no committed calendar change", response["message"].casefold())
        self.assertFalse(response.get("proposal"))


class TestEarlierReferenceMemory(BackendCase):
    def make_lexical_agent(self):
        from agent import Agent
        from interpreter import RuleInterpreter
        from tools import EventSearchTools
        tools = EventSearchTools(
            self.store, db_path=self.catalog_path, ranker=LexicalRanker(),
            source_verifier_factory=lambda: (lambda event, refs: [ref[2] for ref in refs]))
        return Agent(
            tools, self.store, RuleInterpreter(lambda: self.now),
            calendar_tools=self.calendar, now=lambda: self.now,
            travel_time=self.travel, weather_forecast=self.weather)

    def test_title_reference_reaches_superseded_results(self):
        self.add_record("River Sweep", suffix="river")
        self.add_record("Library Workshop", suffix="library", venue="Central Library")
        agent = self.make_lexical_agent()
        session = agent.new_session()

        first = agent.handle(session, "river cleanups")
        self.assertTrue(first["events"])
        second = agent.handle(session, "library workshops")
        self.assertTrue(second["events"])
        self.assertTrue(session.earlier_occurrences)

        response = agent.handle(session, "add the river sweep to my calendar")
        # The exact end time exists in the fixture, so this reaches a preview.
        self.assertTrue(response.get("proposal") or response["needs_clarification"])
        if response.get("proposal"):
            self.assertIn("earlier search results", response["message"])

    def occurrence(self, event_id, title, day, row, start="11:00"):
        return {"event_id": event_id, "title": title,
                "display_location": "Trinity Evangelical Lutheran Church",
                "venue_name": "Trinity Evangelical Lutheran Church",
                "attendance_mode": "in_person", "resolved_attendance_mode": "in_person",
                "start_date": day.isoformat(), "start_time": start,
                "end_date": day.isoformat(), "end_time": "13:00",
                "timezone": "America/New_York",
                "source_urls": [f"https://publisher.example/shift/{event_id}"],
                "display_card_index": 1, "display_occurrence_index": row,
                "display_card_occurrence_count": 1}

    def seed_earlier_dish_rows(self, session):
        first_day = self.day + timedelta(days=7)
        second_day = first_day + timedelta(days=14)
        session.last_occurrences = [
            self.occurrence(999, "Library Workshop", self.day, 1, start="10:00")]
        session.last_event_ids = [999]
        session.earlier_occurrences = [
            self.occurrence(101, "Dish Up Meals", first_day, 12),
            self.occurrence(102, "Dish Up Meals", second_day, 13),
        ]
        return first_day, second_day

    def test_earlier_ambiguity_accepts_offered_row_number(self):
        agent = self.make_lexical_agent()
        session = agent.new_session()
        self.seed_earlier_dish_rows(session)

        ambiguous = agent.handle(session, "add the dish up meals event to my calendar")
        self.assertTrue(ambiguous["needs_clarification"])
        self.assertIn("row 12", ambiguous["message"])
        self.assertIn("row 13", ambiguous["message"])

        selected = agent.handle(session, "row 12")
        self.assertEqual((selected.get("proposal") or {}).get("status"), "approval_required")
        preview = calendar_approval.read_preview(self.store, selected["proposal"]["preview_id"])
        self.assertEqual(preview["changes"]["event_id"], 101)

    def test_earlier_ambiguity_accepts_month_name_date(self):
        agent = self.make_lexical_agent()
        session = agent.new_session()
        first_day, _second_day = self.seed_earlier_dish_rows(session)

        ambiguous = agent.handle(session, "add the dish up meals event to my calendar")
        self.assertTrue(ambiguous["needs_clarification"])

        answer = f"{first_day.strftime('%B')} {first_day.day}"
        selected = agent.handle(session, answer)
        self.assertEqual((selected.get("proposal") or {}).get("status"), "approval_required")
        preview = calendar_approval.read_preview(self.store, selected["proposal"]["preview_id"])
        self.assertEqual(preview["changes"]["event_id"], 101)

    def test_earlier_ambiguity_accepts_copied_date_time_location(self):
        agent = self.make_lexical_agent()
        session = agent.new_session()
        first_day, _second_day = self.seed_earlier_dish_rows(session)

        ambiguous = agent.handle(session, "add the dish up meals event to my calendar")
        self.assertTrue(ambiguous["needs_clarification"])

        answer = (f"{first_day.strftime('%B')} {first_day.day}, {first_day.year} "
                  "11:00 — Trinity Evangelical Lutheran Church;")
        selected = agent.handle(session, answer)
        self.assertEqual((selected.get("proposal") or {}).get("status"), "approval_required")
        preview = calendar_approval.read_preview(self.store, selected["proposal"]["preview_id"])
        self.assertEqual(preview["changes"]["event_id"], 101)

    def test_start_over_clears_earlier_pool(self):
        self.add_record("River Sweep", suffix="river")
        agent = self.make_agent()
        session = agent.new_session()
        agent.handle(session, "river cleanups")
        session.earlier_occurrences = list(session.last_occurrences)
        agent.handle(session, "start over")
        self.assertEqual(session.earlier_occurrences, [])
        self.assertEqual(session.last_occurrences, [])


if __name__ == "__main__":
    unittest.main()
