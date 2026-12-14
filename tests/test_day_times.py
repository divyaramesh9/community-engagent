import unittest
from unittest.mock import Mock

from agent import Agent, Session
from day_times import describe, matches


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.reader = Mock()
        self.agent = Agent(None, None, self.reader)
        self.agent._search = Mock(return_value={"message": "results"})
        self.session = Session()

    def ask(self, message, **updates):
        self.reader.return_value = dict(action="search", query="food", filter_updates=updates)
        return self.agent.handle(self.session, message)["message"]

    def matches(self, date, start, end=None):
        return matches(self.session.filters["day_times"],
                       dict(start_date=date, start_time=start, end_time=end))

    def test_guessed_cutoff(self):
        question = self.ask("Food events that dont start too early on Tuesdays", start_time_from="17:00")
        self.assertIn("earliest", question)
        self.agent._search.assert_not_called()
        self.assertNotIn("17:00", str(self.session.filters))
        self.ask("11 am")
        self.assertEqual(self.session.query, "food")
        self.assertTrue(self.matches("2026-12-15", "11:00"))
        self.assertFalse(self.matches("2026-12-15", "10:59"))
        self.assertFalse(self.matches("2026-12-16", "11:00"))

    def test_near_me_without_location(self):
        question = self.ask("food events near me", boroughs=["Queens"])
        self.assertIn("Where", question)
        self.agent._search.assert_not_called()
        self.assertNotIn("boroughs", self.session.filters)

    def test_bare_hour_then_pm(self):
        question = self.ask("Find food pantry shifts after 7 on Thursdays.", start_time_from="19:00")
        self.assertIn("7 a.m. or 7 p.m.", question)
        self.agent._search.assert_not_called()
        self.ask("PM")
        self.assertFalse(self.matches("2026-12-17", "18:59"))
        self.assertTrue(self.matches("2026-12-17", "19:01"))
        self.assertFalse(self.matches("2026-12-18", "20:00"))

    def test_mixed_vague_explicit(self):
        question = self.ask("Show me park events after 2 p.m. Saturday or not too early Sunday",
                            weekdays=[5, 6], start_time_from="14:00")
        self.assertIn("Sunday", question)
        self.agent._search.assert_not_called()
        self.ask("10 a.m.")
        self.assertFalse(self.matches("2026-12-19", "13:00"))
        self.assertTrue(self.matches("2026-12-19", "15:00"))
        self.assertTrue(self.matches("2026-12-20", "10:00"))
        self.assertFalse(self.matches("2026-12-20", "09:59"))

    def test_near_with_known_origin_and_long_profile_limit(self):
        self.agent._preferences = Mock(return_value={"origin": "City Hall", "max_travel_minutes": 110})
        question = self.ask("what events are really near me", max_travel_minutes=110)
        self.assertIn("minutes", question)
        self.agent._search.assert_not_called()
        self.ask("15 minutes")
        self.assertEqual(self.session.filters["max_travel_minutes"], 15)
        self.agent._search.assert_called_once()

    def test_novel_wording_does_not_authorize_numeric_filters(self):
        for prompt, updates in [
            ("pantry shifts once my errands are over", {"start_time_from": "15:00"}),
            ("park events an easy journey away", {"max_travel_minutes": 42}),
            ("food shifts before 10pm", {"start_time_to": "19:00"}),
        ]:
            with self.subTest(prompt=prompt):
                self.session = Session()
                self.ask(prompt, **updates)
                self.agent._search.assert_not_called()
                self.assertTrue(self.session.pending_clarification)

    def test_explicit_cutoffs(self):
        self.ask("food events after 7pm within half an hour of City Hall",
                 start_time_from="19:00", max_travel_minutes=30)
        self.agent._search.assert_called_once()
        self.assertEqual(self.session.filters["max_travel_minutes"], 30)

    def test_time_and_trip_both_unclear(self):
        self.ask("food events near me after work", start_time_from="17:00", max_travel_minutes=45)
        self.assertIn("starting from", self.ask("6pm"))
        self.assertIn("minutes", self.ask("Astoria"))
        self.agent._search.assert_not_called()
        self.ask("20 minutes")
        self.assertEqual(self.session.filters["max_travel_minutes"], 20)
        self.assertTrue(self.matches("2026-12-15", "18:10"))

    def test_shared_cutoff_preserves_both_days(self):
        question = self.ask("What can I do that doesn't start too late on Sunday or Monday?")
        self.assertIn("Sunday", question)
        self.assertIn("Monday", question)
        self.ask("6pm")
        self.assertTrue(self.matches("2026-12-20", "17:00"))
        self.assertTrue(self.matches("2026-12-21", "17:00"))
        self.assertFalse(self.matches("2026-12-21", "19:00"))

    def test_two_vague_alternatives_resolve_across_turns(self):
        self.assertIn("Saturday", self.ask("Nothing too early Sat or too late Sunday"))
        self.assertIn("Sunday", self.ask("10am"))
        self.agent._search.assert_not_called()
        self.ask("6pm")
        self.assertFalse(self.matches("2026-12-19", "09:00"))
        self.assertTrue(self.matches("2026-12-19", "11:00"))
        self.assertFalse(self.matches("2026-12-20", "19:00"))

    def test_resolve_both_with_an_unrestricted_day(self):
        self.ask("What can I do that's not too early on sat morning or too late Sunday evening?")
        self.ask("10am on sat, but whenever sunday")
        self.agent._search.assert_called_once()
        self.assertFalse(self.matches("2026-12-19", "09:00"))
        self.assertTrue(self.matches("2026-12-20", "08:00"))
        self.assertTrue(self.matches("2026-12-20", "21:00"))

    def test_nearby_clarification_survives_address_reply(self):
        for prompt in ("event near to me", "events close to me", "events near me"):
            with self.subTest(prompt=prompt):
                self.session = Session()
                self.agent._search.reset_mock()
                self.assertIn("starting from", self.ask(prompt))
                self.assertIn("minutes", self.ask("350 W 110th st"))
                self.agent._search.assert_not_called()
                self.ask("20 minutes")
                self.agent._search.assert_called_once()
                self.assertEqual(self.session.filters["max_travel_minutes"], 20)
                self.assertEqual(self.session.travel["origin"], "350 W 110th st")

    def test_saved_origin_supersedes_model_clarification(self):
        self.agent._preferences = Mock(return_value={"origin": "City Hall"})
        self.reader.return_value = dict(action="clarify", clarify="What is your starting address?")
        response = self.agent.handle(
            self.session, "what are any volunteering events super closer to me")
        self.assertIn("minutes", response["message"])
        self.ask("20 minutes")
        self.agent._search.assert_called_once()
        query, _, travel, _ = self.agent._effective(self.session)
        self.assertIn("volunteering", query)
        self.assertEqual(travel["origin"], "City Hall")

    def test_alternate_origin_only_changes_this_search(self):
        profile = {"origin": "City Hall"}
        self.agent._preferences = Mock(return_value=profile)
        self.ask("What's close to me if I leave from Astoria?")
        self.ask("20 minutes")
        self.assertEqual(self.agent._effective(self.session)[2]["origin"], "Astoria")
        self.assertEqual(profile["origin"], "City Hall")

    def test_unspecified_alternate_origin_prompts_for_address(self):
        self.agent._preferences = Mock(return_value={"origin": "City Hall"})
        question = self.ask("What is close to me if I am leaving from somewhere else?")
        self.assertIn("starting from", question)
        self.assertIn("minutes", self.ask("Astoria"))
        self.agent._search.assert_not_called()

    def test_work_and_other_person_route_from_supplied_place(self):
        for prompt, reply, origin in [
            ("What's near my work?", "50th st and 9th ave", "50th st and 9th ave"),
            ("I'm going to my mom's apt next week, what can I do near her?",
             "shes right near Penn Station", "Penn Station"),
        ]:
            self.session = Session()
            self.agent._search.reset_mock()
            self.agent._preferences = Mock(return_value={"origin": "City Hall"})
            self.assertIn("starting from", self.ask(prompt, date_from="2026-12-21"))
            self.assertIn("minutes", self.ask(reply, location=origin))
            self.agent._search.assert_not_called()
            self.ask("40 min")
            _, filters, travel, _ = self.agent._effective(self.session)
            self.assertEqual(travel["origin"], origin)
            self.assertNotIn("location", filters)
            self.assertEqual(filters["max_travel_minutes"], 40)
            self.assertEqual(filters["date_from"], "2026-12-21")

    def test_close_typo_uses_profile_and_prompts_for_limit(self):
        self.agent._preferences = Mock(return_value={"origin": "City Hall"})
        self.assertIn("minutes", self.ask("What's really clsoe to me next weekend?"))
        self.agent._search.assert_not_called()

    def test_named_landmark_routes_without_matching_listing_text(self):
        self.assertIn("minutes", self.ask("What's near Penn Station?", location="Penn Station"))
        self.ask("20 min")
        _, filters, travel, _ = self.agent._effective(self.session)
        self.assertNotIn("location", filters)
        self.assertEqual(travel["origin"], "Penn Station")

    def test_day_periods(self):
        for period, lower, upper in [
            ("morning", None, "11:59"), ("afternoon", "12:00", "16:59"),
            ("evening", "17:00", None), ("night", "17:00", None),
        ]:
            with self.subTest(period=period):
                self.session = Session()
                self.agent._search.reset_mock()
                self.ask("Food events Sunday " + period, weekdays=[6], start_time_to="12:00")
                self.agent._search.assert_called_once()
                self.assertEqual(self.session.filters.get("start_time_from"), lower)
                self.assertEqual(self.session.filters.get("start_time_to"), upper)
                self.assertEqual(list(self.session.filters["weekdays"]), [6])

    def test_brooklyn_morning(self):
        self.reader.return_value = dict(action="clarify", clarify="What is the latest start time?",
            query="park cleanups", filter_updates={"boroughs": ["Brooklyn"]})
        self.agent.handle(self.session, "show me park cleanups in Brooklyn this Saturday morning")
        self.agent._search.assert_called_once()
        self.assertEqual(self.session.filters["start_time_to"], "11:59")
        self.assertEqual(list(self.session.filters["boroughs"]), ["Brooklyn"])

    def test_subjective_morning(self):
        self.ask("Nothing too early Sunday morning", start_time_from="10:00")
        self.agent._search.assert_not_called()

    def test_approximate_start(self):
        self.ask("Food events around 6 pm", start_time_from="17:30", start_time_to="18:30")
        self.agent._search.assert_called_once()
        self.assertEqual(self.session.filters["start_time_from"], "17:30")
        self.assertEqual(self.session.filters["start_time_to"], "18:30")

    def test_personal_schedule(self):
        self.ask("Food events after my shift on Friday", start_time_from="17:00")
        self.agent._search.assert_not_called()

    def test_finish_by(self):
        self.assertIn("end", self.ask("food events that don't end too late", start_time_to="21:30"))
        self.ask("by 9 pm")
        self.assertFalse(self.matches("2026-12-15", "20:00", "22:00"))
        self.assertTrue(self.matches("2026-12-15", "20:00", "21:00"))
        self.assertFalse(self.matches("2026-12-15", "20:00"))

    def test_alternatives(self):
        self.ask("food events that start before 10am on Saturday or after 5pm on Sunday?",
                 weekdays=[5, 6], start_time_to="10:00")
        self.assertTrue(self.matches("2026-12-19", "09:00"))
        self.assertFalse(self.matches("2026-12-19", "10:00"))
        self.assertFalse(self.matches("2026-12-19", "18:00"))
        self.assertTrue(self.matches("2026-12-20", "18:00"))
        self.assertFalse(self.matches("2026-12-20", "09:00"))
        self.assertEqual(describe(self.session.filters["day_times"]),
                         "Saturday starting before 10:00 or Sunday starting after 17:00")

    def test_rest_of_week(self):
        self.ask("what food events can I go to after work?")
        self.ask("6:30pm on Mondays and 6:00pm the rest of the week")
        self.assertFalse(self.matches("2026-12-14", "18:15"))
        self.assertTrue(self.matches("2026-12-15", "18:15"))


class CatalogScheduleTests(unittest.TestCase):
    def test_filter_before_ranking(self):
        from datetime import date, timedelta
        from tests import test_unit_checks
        import scrape_events

        fixture = test_unit_checks.Regression()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        first = date.fromisoformat(fixture.day)
        saturday = first + timedelta(days=(5 - first.weekday()) % 7)
        for i, (offset, clock) in enumerate([(0, "09:00"), (0, "18:00"), (1, "09:00"), (1, "18:00")]):
            scrape_events.save(fixture.db, "Fixture", [dict(title=f"Shift {i}",
                source_url=f"https://example.org/{i}", location_text="Library",
                start_date=(saturday + timedelta(days=offset)).isoformat(), start_time=clock)])
        result = fixture.tool.search_events("", filters={"day_times": [
            dict(days=[5], op="before", clock="10:00", field="start"),
            dict(days=[6], op="after", clock="17:00", field="start")]})
        self.assertEqual({row["title"] for row in result["events"]}, {"Shift 0", "Shift 3"})

class FollowupTests(unittest.TestCase):
    def setUp(self):
        self.reader = Mock()
        self.agent = Agent(None, None, self.reader)
        self.agent._search = Mock(return_value={"message": "results"})
        self.s = Session(query="housing", filters={"setting":"indoor", "weekdays":[6]})
        self.s.last_occurrences = [dict(event_id=i, title=t, start_date="2026-12-20",
            start_time="13:00", attendance_mode="hybrid", display_location=t)
            for i,t in enumerate(["Community Board Transit Meeting", "Queens Housing Forum"], 1)]

    def ask(self, text):
        return self.agent.handle(self.s, text)["message"]

    def test_period_typo(self):
        self.reader.return_value = dict(action="clarify", query="nature", clarify="What is the earliest start time?")
        self.ask("nature venets on sunday afternoong")
        self.assertEqual(self.s.filters["start_time_from"], "12:00")
        self.assertEqual(self.s.filters["start_time_to"], "16:59")

    def test_card(self):
        self.assertIn("like to know", self.ask("what about the second one?"))
        self.assertIn("like to know", self.ask("the queens housing forum"))
        self.assertEqual(self.s.selected_occurrence_id, 2)
        self.ask("Back to the first event.")
        self.assertEqual(self.s.selected_occurrence_id, 1)
        self.agent._search.assert_not_called()

    def test_switch(self):
        self.ask("where is the first event?")
        self.assertIn("Queens Housing Forum", self.ask("how about the second one?"))

    def test_hybrid(self):
        self.assertIn("in person or remotely", self.ask("how long to get to the community board transit meeting?"))
        self.assertIn("remote", self.ask("remote"))
        self.agent._search.assert_not_called()

    def test_borough_edit(self):
        self.reader.return_value = dict(action="search", query="events", reset=True)
        self.ask("Queens instead, but keep everything else the same.")
        self.assertEqual(self.s.filters, dict(setting="indoor", weekdays=[6], boroughs=("Queens",)))
        self.assertEqual(self.s.query, "housing")

    def test_topic_change(self):
        self.reader.return_value = dict(action="search", query="park cleanups", reset=True)
        self.ask("actually show outdoor park cleanups instead")
        self.assertEqual(self.s.filters, {"setting":"outdoor"})

    def test_explicit_time_switch(self):
        self.s.last_occurrences[1]["start_time"] = "17:30"
        self.assertIn("17:30", self.ask("when does the second event start?"))
        self.assertIn("13:00", self.ask("what about the first one?"))

    def test_flexible_setting(self):
        self.reader.return_value = dict(action="search", query="park cleanups", reset=True)
        self.ask("Outdoor would be nice but I'm flexible")
        self.assertNotIn("setting", self.s.filters)

    def test_general_summary(self):
        from response_formatting import flatten_occurrences
        self.s.last_occurrences = flatten_occurrences(self.s.last_occurrences + [dict(
            title="Tree care", organizer="Park team", description="Learn to prune trees.",
            display_location="Park gate", event_id=42, start_time="17:30", start_date="2026-12-18")])
        msg = self.ask("tell me about the third one.")
        for value in ("Tree care", "Park team", "Learn to prune trees.", "Park gate", "5:30 PM"):
            self.assertIn(value, msg)
        self.assertEqual(self.s.selected_occurrence_id, 42)
        self.reader.assert_not_called()

    def test_afernoon(self):
        self.reader.return_value = dict(action="clarify", query="events", clarify="What is the earliest start time?")
        self.ask("Anything happening Wednesday afernoon?")
        self.assertEqual(self.s.filters["start_time_from"], "12:00")
        self.assertEqual(self.s.filters["start_time_to"], "16:59")
        self.assertEqual(list(self.s.filters["weekdays"]), [2])

    def test_add_period(self):
        from day_times import validate
        self.reader.return_value = dict(action="search", query="events", filter_updates={"weekdays":[5,6]})
        self.ask("Find events on Saturday morning or Sunday evening")
        self.assertIn("Monday", self.ask("Can you also include Monday?"))
        self.agent._search.assert_called_once()
        self.ask("Monday afternoon")
        rules = self.s.filters["day_times"]
        validate(rules)
        self.assertEqual(len(rules), 3)
        for day, hour, expected in [(19,11,True),(19,12,False),(20,16,False),(20,17,True),
                                    (21,11,False),(21,12,True),(21,16,True),(21,17,False)]:
            self.assertEqual(matches(rules,dict(start_date=f"2026-12-{day}",start_time=f"{hour}:00")),expected)

    def test_short_numbers(self):
        rows = [dict(self.s.last_occurrences[0], event_id=i+100, display_card_index=1,
                     display_occurrence_index=i, start_time=f"{i-10}:00") for i in range(20,25)]
        self.s.last_occurrences = rows
        msg = self.agent._handle_travel_weather(self.s, {"travel":True, "target":"first event"}, "", {})["message"]
        self.assertEqual(msg.count("Community Board Transit Meeting"),1)
        self.assertIn("2) Sun, Dec 20, 2026 · 11:00 AM",msg)
        self.assertIn("remotely", self.ask("2"))
        self.assertEqual(self.s.selected_occurrence_id,121)
        self.assertEqual(self.agent._shift_answer(self.s, "row 22", rows)[0]["event_id"],122)

    def test_calendar_option(self):
        rows = [dict(row, display_occurrence_index=i+20) for i,row in enumerate(self.s.last_occurrences)]
        self.s.pending_calendar = dict(state="choose_event", candidates=rows, calendar={})
        self.agent._propose_event_add = Mock(return_value={"message":"preview"})
        self.assertEqual(self.ask("option 2"), "preview")
        self.assertEqual(self.agent._propose_event_add.call_args.args[1]["event_id"],2)

    def test_overview_after_start(self):
        self.s.last_occurrences[0]["description"] = "Pack produce."
        self.assertIn("13:00", self.ask("what time does the first event start?"))
        self.assertIn("Pack produce.", self.ask("tell me more about it"))
        self.assertIn("Pack produce.", self.ask("Describe the first one"))
        self.reader.assert_not_called()

    def grouped(self):
        self.s.last_occurrences[1].update(display_card_index=2, description="Discuss housing.")
        self.s.last_occurrences.append(dict(self.s.last_occurrences[1], event_id=43, start_time="15:30"))

    def test_card_number_and_slot(self):
        self.grouped()
        msg = self.ask("can you tell me about the second vent?")
        self.assertIn("Discuss housing.", msg)
        self.assertIn("2) Sun", msg)
        self.assertIn("1:00 PM", self.ask("the second event, first time slot"))
        self.assertEqual(self.s.selected_occurrence_id, 2)
        self.ask("tell me about the second event")
        self.assertIn("3:30 PM", self.ask("the second time slot"))
        self.assertEqual(self.s.selected_occurrence_id, 43)

    def test_grouped_time_question(self):
        self.grouped()
        self.assertIn("2) Sun", self.ask("when does the second event start?"))
        self.assertIn("15:30", self.ask("2"))

    def test_weekday_additions(self):
        for first, last, question, answer, final in [
                ("Friday evening or Saturday afternoon",19,"Can we include Sunday too?","Sunday morning",20),
                ("Tuesday morning or Thursday evening",15,"Also add Wednesday","Any time is fine on Wednesday",17)]:
            self.s = Session()
            self.reader.return_value = dict(action="search",query="events", filter_updates={
                "date_from":"2026-12-18" if last==19 else "2026-12-15","date_to":f"2026-12-{last}"})
            self.ask("Find events " + first)
            self.assertEqual(self.s.filters["date_to"],"2026-12-19" if last==19 else "2026-12-17")
            self.assertIn("What time",self.ask(question))
            self.ask(answer)
            self.assertEqual(len(self.s.filters["day_times"]),3)
            self.assertEqual(self.s.filters["date_to"],f"2026-12-{final}")

    def test_transposed_periods(self):
        for text,key,value in [("Volunteer opportunities Friday afternono","start_time_from","12:00"),
                               ("Events on Sunday mornign","start_time_to","11:59")]:
            self.s = Session()
            self.reader.return_value = dict(action="clarify",query="events",clarify="What is the latest start time?")
            self.ask(text)
            self.assertEqual(self.s.filters[key],value)

    def test_more_after_location(self):
        self.grouped()
        self.assertIn("Discuss housing.", self.ask("Could you tell me about the second event?"))
        self.assertIn("Discuss housing.", self.ask("the first time"))
        self.assertIn("Queens Housing Forum", self.ask("where is it"))
        self.assertIn("Discuss housing.", self.ask("can you tell me more"))
        self.assertEqual(self.s.selected_occurrence_id, 2)
        self.reader.assert_not_called()

    def test_explicit_day_addition(self):
        self.reader.return_value = dict(action="search", query="parks", filter_updates={
            "date_from":"2026-12-19", "date_to":"2026-12-20", "boroughs":["Queens"]})
        self.ask("Find events Saturday morning or Sunday afternoon")
        self.ask("Can you add Monday evening too?")
        self.assertEqual(self.s.filters["date_to"], "2026-12-21")
        self.assertEqual(list(self.s.filters["boroughs"]), ["Queens"])
        msg = self.ask("what time and date filters are youusing?")
        for label in ("Saturday morning", "Sunday afternoon", "Monday evening"):
            self.assertIn(label, msg)
        self.reader.assert_called_once()

    def test_add_clock(self):
        self.reader.return_value = dict(action="search", query="parks")
        self.ask("Saturday morning or Sunday evening")
        self.ask("add Monday after 5 pm")
        self.assertEqual(self.s.filters["day_times"][-1]["clock"],"17:00")
        self.assertIn("AM or PM", self.ask("also add Tuesday before 6:30"))
        self.ask("pm")
        self.assertEqual(self.s.filters["day_times"][-1],
                         dict(days=[1], op="before", field="start", clock="18:30"))
        self.assertEqual(len(self.s.filters["day_times"]), 4)

    def test_correct_shift_after_travel(self):
        self.grouped()
        for index, row in enumerate(self.s.last_occurrences):
            row.update(attendance_mode="in_person", street_address=f"{index+1} Main Street")
        self.ask("What time does the second event start?")
        self.ask("the first option")
        self.agent.travel_time = Mock(return_value=dict(status="ok", method="public transit",duration_minutes=23))
        self.agent._handle_travel_weather(self.s, dict(travel=True, event_id=2,
            origin="Penn Station", method="public transit"), "", {"tool_calls":[]})
        reply = self.ask("sorry i mean the second option actually")
        self.assertIn("23 minutes", reply)
        self.assertIn("3:30 PM", reply)
        self.assertEqual(self.s.selected_occurrence_id, 43)
        self.assertEqual(self.agent.travel_time.call_count, 2)
        self.assertIn("3 Main Street", self.agent.travel_time.call_args.args[1])
        self.assertNotIn("Penn Station", str(self.s.snapshot()))

    def test_followup_number_is_slot_on_second_card(self):
        self.grouped()
        self.s.last_occurrences[0].update(display_card_index=1, display_occurrence_index=1)
        self.s.last_occurrences[1].update(display_occurrence_index=2, start_time="09:00")
        self.s.last_occurrences[2].update(display_occurrence_index=3, start_time="11:30")
        self.s.last_occurrences.append(dict(self.s.last_occurrences[1], event_id=55,
                                            display_occurrence_index=4, start_date="2026-12-21"))
        self.assertIn("Which time",self.ask("when does the second one start?"))
        self.assertIn("09:00",self.ask("3"))
        self.assertEqual(self.s.selected_occurrence_id,55)
        self.assertIn("11:30",self.ask("what about 2"))
        self.assertEqual(self.s.selected_occurrence_id,43)
        self.assertIn("13:00",self.ask("what about the first event?"))
        self.assertEqual(self.s.selected_occurrence_id,1)
        self.reader.assert_not_called()

    def weekday_search(self):
        self.reader.return_value = dict(action="search",query="volunteering",
            filter_updates=dict(date_from="2026-12-16",date_to="2026-12-17",boroughs=["Queens"]))
        self.ask("Find events Wednesday morning or Thursday evening.")

    def test_add_friday_also(self):
        self.weekday_search()
        self.ask("can you look for fri afternoon also")
        self.assertEqual(self.s.filters["date_to"],"2026-12-18")
        self.assertEqual(list(self.s.filters["boroughs"]),["Queens"])
        self.assertNotIn("start_time_from",self.s.filters)
        msg = self.ask("what tiem filters are you using for what days")
        for part in ("Wednesday morning","Thursday evening","Friday afternoon"):
            self.assertIn(part,msg)
        self.reader.assert_called_once()

    def test_add_second_window_on_same_day(self):
        self.weekday_search()
        self.ask("can you add wed after 6pm also?")
        self.ask("also include after 6pm on Wednesday")
        rules = self.s.filters["day_times"]
        self.assertEqual(len(rules),3)
        for day,clock,expected in [(16,"09:00",True),(16,"15:00",False),(16,"18:00",False),
                                   (16,"18:01",True),(17,"10:00",False),(17,"17:30",True)]:
            self.assertEqual(matches(rules,dict(start_date=f"2026-12-{day}",start_time=clock)),expected)
        self.reader.assert_called_once()

    def test_replacement_is_not_addition(self):
        from day_times import schedule_addition
        from agent import _DAY_NUMBERS
        for message in ("Friday afternoon instead","only Wednesday evening","add food events in Queens"):
            self.assertIsNone(schedule_addition(message.lower(), _DAY_NUMBERS))

    def test_unknown_addition_does_not_clear_filters(self):
        self.weekday_search()
        previous = dict(self.s.filters)
        self.reader.return_value = dict(action="search", query="events", reset=True,
                                       filter_updates={"weekdays":[4]})
        self.assertIn("kept your current schedule", self.ask("Could Friday around lunch work too?"))
        self.assertEqual(previous,self.s.filters)
        self.agent._search.assert_called_once()

    def test_new_window_after_clarification(self):
        self.weekday_search()
        self.assertIn("other time",self.ask("add Wednesday"))
        self.ask("evening")
        self.assertEqual(len(self.s.filters["day_times"]),3)

    def test_added_day_survives_clarification(self):
        for prompt, reply, op, clock in [
                ("can you add wed also actually?", "afternoon wed", "afternoon", "12:00"),
                ("could we include wed too?", "after 4pm", "after", "16:00"),
                ("Would Wednesday around lunch work too?", "Wednesday afternoon", "afternoon", "12:00"),
                ("Would Wednesday around lunch work too?", "after4pm", "after", "16:00")]:
            with self.subTest(prompt=prompt, reply=reply):
                self.s = Session()
                self.reader.return_value = dict(action="search", query="parks",
                    filter_updates=dict(date_from="2026-12-15", date_to="2026-12-17",
                                        boroughs=["Queens"], setting="indoor"))
                self.ask("Find events Tuesday morning or Thursday evening.")
                first = list(self.s.filters["day_times"])
                self.reader.return_value = dict(action="search", query="events", reset=True,
                    filter_updates=dict(weekdays=[2],start_time_from="16:00"))
                self.agent._search.reset_mock()
                self.assertIn("Wednesday",self.ask(prompt))
                self.agent._search.assert_not_called()
                self.assertEqual(first, self.s.filters["day_times"])
                self.assertEqual(self.ask(reply), "results")
                self.agent._search.assert_called_once()
                self.assertEqual(self.s.filters["day_times"],first + [
                    dict(days=[2],op=op,clock=clock,field="start")])
                self.assertEqual(self.s.filters["setting"], "indoor")
                self.assertEqual(self.s.query,"parks")
                self.assertIsNone(self.s.pending_clarification)
                self.assertNotIn("start_time_from",self.s.filters)

    def test_direct_added_clock_spacing(self):
        for prompt, clock in [("can you add wed after4pm also actually?", "16:00"),
                              ("can you add wed after 6pm as well?", "18:00"),
                              ("Actually, please add Wed after 4 p.m. too", "16:00")]:
            self.s = Session()
            self.reader.return_value = dict(action="search",query="events")
            self.ask("Find events Tuesday morning or Thursday evening.")
            self.assertEqual(self.ask(prompt),"results", prompt)
            self.assertEqual(len(self.s.filters["day_times"]),3)
            self.assertEqual(self.s.filters["day_times"][-1]["clock"],clock)

    def test_alternatives_same_day_catalog(self):
        from datetime import date, timedelta
        from tests import test_unit_checks
        import scrape_events
        fixture = test_unit_checks.Regression()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        first = date.fromisoformat(fixture.day)
        sat = first + timedelta(days=(5-first.weekday()) % 7 + 7)
        for i,clock in enumerate(["10:59","11:00","12:30","17:00","17:01","18:00"]):
            scrape_events.save(fixture.db,"Fixture",[dict(title=f"Slot {i}",
                location_text="Library",source_url=f"https://example.org/{i}",
                start_date=(sat+timedelta(days=int(i==5))).isoformat(),start_time=clock)])
        for text in ["what events are on sat before 11am or after 5pm",
                     "before 11am or after 5pm on Saturday"]:
            self.s = Session()
            self.reader.return_value = dict(action="search", query="events",
                filter_updates=dict(weekdays=[5], start_time_to="11:00"))
            self.assertEqual(self.ask(text),"results")
            result = fixture.tool.search_events("", filters=self.s.filters)
            self.assertEqual({r["title"] for r in result["events"]},{"Slot 0","Slot 4"})
            self.assertIn("after 17:00",self.ask("what date and time filters areyou using"))

    def test_shared_day_ambiguity(self):
        self.reader.return_value = dict(action="search", query="events")
        self.assertIn("Saturday",self.ask("events on Saturday before 11am or after 5"))
        self.agent._search.assert_not_called()
        self.ask("PM")
        self.assertEqual([r["days"] for r in self.s.filters["day_times"]],[[5],[5]])
        self.assertEqual([r["clock"] for r in self.s.filters["day_times"]],["11:00","17:00"])

    def test_two_extra_windows_with_pending_day(self):
        self.weekday_search()
        self.ask("add Friday")
        self.ask("before 11am or after 5pm")
        self.assertEqual(len(self.s.filters["day_times"]),4)
        self.assertEqual(self.s.filters["date_to"],"2026-12-18")
        self.assertFalse(matches(self.s.filters["day_times"],dict(start_date="2026-12-18",start_time="15:00")))

    def test_cancel_and_retry_added_day(self):
        self.weekday_search()
        previous = dict(self.s.filters)
        self.ask("Can you add Friday actually?")
        self.ask("never mind")
        self.assertIsNone(self.s.pending_clarification)
        self.assertEqual(previous, self.s.filters)
        self.ask("add fri before 11am or after 5pm")
        self.assertEqual(len(self.s.filters["day_times"]),4)
        self.assertEqual(self.s.filters["date_to"],"2026-12-18")

    def test_clarify_clock_added_day(self):
        self.weekday_search()
        self.ask("Could we add Friday also actually?")
        self.assertIn("AM or PM",self.ask("after 4"))
        self.ask("PM")
        self.assertEqual(self.s.filters["day_times"][-1],
                         dict(days=[4],op="after",field="start",clock="16:00"))
        self.assertEqual(len(self.s.filters["day_times"]),3)


class SameDateAlternatives(unittest.TestCase):
    def setUp(self):
        from datetime import datetime
        self.reader = Mock(return_value=dict(action="search", query="events",
            filter_updates={"weekdays":[6], "start_time_to":"13:00"}))
        self.agent = Agent(None, None, self.reader, now=lambda: datetime(2026,12,14,10))
        self.agent._search = Mock(return_value={"message":"results"})
        self.s = Session()

    def ask(self, text):
        return self.agent.handle(self.s, text)["message"]

    def test_sunday_windows(self):
        for suffix, cutoff in [("3mp","15:00"),("5pm","17:00"),("3:30mp","15:30")]:
            self.s = Session()
            self.assertEqual(self.ask("can you show me events for sunday before 1pm or after "+suffix),"results")
            self.assertEqual(self.s.filters, {"day_times":[
                dict(days=[6],field="start",op="before",clock="13:00"),
                dict(days=[6],field="start",op="after",clock=cutoff)]})

    def test_unclear_second_time(self):
        for bad in ["3", "3xm"]:
            self.s = Session()
            self.agent._search.reset_mock()
            self.assertIn("Sunday", self.ask("Sunday before 1pm or after "+bad))
            self.agent._search.assert_not_called()
            self.assertEqual(self.ask("4pm"),"results")
            self.assertEqual([r["clock"] for r in self.s.filters["day_times"]],["13:00","16:00"])

    def test_tomorrow_clarify_and_retain_morning(self):
        self.assertIn("Tuesday",self.ask("events tomorrow morning or after 8"))
        self.agent._search.assert_not_called()
        self.ask("pm")
        self.assertEqual(self.s.filters["date_to"],"2026-12-15")
        self.assertEqual([r["op"] for r in self.s.filters["day_times"]],["morning","after"])

    def test_relative_day_rollover(self):
        from datetime import datetime
        self.agent.now = lambda: datetime(2026,12,31,23,59)
        for word, day in [("today","2026-12-31"),("tomorrow","2027-01-01")]:
            self.s=Session()
            self.assertEqual(self.ask(f"before 11am or after 5pm {word}"),"results")
            self.assertEqual(self.s.filters["date_from"],day)
            self.assertEqual(self.s.filters["date_to"],day)

    def test_catalog_morning_or_after_eight(self):
        import scrape_events
        from datetime import datetime, timedelta
        from tests.test_unit_checks import Regression
        fixture = Regression()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        target = datetime.fromisoformat(fixture.day)
        for i, clock in enumerate(["11:59","12:00","18:00","20:00","20:01","10:00"]):
            scrape_events.save(fixture.db,"Fixture",[dict(title=f"Window {i}",location_text="Library",
                start_date=(target + timedelta(days=7 if i==5 else 0)).date().isoformat(),
                start_time=clock,source_url=f"https://example.org/time/{i}")])
        self.reader.return_value = dict(action="clarify", clarify="What is the latest start time?",
            query="events",filter_updates=dict(start_time_to="12:00"))
        agent = Agent(fixture.tool,fixture.store,self.reader,now=lambda:target-timedelta(days=1))
        reply = agent.handle(self.s, "can you show me events for tomorrow morning or after 8pm")
        self.assertEqual({r["title"] for r in reply["events"]},{"Window 0","Window 4"},reply["message"])
        self.assertEqual(self.s.filters["date_from"],fixture.day)
        self.assertEqual(self.s.filters["date_to"],fixture.day)
