"""Front-to-back integration fixes: picks, saved filters, feedback and ranking signals."""

from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import unittest

from event_retrieval import EventFilters, search_events, split_topic_list
from interpreter import RuleInterpreter
from test_agent_checks import FIXED, SUN, AgentCase, Agent, EventSearchTools


def scored(q, rows, limit):
    """A ranker that keeps every row, equally relevant."""
    return [dict(row, score=1.0) for row in rows][:limit]


class Interests(AgentCase):
    def rule_agent(self):
        return Agent(self.real_tools(), self.store, RuleInterpreter(None), now=lambda: FIXED)

    def test_topic_words_that_sound_like_settings_are_searched(self):
        self.add("Climate change teach-in", borough="Queens")
        agent = self.rule_agent()
        for text in ("climate change events", "trash removal volunteering", "online voting help"):
            response = agent.handle(agent.new_session(), text)
            self.assertIsNotNone(response["applied"], text)
            self.assertNotIn("I can remember", response["message"], text)
        self.assertEqual(self.store.get_preferences(), {})

    def test_clear_memory_wording_still_saves(self):
        agent = self.rule_agent()
        agent.handle(agent.new_session(), "Remember that I prefer Queens")
        self.assertEqual(self.store.get_preferences()["borough"], "Queens")


class SavedTravelLimit(AgentCase):
    def test_limit_without_starting_point_does_not_block_searches(self):
        self.add("Park cleanup")
        self.store.update_preferences({"max_travel_minutes": 30})
        agent = self.make([{"action": "search", "query": "park cleanup"}])
        response = agent.handle(agent.new_session(), "park cleanup")
        self.assertFalse(response["needs_clarification"])
        self.assertNotIn("max_travel_minutes", response["applied"]["filters"])

    def test_limit_with_starting_point_assumes_transit(self):
        self.store.update_preferences({"origin": "Union Sq", "max_travel_minutes": 30})
        calls = []

        class Tools:
            def search_events(self, query, **kwargs):
                calls.append(kwargs)
                return {"events": [], "unverified_counts": {}, "eligible_count": 0}

        agent = self.make([{"action": "search", "query": "park cleanup"}], tools=Tools())
        response = agent.handle(agent.new_session(), "park cleanup")
        self.assertFalse(response["needs_clarification"])
        self.assertEqual(calls[-1]["method"], "public transit")


class SavedFilterRelaxation(AgentCase):
    def test_empty_search_offers_to_drop_a_saved_filter_for_now(self):
        self.add("Park cleanup", borough="Brooklyn")
        self.store.update_preferences({"borough": "Staten Island", "borough_enforcement": "only"})
        agent = Agent(self.real_tools(), self.store, RuleInterpreter(None), now=lambda: FIXED)
        session = agent.new_session()
        first = agent.handle(session, "park cleanup")
        self.assertEqual(first["events"], [])
        self.assertIn("saved borough", first["relaxation"]["question"])
        second = agent.handle(session, "yes")
        self.assertEqual([e["title"] for e in second["events"]], ["Park cleanup"])
        self.assertEqual(self.store.get_preferences()["borough"], "Staten Island")


class Picks(AgentCase):
    def tools(self):
        return EventSearchTools(self.store, db_path=self.path, ranker=scored,
                                source_verifier_factory=lambda: (lambda e, refs: [refs[0][2]]))

    def test_picks_use_saved_profile_without_the_interpreter(self):
        self.add("Climate change teach-in", borough="Queens", attendance_mode="online")
        self.add("Food pantry shift", borough="Queens", attendance_mode="in_person")
        self.store.update_preferences({"interests": ["climate change"], "attendance_mode": "online"})

        def no_interpreter(context):
            raise AssertionError("picks must not call the interpreter")

        agent = Agent(self.tools(), self.store, no_interpreter, now=lambda: FIXED)
        response = agent.recommend_picks()
        self.assertFalse(response["error"])
        self.assertEqual([e["title"] for e in response["events"]], ["Climate change teach-in"])
        self.assertEqual(response["applied"]["filters"]["attendance_mode"], "online")
        self.assertTrue(response["applied"]["query"].startswith("climate change, volunteer opportunities"))

    def test_picks_leave_out_dismissed_events(self):
        self.add("Park cleanup")
        self.add("Library workshop")
        agent = Agent(self.tools(), self.store, None, now=lambda: FIXED)
        first = agent.recommend_picks()["events"]
        dismissed = next(e for e in first if e["title"] == "Park cleanup")["event_id"]
        self.store.set_event_feedback(dismissed, "dismiss", action_id="t1")
        titles = [e["title"] for e in agent.recommend_picks()["events"]]
        self.assertNotIn("Park cleanup", titles)
        self.assertIn("Library workshop", titles)


class RankingSignals(AgentCase):
    def run_search(self, query="", **filters):
        return [e["title"] for e in search_events(
            query, EventFilters(**filters), db_path=self.path, user_store=self.store, ranker=scored).events]

    def test_saved_borough_lifts_events_there(self):
        self.add("Cleanup A", borough="Manhattan")
        self.add("Cleanup B", borough="Queens")
        self.assertEqual(self.run_search("cleanup in Queens")[0], "Cleanup B")
        self.assertEqual(self.run_search("cleanup in Manhattan")[0], "Cleanup A")

    def test_liked_host_is_lifted(self):
        self.add("Talk A", organizer="Riders Alliance")
        self.add("Talk B", organizer="Library")
        self.add("Talk C", organizer="Library", start_date=SUN.isoformat())
        liked = self.db.execute("SELECT event_id FROM events WHERE title='Talk B'").fetchone()[0]
        self.store.set_event_feedback(liked, "like")
        self.assertEqual(set(self.run_search("talk")[:2]), {"Talk B", "Talk C"})  # same host as the liked talk
        self.store.clear_like(liked)
        self.assertEqual(self.store.liked_event_ids(), [])

    def test_event_on_the_calendar_does_not_conflict_with_itself(self):
        self.add("Cleanup")
        event_id = self.db.execute("SELECT event_id FROM events").fetchone()[0]
        start = f"{self.db.execute('SELECT start_date FROM events').fetchone()[0]}T10:00:00-05:00"
        with self.store._connect() as db:
            db.execute("INSERT OR IGNORE INTO user_profiles (user_id) VALUES (?)", (self.store._profile_id,))
            db.execute("INSERT INTO calendar_entries (user_id, title, starts_at, ends_at, event_id) "
                       "VALUES (?, 'Cleanup', ?, ?, ?)",
                       (self.store._profile_id, start, start.replace("T10", "T12"), event_id))
        self.assertEqual(self.run_search("", avoid_calendar_conflicts=True), ["Cleanup"])

    def test_up_to_eight_topics_are_ranked_separately(self):
        topics = "parks, bike lanes, housing, food, voting, volunteer opportunities, community meetings, workshops"
        self.assertEqual(len(split_topic_list(topics)), 8)


if __name__ == "__main__":
    unittest.main()
