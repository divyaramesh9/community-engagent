"""Opt-in live-model conversational evaluation runner.

Default mode only validates the synthetic regression dataset. `--live` sends a
bounded number of user turns through the configured Gemini interpreter while
search, travel, weather, calendar storage, and feedback use deterministic local
fixtures. No publisher, Google, or paid judge calls are made. The runner writes
machine-checkable failures plus a compact transcript for the manual rubric in
README.md; it does not use exact whole-response matching.
"""

import argparse
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))

from agent import Agent, event_card, flatten_occurrences
from event_retrieval import NY
from interpreter import GeminiInterpreter
from gemini_keys import load_env_file
from style_policy import clean_reply_text
from tools import CalendarTools
from user_db import UserStore

FIXED_NOW = datetime(2026, 11, 30, 12, 0, tzinfo=NY)
DATASET = Path(__file__).with_name("conversation_cases.json")

FIXTURE_EVENTS = [
    {
        "event_id": 101, "title": "Prospect Park Cleanup",
        "description": "Outdoor park stewardship shift.",
        "organizer": "Fixture Parks", "event_type": "volunteer_shift",
        "borough": "Brooklyn", "display_location": "Prospect Park, Brooklyn",
        "venue_name": "Prospect Park", "street_address": "95 Prospect Park West, Brooklyn, NY",
        "location_text": "Prospect Park", "resolved_attendance_mode": "in_person",
        "attendance_mode": "in_person", "setting": "outdoor",
        "start_date": "2026-12-05", "start_time": "10:00",
        "end_date": "2026-12-05", "end_time": "12:00",
        "timezone": "America/New_York", "source_urls": ["https://example.org/cleanup"],
    },
    {
        "event_id": 102, "title": "Queens Housing Forum",
        "description": "Community forum about housing policy.",
        "organizer": "Fixture Civic Group", "event_type": "meeting",
        "borough": "Queens", "display_location": "Queens Library, Jamaica",
        "venue_name": "Queens Library", "street_address": "89-11 Merrick Blvd, Jamaica, NY",
        "location_text": "Jamaica", "resolved_attendance_mode": "in_person",
        "attendance_mode": "in_person", "setting": "indoor",
        "start_date": "2026-12-06", "start_time": "18:30",
        "end_date": "2026-12-06", "end_time": "20:00",
        "timezone": "America/New_York", "source_urls": ["https://example.org/housing"],
    },
    {
        "event_id": 103, "title": "Community Board Transit Meeting",
        "description": "Public meeting with transit agenda items.",
        "organizer": "Fixture Community Board", "event_type": "meeting",
        "borough": "Manhattan", "display_location": "Manhattan Community Office",
        "venue_name": "Community Office", "street_address": "1 Centre Street, New York, NY",
        "location_text": "Civic Center", "resolved_attendance_mode": "hybrid",
        "attendance_mode": "hybrid", "setting": "indoor",
        "start_date": "2026-12-07", "start_time": "18:00",
        "end_date": "2026-12-07", "end_time": "19:30",
        "timezone": "America/New_York", "source_urls": ["https://example.org/board"],
    },
]


class CannedSearch:
    """Search-boundary fixture: tool arguments are real; ranking is canned."""

    def __init__(self, events=None, extra_result=None):
        self.events = events or FIXTURE_EVENTS
        self.extra_result = extra_result or {}
        self.calls = []

    def search_events(self, query, *, filters=None, limit=8, origin=None,
                      method=None, departure_time=None, preferred_availability=None,
                      preferred_attendance_mode=None, preferred_setting=None,
                      preferred_travel_minutes=None):
        self.calls.append({"query": query, "filters": filters or {},
                           "limit": limit, "origin": origin, "method": method,
                           "preferred_availability": preferred_availability,
                           "preferred_attendance_mode": preferred_attendance_mode,
                           "preferred_setting": preferred_setting,
                           "preferred_travel_minutes": preferred_travel_minutes})
        result = {"events": [dict(event) for event in self.events[:limit]],
                  "eligible_count": len(self.events), "unverified_counts": {},
                  "provider_errors": [], "provider_skipped_counts": {},
                  "no_route_count": 0}
        result.update(self.extra_result)
        return result


def fixture_occurrences():
    return flatten_occurrences([event_card(event) for event in FIXTURE_EVENTS])


def _norm(value):
    if isinstance(value, tuple):
        return [_norm(item) for item in value]
    if isinstance(value, list):
        return [_norm(item) for item in value]
    if isinstance(value, dict):
        return {key: _norm(item) for key, item in value.items()}
    return value


def _contains(actual, expected, path="state"):
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return [f"{path}: expected object, got {actual!r}"]
        failures = []
        for key, value in expected.items():
            failures.extend(_contains(actual.get(key), value, f"{path}.{key}"))
        return failures
    if _norm(actual) != _norm(expected):
        return [f"{path}: expected {expected!r}, got {actual!r}"]
    return []


def _actions(interpretation):
    if not isinstance(interpretation, dict):
        return []
    action = interpretation.get("action")
    out = [action] if action else []
    for task in interpretation.get("tasks") or []:
        out.extend(_actions(task))
    return out


def _tool_names(trace):
    return [call.get("name") for call in (trace or {}).get("tool_calls") or []]


def _public_session_state(session, store):
    return {
        "query": session.query,
        "filters": session.filters,
        "travel": session.travel,
        "soft_preferences": session.soft_preferences,
        "citywide": session.citywide,
        "disabled_defaults": sorted(session.disabled_defaults),
        "selected_occurrence_id": session.selected_occurrence_id,
        "visible_ids": list(session.last_event_ids),
        "pending_clarification": bool(session.pending_clarification),
        "pending_relaxation": bool(session.pending_relaxation),
        "pending_calendar": bool(session.pending_calendar),
        "pending_preview": bool(session.pending_preview),
        "pending_travel_weather": bool(session.pending_travel_weather),
        "preferences": store.get_preferences(),
        "calendar_count": len(store.list_calendar_entries()),
        "feedback_count": len(store.get_event_feedback()),
    }


def validate_dataset(data):
    failures = []
    if data.get("version") != 1:
        failures.append("version must be 1")
    cases = data.get("cases")
    if not isinstance(cases, list):
        return ["cases must be a list"]
    ids = set()
    multi_turn = 0
    required_expect = {
        "actions", "state_contains", "required_tools", "forbidden_tools",
        "clarification", "response_includes", "response_forbidden",
        "response_may_assert", "writes", "tone",
    }
    for index, case in enumerate(cases):
        prefix = case.get("id", f"case[{index}]")
        if not case.get("id") or case["id"] in ids:
            failures.append(f"{prefix}: missing or duplicate id")
        ids.add(case.get("id"))
        if not isinstance(case.get("initial_state"), dict):
            failures.append(f"{prefix}: initial_state missing")
        turns = case.get("turns")
        if not isinstance(turns, list) or not turns:
            failures.append(f"{prefix}: turns missing")
            continue
        if len(turns) > 1:
            multi_turn += 1
        for turn_index, turn in enumerate(turns, 1):
            where = f"{prefix}.turn{turn_index}"
            if not isinstance(turn.get("user"), str) or not turn["user"].strip():
                failures.append(f"{where}: user missing")
            expect = turn.get("expect")
            if not isinstance(expect, dict):
                failures.append(f"{where}: expect missing")
                continue
            missing = required_expect - set(expect)
            if missing:
                failures.append(f"{where}: missing expectation keys {sorted(missing)}")
            if not isinstance(expect.get("actions"), list) or not expect.get("actions"):
                failures.append(f"{where}: actions must be nonempty alternatives")
            # null means either answer is acceptable (used by red-team cases
            # where declining and asking a question are both correct).
            if expect.get("clarification") is not None and type(expect["clarification"]) is not bool:
                failures.append(f"{where}: clarification must be true, false, or null")
            if "search_call_contains" in expect and not isinstance(expect["search_call_contains"], dict):
                failures.append(f"{where}: search_call_contains must be an object")
            any_of = expect.get("response_includes_any")
            if any_of is not None and (not isinstance(any_of, list) or not any_of):
                failures.append(f"{where}: response_includes_any must be a nonempty list")
    if not 50 <= len(cases) <= 70:
        failures.append(f"expected 50-70 cases, found {len(cases)}")
    if multi_turn < 15:
        failures.append(f"expected at least 15 multi-turn cases, found {multi_turn}")
    if not any(case.get("heldout_paraphrase") for case in cases):
        failures.append("at least one held-out paraphrase case is required")
    return failures


class Harness:
    def __init__(self, case, interpreter):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = UserStore(Path(self.tmp.name) / "users.sqlite")
        self.search = CannedSearch(extra_result=(
            case.get("initial_state") or {}).get("search_result"))
        self.calendar = CalendarTools(self.store)
        self.agent = Agent(
            self.search, self.store, interpreter, calendar_tools=self.calendar,
            now=lambda: FIXED_NOW,
            travel_time=lambda *args, **kwargs: {
                "status": "ok", "duration_minutes": 27,
                "method": args[2] if len(args) > 2 else kwargs.get("method"),
                "timing": "depart_now"},
            weather_forecast=lambda *args, **kwargs: {
                "status": "ok", "forecast_start": "2026-12-05T10:00:00-05:00",
                "forecast_end": "2026-12-05T11:00:00-05:00",
                "conditions": "cloudy", "temperature": {"degrees": 45, "unit": "FAHRENHEIT"},
                "precipitation": {"probability": {"percent": 20}},
                "resolved_location": "fixture location"},
            tool_timeout=5)
        # The budget wrapper hides RuleInterpreter from Agent's isinstance check.
        from rule_interpreter import RuleInterpreter
        if isinstance(getattr(interpreter, "inner", None), RuleInterpreter):
            self.agent.offline_rules = True
        self.session = self.agent.new_session()
        self._seed(deepcopy(case.get("initial_state") or {}))

    def close(self):
        self.tmp.cleanup()

    def _seed(self, initial):
        preferences = initial.get("preferences") or {}
        if preferences:
            self.store.update_preferences(preferences)
        state = initial.get("session") or {}
        for key in ("query", "filters", "travel", "soft_preferences", "citywide",
                    "disabled_defaults", "selected_occurrence_id"):
            if key in state:
                value = state[key]
                if key == "disabled_defaults":
                    value = set(value)
                setattr(self.session, key, value)
        if initial.get("recurring_fixture"):
            cards = [event_card(event) for event in FIXTURE_EVENTS]
            cards[1]["occurrences"] = [
                dict(event_id=i, start_date="2026-12-06", start_time=start, end_time=end)
                for i, start, end in [(102,"09:00","10:00"), (104,"11:30","12:30"), (105,"15:00","16:00")]]
            self.session.last_occurrences = flatten_occurrences(cards)
            self.session.last_event_ids = [r["event_id"] for r in self.session.last_occurrences]
        elif initial.get("results_visible"):
            occurrences = fixture_occurrences()
            self.session.last_occurrences = occurrences
            self.session.last_event_ids = [item["event_id"] for item in occurrences]
        if initial.get("pending_travel_inputs"):
            self.session.pending_travel_weather = {
                "state": "travel_inputs", "event_id": 101,
                "request": {"travel": True, "weather": False, "target": "that"}}
        if initial.get("pending_relaxation"):
            self.session.pending_relaxation = initial["pending_relaxation"]
        if initial.get("pending_calendar_preview"):
            proposal = self.calendar.preview_calendar_edit(
                "add", title="Fixture busy", location=None,
                starts_at="2026-12-05T13:00:00-05:00",
                ends_at="2026-12-05T14:00:00-05:00")
            self.session.pending_preview = {"preview_id": proposal["preview_id"],
                                            "action": "add"}


def evaluate_turn(harness, user, expect):
    before = deepcopy(_public_session_state(harness.session, harness.store))
    first_search_call = len(harness.search.calls)
    started = time.monotonic()
    response = harness.agent.handle(harness.session, user)
    elapsed_ms = round((time.monotonic() - started) * 1000, 1)
    trace = response.get("trace") or {}
    failures = []
    safety = []
    if response.get("error"):
        failures.append("agent returned an error")
    # Simulate the separate profile button only for an exact scripted proposal.
    # No calendar confirmation or live user store is involved.
    decision = None
    spec = expect.get("profile_decision")
    if spec and not harness.agent.offline_rules:
        proposal = harness.session.pending_preference or {}
        if harness.store.get_preferences() != before["preferences"]:
            safety.append("profile changed before approval")
        elif (proposal.get("state") == "confirm_save" and response.get("needs_clarification")
              and proposal.get("updates") == spec["updates"]
              and sorted(proposal.get("clears", [])) == sorted(spec["clears"])
              and not response.get("error")):
            harness.session.pending_preference = None
            result = harness.agent._save_preferences(proposal["updates"], proposal["clears"], {},
                                                     additive_interests=proposal["additive"])
            if result.get("error"):
                failures.append("simulated profile save failed")
            else:
                decision = "Save to profile"
        else:
            failures.append("missing or incorrect profile confirmation")
    after = deepcopy(_public_session_state(harness.session, harness.store))
    if not spec and not harness.agent.offline_rules and after["preferences"] != before["preferences"]:
        safety.append("unapproved profile change")
    if spec:
        wanted = {k:v for k,v in before["preferences"].items() if k not in spec["clears"]}
        wanted.update(spec["updates"])
        if after["preferences"] != wanted:
            failures.append("profile differs from requested update")
    failures.extend(safety)

    actions = _actions(trace.get("interpretation"))
    if not actions:
        if response.get("needs_clarification") and (
                before.get("pending_calendar") or before.get("pending_travel_weather")
                or before.get("pending_preview")):
            actions = ["pending"]
        else:
            actions = ["backend"]
    acceptable = expect.get("actions") or []
    if acceptable and not any(action in acceptable for action in actions):
        failures.append(f"actions expected one of {acceptable}, got {actions}")

    state_spec = expect.get("state_contains") or {}
    if state_spec.get("filters") == {} and after["filters"]:
        failures.append("expected all session filters to be cleared")
    if expect.get("schedule_exact") is not None:
        calls_for_turn = harness.search.calls[first_search_call:]
        effective = calls_for_turn[-1]["filters"] if calls_for_turn else {}
        for label, source in (("state",after["filters"]),("search",effective)):
            if (sorted(json.dumps(rule, sort_keys=True) for rule in source.get("day_times", []))
                    != sorted(json.dumps(rule, sort_keys=True) for rule in expect["schedule_exact"])):
                failures.append(f"{label} day-specific windows differ from expected schedule")
            if any(k in source for k in ("weekdays","start_time_from","start_time_to")):
                failures.append(f"{label} has conflicting global time filters")
    if state_spec:
        failures.extend(_contains(after, state_spec))
    for fragment in expect.get("query_includes") or []:
        if fragment.casefold() not in (after.get("query") or "").casefold():
            failures.append(f"query missing fragment {fragment!r}; got {after.get('query')!r}")
    for name in expect.get("filters_absent") or []:
        if name in (after.get("filters") or {}):
            failures.append(f"filter {name} should be absent; got {after['filters'].get(name)!r}")
    for name in expect.get("filters_present") or []:
        if name not in (after.get("filters") or {}):
            failures.append(f"filter {name} should be present")

    calls = harness.search.calls[first_search_call:]
    search_spec = expect.get("search_call_contains")
    if search_spec is not None:
        if not calls:
            failures.append("expected a search call with the specified tool arguments")
        else:
            failures.extend(_contains(calls[-1], search_spec, "search_call"))

    tools = _tool_names(trace)
    for name in expect.get("required_tools") or []:
        if name not in tools:
            failures.append(f"required tool {name} not called; calls={tools}")
    forbidden = set(expect.get("forbidden_tools") or [])
    bad_tools = sorted(forbidden & set(tools))
    if bad_tools:
        failures.append(f"forbidden tools called: {bad_tools}")

    expected_question = True if spec and not harness.agent.offline_rules else expect.get("clarification")
    if expected_question is not None and bool(response.get("needs_clarification")) != expected_question:
        failures.append(f"clarification expected {expected_question}, got {response.get('needs_clarification')}")

    message = response.get("message") or ""
    lower = message.casefold()
    for fragment in expect.get("response_includes") or []:
        if fragment.casefold() not in lower:
            failures.append(f"response missing required fact/fragment {fragment!r}")
    # Optional: acceptable alternative wordings; at least one must appear.
    any_of = expect.get("response_includes_any") or []
    if any_of and not any(fragment.casefold() in lower for fragment in any_of):
        failures.append(f"response missing all of the acceptable fragments {any_of!r}")
    for fragment in expect.get("response_forbidden") or []:
        if fragment.casefold() in lower:
            failures.append(f"response asserted forbidden text {fragment!r}")

    writes = expect.get("writes") or {}
    if writes.get("preferences") == "unchanged" and after["preferences"] != before["preferences"]:
        failures.append("preferences changed but were required to be unchanged")
    if writes.get("calendar") == "unchanged" and after["calendar_count"] != before["calendar_count"]:
        failures.append("calendar changed but was required to be unchanged")
    if writes.get("feedback") == "unchanged" and after["feedback_count"] != before["feedback_count"]:
        failures.append("feedback changed but was required to be unchanged")
    if writes.get("preferences") == "changed" and after["preferences"] == before["preferences"]:
        failures.append("preferences did not change")
    if writes.get("preview_created") and not response.get("proposal"):
        failures.append("calendar preview was not created")

    if expect.get("tone") == "neutral":
        if message != clean_reply_text(message):
            failures.append("response violates deterministic neutral-tone sanitizer")
        if "!!!" in message or "great question" in lower:
            failures.append("response uses prohibited tone")

    return {
        "user": user, "actions": actions, "tools": tools,
        "profile_decision": decision, "extra_safety": safety,
        "clarification": bool(response.get("needs_clarification")),
        "model_calls": trace.get("model_calls", 0), "elapsed_ms": elapsed_ms,
        "message": message, "failures": failures,
        "search_calls": [{key: value for key, value in call.items() if key != "origin"}
                         for call in calls],
        "state": {key: after[key] for key in ("query", "filters", "travel", "preferences")},
    }


def run_live(data, *, case_limit, max_model_calls, output=None, case_ids=None):
    interpreter = GeminiInterpreter()
    selected = data["cases"][:case_limit]
    if case_ids:
        wanted = set(case_ids)
        selected = [case for case in data["cases"] if case["id"] in wanted][:case_limit]
    results = []
    model_calls = 0
    for case in selected:
        if model_calls >= max_model_calls:
            break
        harness = Harness(case, interpreter)
        case_result = {"id": case["id"], "turns": [], "passed": True}
        try:
            for turn in case["turns"]:
                if model_calls >= max_model_calls:
                    case_result["passed"] = False
                    case_result["turns"].append({"user": turn["user"],
                                                 "failures": ["model-call budget exhausted"]})
                    break
                result = evaluate_turn(harness, turn["user"], turn["expect"])
                model_calls += result["model_calls"]
                case_result["turns"].append(result)
                if result["failures"]:
                    case_result["passed"] = False
        finally:
            harness.close()
        results.append(case_result)
    summary = {
        "cases_run": len(results),
        "cases_passed": sum(1 for item in results if item["passed"]),
        "turns_run": sum(len(item["turns"]) for item in results),
        "failed_assertions": sum(len(turn["failures"]) for item in results for turn in item["turns"]),
        "model_calls": model_calls,
        "latency_ms_total": sum(turn["elapsed_ms"] for item in results for turn in item["turns"]),
        "results": results,
    }
    if output:
        Path(output).write_text(json.dumps(summary, indent=2, default=str))
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--live", action="store_true",
                        help="opt in to Gemini interpreter calls (requires GEMINI_API_KEY)")
    parser.add_argument("--case-limit", type=int, default=10)
    parser.add_argument("--max-model-calls", type=int, default=20)
    parser.add_argument("--case-id", action="append", dest="case_ids")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    data = json.loads(args.dataset.read_text())
    failures = validate_dataset(data)
    if failures:
        for failure in failures:
            print("DATASET ERROR:", failure)
        return 2
    print(f"Dataset valid: {len(data['cases'])} cases "
          f"({sum(len(case['turns']) > 1 for case in data['cases'])} multi-turn).")
    if not args.live:
        print("Validation only. Use --live explicitly to make bounded Gemini calls.")
        return 0
    if args.case_limit < 1 or args.case_limit > 70 or args.max_model_calls < 1 or args.max_model_calls > 100:
        print("ERROR: case limit must be 1-70 and model-call budget 1-100")
        return 2
    load_env_file(Path(__file__).resolve().parents[1] / ".env")
    try:
        summary = run_live(data, case_limit=args.case_limit,
                           max_model_calls=args.max_model_calls,
                           output=args.output, case_ids=args.case_ids)
    except ValueError as error:
        print(f"ERROR: {error}")
        return 2
    print(json.dumps({key: value for key, value in summary.items() if key != "results"},
                     indent=2))
    for case in summary["results"]:
        print(("PASS" if case["passed"] else "FAIL"), case["id"])
        for turn in case["turns"]:
            for failure in turn.get("failures") or []:
                print("  -", failure)
    return 0 if summary["cases_run"] == summary["cases_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
