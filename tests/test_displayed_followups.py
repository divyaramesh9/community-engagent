import unittest
from unittest.mock import Mock

from agent import Agent, Session
from interpretation_contract import validate_interpretation


class DisplayedFollowups(unittest.TestCase):
    def setUp(self):
        self.agent = Agent(None, None, Mock())
        self.session = Session(query="parks", filters={"boroughs": ["Queens"]})
        self.session.last_occurrences = [
            {"event_id": 1, "title": "Film", "start_time": "13:30",
             "start_date": "2026-12-12", "display_location": "Cinema"},
            {"event_id": 2, "title": "Reading", "display_location": "Library"},
        ]
        self.agent._search = Mock(return_value={"message": "results"})

    def ask(self, text):
        return self.agent.handle(self.session, text)["message"]

    def test_position_and_selected_time(self):
        self.assertIn("Library", self.ask("Where is the second event located?"))
        self.session.selected_occurrence_id = 1
        self.assertIn("13:30", self.ask("What time does the event start again?"))
        self.agent._search.assert_not_called()

    def test_change_event_after_switching_from_location_to_start(self):
        self.session.last_occurrences[1]["start_time"] = "17:30"
        self.session.last_occurrences.extend(
            {"event_id": n, "title": f"Event {n}", "display_location": f"Venue {n}",
             "start_time": "09:00"} for n in range(3, 6))
        self.assertIn("Venue 5", self.ask("where is the fifth event located"))
        self.assertIn("09:00", self.ask("what time does it start again?"))
        self.assertIn("17:30", self.ask("sorry i meant the second event"))
        self.assertIn("17:30", self.ask("i was asking about the start time"))
        self.assertEqual(self.session.selected_occurrence_id, 2)

    def test_semantic_detail_during_trip(self):
        self.session.pending_travel_weather = {"state": "attendance", "event_id": 1}
        command = validate_interpretation({"action": "control", "control": {
            "operation": "event_detail", "event_fact": "start"}})["control"]
        response = self.agent._execute_control(self.session, command, {})
        self.assertIn("13:30", response["message"])
        self.assertIn("remotely", response["message"])
        self.assertEqual(self.session.pending_travel_weather["event_id"], 1)

    def test_rejected_day_keeps_topic_and_borough(self):
        self.session.filters.update(weekdays=[5], date_from="2026-12-12", date_to="2026-12-12")
        self.assertIn("Which day", self.ask("Actually, I don't think Saturday works for me anymore"))
        self.agent._search.assert_not_called()
        self.assertNotIn(5, self.session.filters["weekdays"])
        self.assertNotIn("date_from", self.session.filters)
        self.ask("Sunday")
        self.assertEqual(tuple(self.session.filters["weekdays"]), (6,))
        self.assertEqual(self.session.filters["boroughs"], ["Queens"])
        self.assertEqual(self.session.query, "parks")

    def test_new_exclusion_replaces_previous_exclusion(self):
        self.session.filters.update(date_from="2026-12-14", date_to="2026-12-20")
        for message, excluded in [("actually, any day next week aside from sat", 5),
                                  ("any day next week aside from wed", 2)]:
            interp = validate_interpretation({"action": "search", "filter_updates": {
                "weekdays": [0, 1, 3, 4, 6]}})
            self.agent._execute_interpretation(self.session, message, interp, {})
            self.assertEqual(set(self.session.filters["weekdays"]), set(range(7)) - {excluded})
        self.assertEqual(self.session.filters["date_from"], "2026-12-14")
        self.assertEqual(self.session.filters["boroughs"], ["Queens"])

    def test_grouped_third_card_location_and_trip(self):
        for event_id, place in [(3, "Library East"), (4, "Library West")]:
            self.session.last_occurrences.append(dict(event_id=event_id, display_card_index=3,
                title="Library volunteering", display_location=place))
        for question in ["where is the third event?",
                         "where is the third event? and how long would it take me to get there?"]:
            reply = self.ask(question)
            self.assertIn("Library East", reply)
            self.assertIn("Library West", reply)
        self.assertEqual(self.session.pending_travel_weather["candidate_ids"], [3, 4])

    def test_rejected_date_only_search(self):
        self.session.query = None
        self.session.filters = {"date_from": "2026-12-14", "date_to": "2026-12-14"}
        self.assertIn("Which day", self.ask("actually , monday doesn't work for me anymore"))
        self.agent._search.assert_not_called()
        self.assertNotIn("date_from", self.session.filters)
        self.ask("Tuesday")
        self.assertEqual(tuple(self.session.filters["weekdays"]), (1,))
        self.agent._search.assert_called_once()

    def test_distance_waits_for_number(self):
        self.assertIn("minutes", self.ask("Those are a bit far"))
        self.agent._search.assert_not_called()
        self.assertNotIn("max_travel_minutes", self.session.filters)
        self.ask("20 minutes")
        self.assertEqual(self.session.filters["max_travel_minutes"], 20)
        self.agent._search.assert_called_once()
