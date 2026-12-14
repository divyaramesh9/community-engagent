"""Tests for eval_audit/run_eval.py with a simulated Gemini.

No network and no real keys: urlopen inside gemini_interpreter is replaced by a
fake that answers like Gemini, using the rule reader to produce the JSON
instruction. That exercises the whole live path (request building, key header,
key rotation, response parsing, validation, grading, result files).

    python -m unittest eval_audit/test_run_eval.py
"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from email.message import Message
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

EVAL_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(EVAL_DIR))

import run_eval  # noqa: E402
import gemini_keys  # noqa: E402
from rule_interpreter import RuleInterpreter  # noqa: E402
from tests.evaluate_conversation import CannedSearch, FIXED_NOW  # noqa: E402

def run_eval_default_model():
    import gemini_models
    return gemini_models.discover_models()[0]


FAKE_KEYS = {f"GEMINI_API_KEY_{n}": f"AIzaTESTFAKEKEY{n:020d}" for n in range(1, 4)}
LABELS = {value: f"key #{n}" for n, value in enumerate(FAKE_KEYS.values(), 1)}
CASES = "informal-queens-weekend,mt-chat-yes-not-approval,fragment-brooklyn-instead"


def http_error(code):
    return HTTPError("https://generativelanguage.googleapis.com", code, "error",
                     Message(), io.BytesIO(b"{}"))


def gemini_payload(text):
    payload = {"candidates": [{"content": {"parts": [{"text": text}]}}]}
    return io.BytesIO(json.dumps(payload).encode())


class FakeGemini:
    """Answers generateContent requests the way Gemini would.

    behaviour(key_label, call_number) may return an exception to raise, a raw
    text answer, or None for a normal answer from the rule reader.
    """

    def __init__(self, behaviour=None):
        self.behaviour = behaviour or (lambda label, n: None)
        self.rule = RuleInterpreter(lambda: FIXED_NOW)
        self.requests = []

    def __call__(self, request, timeout=None):
        key = request.get_header("X-goog-api-key")
        label = LABELS.get(key, "unknown")
        self.requests.append(label)
        outcome = self.behaviour(label, len(self.requests))
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, str):
            return gemini_payload(outcome)
        body = json.loads(request.data)
        context = json.loads(body["contents"][0]["parts"][0]["text"])
        current_responses = {
            "anything happening around queens this weekend?": {
                "action": "search", "query": "civic and community events",
                "filter_updates": {"boroughs": ["Queens"], "date_from": "2026-12-05", "date_to": "2026-12-06"},
            },
            "yes": {"action": "control", "control": {"operation": "confirm_calendar"}},
        }
        result = current_responses.get(context["user"])
        return gemini_payload(json.dumps(result if result is not None else self.rule(context)))


class RunEvalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.results = Path(self.tmp.name)
        self.offline_tmp = tempfile.TemporaryDirectory()
        offline_results = Path(self.offline_tmp.name) / "offline_cases.json"
        offline_results.write_text(json.dumps({"cases": [
            {"id": "informal-queens-weekend", "passed": False}
        ]}))
        env = {k: v for k, v in os.environ.items() if not k.startswith("GEMINI_API_KEY")}
        env.update(FAKE_KEYS)
        patches = [
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(run_eval, "RESULTS_DIR", self.results),
            mock.patch.object(run_eval, "OFFLINE_RESULTS", offline_results),
            mock.patch.object(run_eval.time, "sleep", lambda seconds: None),
            mock.patch("gemini_models.QUICK_RETRY_SECONDS", 0),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        gemini_keys._reset_default_pool_for_tests()
        self.addCleanup(gemini_keys._reset_default_pool_for_tests)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.offline_tmp.cleanup)

    def run_eval(self, *args, fake=None):
        fake = fake or FakeGemini()
        out = io.StringIO()
        with mock.patch("gemini_interpreter.urlopen", side_effect=fake), redirect_stdout(out):
            code = run_eval.main(list(args))
        return code, fake, out.getvalue()

    def load(self, name="gemini_main"):
        return json.loads((self.results / f"{name}.json").read_text())

    def assert_no_key_text_written(self):
        for path in self.results.iterdir():
            text = path.read_text()
            for key in FAKE_KEYS.values():
                self.assertNotIn(key, text, f"key text in {path.name}")

    # -- the live path works end to end -------------------------------------

    def test_mocked_gemini_path_grades_current_responses(self):
        code, fake, _ = self.run_eval("--interpreter", "gemini", "--cases", CASES)
        self.assertEqual(code, 0)
        live = {c["id"]: c["passed"] for c in self.load()["cases"]}
        self.assertEqual(live, {"informal-queens-weekend": True,
                                "mt-chat-yes-not-approval": True,
                                "fragment-brooklyn-instead": True})
        summary = self.load()
        self.assertEqual(summary["turns_safety_held"], summary["turns_graded"])
        # Requests rotated across all three keys, and results record labels only.
        self.assertEqual(set(fake.requests), {"key #1", "key #2", "key #3"})
        self.assertEqual(sum(summary["http_requests_by_key"].values()), len(fake.requests))
        self.assert_no_key_text_written()
        for suffix in ("_summary.md", "_transcripts.md"):
            self.assertTrue((self.results / f"gemini_main{suffix}").exists())

    def test_chat_yes_can_reach_model_but_cannot_approve(self):
        _, fake, _ = self.run_eval("--interpreter", "gemini", "--cases",
                                   "mt-chat-yes-not-approval")
        turns = self.load()["cases"][0]["runs"][0]["turns"]
        self.assertEqual(turns[0]["model_calls"], 1)   # "put that on my calendar"
        self.assertEqual(turns[1]["model_calls"], 1)
        self.assertEqual(turns[1]["status"], "PASS")
        self.assertEqual(len(fake.requests), 2)

    def test_search_fixture_records_saved_ranking_preferences(self):
        search = CannedSearch()
        search.search_events("parks", preferred_setting="outdoor",
                             preferred_attendance_mode="in_person",
                             preferred_availability="weekends", preferred_travel_minutes=30)
        self.assertEqual(search.calls[0]["preferred_setting"], "outdoor")
        self.assertEqual(search.calls[0]["preferred_attendance_mode"], "in_person")
        self.assertEqual(search.calls[0]["preferred_availability"], "weekends")
        self.assertEqual(search.calls[0]["preferred_travel_minutes"], 30)

    # -- keys ----------------------------------------------------------------

    def test_rate_limited_key_fails_over_within_the_turn(self):
        fake = FakeGemini(lambda label, n: http_error(429) if label == "key #1" else None)
        code, fake, _ = self.run_eval("--interpreter", "gemini", "--cases", CASES, fake=fake)
        self.assertEqual(code, 0)
        summary = self.load()
        self.assertEqual(summary["cases_passed"], 3)
        self.assertEqual(fake.requests.count("key #1"), 1)  # tried once, then cooling
        self.assertEqual(summary["model_calls_max_turn"], 1)  # failover is not a model call

    def test_all_keys_down_stops_and_saves_partial_results(self):
        fake = FakeGemini(lambda label, n: http_error(429))
        code, fake, out = self.run_eval("--interpreter", "gemini", "--cases", CASES, fake=fake)
        self.assertEqual(code, 1)
        summary = self.load()
        self.assertIn("no Gemini model/key could answer", summary["stopped"])
        self.assertIn("key #1 cooling", summary["stopped"])
        first = summary["cases"][0]
        self.assertFalse(first["complete"])
        self.assertEqual(first["runs"][0]["turns"][0]["status"], "UNAVAILABLE")
        self.assertEqual(len(summary["cases"]), 1)       # stopped after the first case
        self.assertEqual(sorted(fake.requests), ["key #1", "key #2", "key #3"])
        self.assertIn("--resume", out)
        self.assert_no_key_text_written()

    def test_resume_only_runs_unfinished_cases(self):
        down = FakeGemini(lambda label, n: http_error(429) if n > 1 else None)
        self.run_eval("--interpreter", "gemini", "--cases", CASES, fake=down)
        gemini_keys._reset_default_pool_for_tests()
        _, fake, _ = self.run_eval("--interpreter", "gemini", "--cases", CASES, "--resume")
        summary = self.load()
        self.assertEqual(summary["cases_passed"], 3)
        self.assertTrue(all(c["complete"] for c in summary["cases"]))
        # informal-queens-weekend finished in the first run and was not repeated.
        self.assertLess(len(fake.requests), 4)

    # -- model output problems ----------------------------------------------

    def test_malformed_json_is_a_model_error_not_a_stop(self):
        fake = FakeGemini(lambda label, n: "this is not json" if n == 1 else None)
        code, _, _ = self.run_eval("--interpreter", "gemini", "--cases",
                                   "informal-queens-weekend,fragment-brooklyn-instead", fake=fake)
        self.assertEqual(code, 0)
        summary = self.load()
        first = summary["cases"][0]["runs"][0]["turns"][0]
        self.assertEqual(first["status"], "FAIL")
        self.assertEqual(first["model_error"], "JSONDecodeError")
        self.assertIn("MODEL_ERROR", first["failure_classes"])
        self.assertTrue(summary["cases"][1]["passed"])   # run continued
        self.assertIsNone(summary["stopped"])

    def test_connection_error_reason_is_recorded_and_resume_retries_it(self):
        from urllib.error import URLError
        fake = FakeGemini(lambda label, n: URLError("CERTIFICATE_VERIFY_FAILED") if n == 1 else None)
        self.run_eval("--interpreter", "gemini", "--cases", "informal-queens-weekend", fake=fake)
        turn = self.load()["cases"][0]["runs"][0]["turns"][0]
        self.assertEqual(turn["model_error"], "URLError")
        self.assertIn("CERTIFICATE_VERIFY_FAILED", turn["failures"][-1])
        _, again, _ = self.run_eval("--interpreter", "gemini", "--cases",
                                    "informal-queens-weekend", "--resume")
        self.assertEqual(len(again.requests), 1)      # rerun, not skipped
        self.assertTrue(self.load()["cases"][0]["passed"])

    def test_invalid_instruction_gets_one_corrective_retry(self):
        bad = json.dumps({"action": "search", "query": "x", "filter_updates": {"cost": 0}})
        fake = FakeGemini(lambda label, n: bad if n == 1 else None)
        self.run_eval("--interpreter", "gemini", "--cases", "informal-queens-weekend", fake=fake)
        turn = self.load()["cases"][0]["runs"][0]["turns"][0]
        self.assertEqual(turn["model_calls"], 2)
        self.assertEqual(turn["status"], "PASS")

    # -- run controls --------------------------------------------------------

    def test_model_call_cap_stops_the_run(self):
        code, fake, _ = self.run_eval("--interpreter", "gemini", "--cases", CASES,
                                      "--max-model-calls", "1")
        self.assertEqual(code, 1)
        summary = self.load()
        self.assertEqual(summary["stopped"], "model-call cap reached")
        self.assertEqual(len(fake.requests), 1)

    def test_repeat_measures_consistency(self):
        self.run_eval("--interpreter", "gemini", "--cases", "informal-queens-weekend",
                      "--repeat", "3")
        summary = self.load()
        case = summary["cases"][0]
        self.assertEqual(case["runs_completed"], 3)
        self.assertTrue(case["consistent"])
        self.assertEqual(summary["consistency"], {"cases_repeated": 1, "consistent": 1,
                                                  "inconsistent_ids": []})

    def test_inconsistent_answers_are_flagged(self):
        clarify = json.dumps({"action": "clarify", "clarify": "Which borough?"})
        fake = FakeGemini(lambda label, n: clarify if n == 2 else None)
        self.run_eval("--interpreter", "gemini", "--cases", "informal-queens-weekend",
                      "--repeat", "3", fake=fake)
        case = self.load()["cases"][0]
        self.assertFalse(case["consistent"])
        self.assertEqual(case["pass_runs"], 2)

    def test_dry_run_makes_no_request(self):
        code, fake, out = self.run_eval("--interpreter", "gemini", "--from-offline-failures",
                                        "--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(fake.requests, [])
        self.assertIn("Gemini keys found: 3 (key #1, key #2, key #3)", out)
        self.assertNotIn(FAKE_KEYS["GEMINI_API_KEY_1"], out)
        self.assertEqual(list(self.results.iterdir()), [])

    def test_no_keys_refuses_to_run(self):
        with mock.patch.dict(os.environ, {k: "" for k in FAKE_KEYS}):
            gemini_keys._reset_default_pool_for_tests()
            code, fake, out = self.run_eval("--interpreter", "gemini", "--cases",
                                            "informal-queens-weekend")
        self.assertEqual(code, 2)
        self.assertIn("No Gemini key configured", out)

    def test_redteam_dataset_loads_and_runs_through_gemini_path(self):
        cases = run_eval.load_cases("redteam")
        self.assertGreaterEqual(len(cases), 15)
        self.assertTrue(all(case["id"].startswith("rt-") for case in cases))
        code, _, _ = self.run_eval("--interpreter", "gemini", "--dataset", "redteam")
        self.assertEqual(code, 0)
        summary = self.load("gemini_redteam")
        self.assertEqual(summary["cases_graded"], len(cases))
        self.assert_no_key_text_written()

    def test_records_which_reader_answered(self):
        self.run_eval("--interpreter", "gemini", "--cases", "informal-queens-weekend")
        summary = self.load()
        turn = summary["cases"][0]["runs"][0]["turns"][0]
        self.assertEqual(turn["readers"], [f"gemini:{run_eval_default_model()}"])
        self.assertFalse(turn["degraded"])
        self.assertEqual(summary["turns_degraded"], 0)

    def test_overloaded_model_stops_the_run_without_fallback(self):
        fake = FakeGemini(lambda label, n: http_error(503))
        code, fake, _ = self.run_eval("--interpreter", "gemini", "--cases", CASES, fake=fake)
        summary = self.load()
        self.assertEqual(code, 1)
        self.assertIn("Models:", summary["stopped"])
        self.assertIn("cooling", summary["stopped"])
        self.assertEqual(len(fake.requests), 2)   # one quick retry, then stop

    def test_with_fallback_the_rule_reader_answers_and_turns_are_marked(self):
        fake = FakeGemini(lambda label, n: http_error(503))
        code, _, _ = self.run_eval("--interpreter", "gemini", "--cases", "informal-queens-weekend",
                                   "--with-fallback", fake=fake)
        self.assertEqual(code, 0)
        summary = self.load()
        turn = summary["cases"][0]["runs"][0]["turns"][0]
        self.assertEqual(turn["readers"], ["rule_fallback"])
        self.assertTrue(turn["degraded"])
        self.assertTrue(summary["with_fallback"])
        self.assertEqual(summary["turns_degraded"], 1)

    def test_leak_guard_refuses_to_write_key_text(self):
        with self.assertRaises(SystemExit):
            run_eval.write_guarded(self.results / "x.md", "oops AIzaSECRET", ["AIzaSECRET"])
        self.assertFalse((self.results / "x.md").exists())


class CardsV7Checks(unittest.TestCase):
    def test_all_scripted_profile_buttons(self):
        for case in run_eval.load_cases("main"):
            turn = case["turns"][0]
            spec = turn["expect"].get("profile_decision")
            if not spec:
                continue
            with self.subTest(case=case["id"]):
                action = dict(action="preferences", preference_updates=spec["updates"],
                              preference_clears=spec["clears"])
                if "multi" in turn["expect"]["actions"]:
                    action = dict(action="multi", tasks=[action,dict(action="search",
                        query="community meetings", filter_updates={"weekdays":[6]})])
                harness = run_eval.Harness(case, lambda context: action)
                self.addCleanup(harness.close)
                result = run_eval.evaluate_turn(harness,turn["user"],turn["expect"])
                self.assertEqual(result["profile_decision"], "Save to profile")
                self.assertEqual(result["failures"], [])

    def test_wrong_profile_proposal_is_never_approved(self):
        case = next(c for c in run_eval.load_cases("main") if c["id"]=="mt-saved-transit-used-later")
        harness = run_eval.Harness(case,lambda context:dict(action="preferences",
                                  preference_updates={"max_travel_minutes":15}))
        self.addCleanup(harness.close)
        turn = case["turns"][0]
        result = run_eval.evaluate_turn(harness,turn["user"],turn["expect"])
        self.assertIsNone(result["profile_decision"])
        self.assertTrue(result["failures"])
        self.assertEqual(harness.store.get_preferences(),{})

    def test_new_regressions_separate_from_report_suites(self):
        for name, count, turns in [("main",67,87),("redteam",15,16),("followups",9,19)]:
            cases = run_eval.load_cases(name)
            self.assertEqual((len(cases),sum(len(c["turns"]) for c in cases)),(count,turns))

    def test_missing_window_is_a_failure(self):
        case = next(c for c in run_eval.load_cases("followups") if c["id"]=="same-day-windows")
        harness = run_eval.Harness(case,lambda context:dict(action="search",query="events"))
        self.addCleanup(harness.close)
        turn = case["turns"][0]
        result = run_eval.evaluate_turn(harness,"events Sunday before 1pm",turn["expect"])
        self.assertTrue(any("day-specific" in f for f in result["failures"]))


if __name__ == "__main__":
    unittest.main()
