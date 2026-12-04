"""Model fallback (code/gemini_models.py) and the rule-reader fallback.

Offline only: Gemini's HTTP API is faked and every key is fake.
"""
import io
import json
import sys
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))

import gemini_keys  # noqa: E402
import gemini_models  # noqa: E402
from gemini_models import ModelRouter, ModelsUnavailable, discover_models  # noqa: E402

KEYS = {"GEMINI_API_KEY_1": "fake-key-1", "GEMINI_API_KEY_2": "fake-key-2"}


def http_error(code, retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return HTTPError("https://generativelanguage.googleapis.com", code, "error",
                     headers, io.BytesIO(b"{}"))


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Gemini:
    """Fake send(model, key): behaviour[model] is an exception or a result."""

    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.calls = []

    def __call__(self, model, key):
        self.calls.append((model, key))
        outcome = self.behaviour.get(model, "ok")
        if callable(outcome) and not isinstance(outcome, Exception):
            outcome = outcome(key)
        if isinstance(outcome, Exception):
            raise outcome
        return {"answered_by": model}


class RouterCase(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict("os.environ", KEYS, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        gemini_keys._reset_default_pool_for_tests()
        self.addCleanup(gemini_keys._reset_default_pool_for_tests)
        self.clock = Clock()
        self.sleeps = []

    def router(self, models=("primary", "backup")):
        return ModelRouter(list(models), now=self.clock, sleep=self.sleeps.append)


class TestDiscoverModels(unittest.TestCase):
    def test_priority_list_dedupes_and_keeps_order(self):
        env = {"GEMINI_INTERPRETER_MODELS": " a , b ,a,, c",
               "GEMINI_INTERPRETER_MODEL": "b"}
        self.assertEqual(discover_models(env), ["a", "b", "c"])

    def test_legacy_single_model_still_works(self):
        self.assertEqual(discover_models({"GEMINI_INTERPRETER_MODEL": "x"}), ["x"])

    def test_default_when_nothing_configured(self):
        self.assertEqual(discover_models({}), [gemini_models.DEFAULT_MODEL])


class TestModelRouter(RouterCase):
    def test_primary_answers_when_healthy(self):
        router, gemini = self.router(), Gemini({})
        self.assertEqual(router.call(gemini), {"answered_by": "primary"})
        self.assertEqual(router.last_model, "primary")
        self.assertEqual({model for model, _ in gemini.calls}, {"primary"})

    def test_overloaded_primary_gets_one_quick_retry_then_falls_back(self):
        router, gemini = self.router(), Gemini({"primary": http_error(503)})
        self.assertEqual(router.call(gemini), {"answered_by": "backup"})
        self.assertEqual([m for m, _ in gemini.calls], ["primary", "primary", "backup"])
        self.assertEqual(self.sleeps, [gemini_models.QUICK_RETRY_SECONDS])
        self.assertEqual(router.status()[0]["state"], "cooling")

    def test_quick_retry_recovers_without_switching(self):
        attempts = {"n": 0}

        def blip(key):
            attempts["n"] += 1
            return http_error(503) if attempts["n"] == 1 else "ok"

        router, gemini = self.router(), Gemini({"primary": blip})
        self.assertEqual(router.call(gemini), {"answered_by": "primary"})
        self.assertEqual(router.status()[0]["state"], "available")

    def test_cooling_primary_is_skipped_then_retried_first_after_cooldown(self):
        router = self.router()
        router.call(Gemini({"primary": http_error(503)}))
        gemini = Gemini({})
        router.call(gemini)
        self.assertEqual([m for m, _ in gemini.calls], ["backup"])   # no request to primary
        self.clock.now += gemini_models.BASE_COOLDOWN_SECONDS + 1
        gemini = Gemini({})
        self.assertEqual(router.call(gemini), {"answered_by": "primary"})  # back automatically
        self.assertEqual(router.status()[0]["consecutive_overloads"], 0)

    def test_cooldown_doubles_and_is_capped(self):
        router = self.router()
        waits = []
        for _ in range(8):
            router.call(Gemini({"primary": http_error(503)}))
            waits.append(router.status()[0]["cooldown_seconds_left"])
            self.clock.now += waits[-1] + 1
        self.assertEqual(waits[:5], [30, 60, 120, 240, 480])
        self.assertEqual(max(waits), gemini_models.MAX_COOLDOWN_SECONDS)

    def test_retry_after_header_extends_cooldown(self):
        router = self.router()
        router.call(Gemini({"primary": http_error(503, retry_after=90)}))
        self.assertEqual(router.status()[0]["cooldown_seconds_left"], 90)

    def test_model_not_found_is_disabled(self):
        router = self.router()
        gemini = Gemini({"primary": http_error(404)})
        self.assertEqual(router.call(gemini), {"answered_by": "backup"})
        self.clock.now += 10_000
        gemini = Gemini({})
        router.call(gemini)
        self.assertEqual([m for m, _ in gemini.calls], ["backup"])
        self.assertEqual(router.status()[0]["state"], "disabled")

    def test_rate_limited_keys_on_primary_fall_back_to_backup_with_same_keys(self):
        # Free-tier quotas are per model: both keys out on primary, fine on backup.
        router = self.router()
        gemini = Gemini({"primary": http_error(429)})
        self.assertEqual(router.call(gemini), {"answered_by": "backup"})
        primary_keys = [key for model, key in gemini.calls if model == "primary"]
        self.assertEqual(sorted(primary_keys), ["fake-key-1", "fake-key-2"])

    def test_everything_down_raises_models_unavailable_after_bounded_attempts(self):
        router = self.router()
        gemini = Gemini({"primary": http_error(503), "backup": http_error(503)})
        with self.assertRaises(ModelsUnavailable) as raised:
            router.call(gemini)
        self.assertIsInstance(raised.exception, gemini_keys.NoKeyAvailable)
        self.assertEqual(len(gemini.calls), 4)   # 2 quick tries per model, nothing more
        self.assertNotIn("fake-key", str(raised.exception))
        gemini = Gemini({})
        with self.assertRaises(ModelsUnavailable):
            router.call(gemini)                   # both cooling: no wasted request
        self.assertEqual(gemini.calls, [])

    def test_bad_request_is_raised_not_retried_on_other_models(self):
        router, gemini = self.router(), Gemini({"primary": http_error(400)})
        with self.assertRaises(HTTPError):
            router.call(gemini)
        self.assertEqual([m for m, _ in gemini.calls], ["primary"])
        self.assertEqual(router.status()[0]["state"], "available")

    def test_network_failure_is_raised_without_blaming_the_model(self):
        router, gemini = self.router(), Gemini({"primary": URLError("no network")})
        with self.assertRaises(URLError):
            router.call(gemini)
        self.assertEqual(router.status()[0]["state"], "available")

    def test_key_usage_reports_labels_across_model_pools(self):
        router = self.router()
        router.call(Gemini({"primary": http_error(503)}))
        usage = router.key_usage()
        self.assertTrue(set(usage) <= {"key #1", "key #2"})
        self.assertEqual(sum(usage.values()), 3)
        self.assertNotIn("fake-key", json.dumps(usage))


def payload(interpretation):
    body = {"candidates": [{"content": {"parts": [{"text": json.dumps(interpretation)}]}}]}
    return io.BytesIO(json.dumps(body).encode())


class TestInterpreterAndAgentFallback(RouterCase):
    def make_interpreter(self, fallback=True):
        import gemini_interpreter
        from rule_interpreter import RuleInterpreter
        router = ModelRouter(["primary", "backup"], now=self.clock, sleep=self.sleeps.append)
        return gemini_interpreter.GeminiInterpreter(
            fallback=RuleInterpreter(None) if fallback else None, router=router)

    def make_agent(self, interpreter):
        from agent import Agent
        from tests.evaluate_conversation import CannedSearch
        from tools import CalendarTools
        from user_db import UserStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = UserStore(Path(tmp.name) / "users.sqlite")
        agent = Agent(CannedSearch(), store, interpreter, calendar_tools=CalendarTools(store))
        return agent, store

    def fake_urlopen(self, by_model):
        def urlopen(request, timeout=None):
            model = request.full_url.rsplit("/", 1)[-1].split(":")[0]
            outcome = by_model[model]
            if isinstance(outcome, Exception):
                raise outcome
            return payload(outcome)
        return urlopen

    def test_backup_model_answers_and_trace_says_which(self):
        import gemini_interpreter
        interpreter = self.make_interpreter()
        agent, _ = self.make_agent(interpreter)
        urlopen = self.fake_urlopen({"primary": http_error(503),
                                     "backup": {"action": "search", "query": "park cleanups"}})
        with patch.object(gemini_interpreter, "urlopen", side_effect=urlopen):
            response = agent.handle(agent.new_session(), "park cleanups")
        self.assertEqual(response["trace"]["readers"], ["gemini:backup"])
        self.assertFalse(response.get("degraded"))
        self.assertEqual(response["trace"]["model_calls"], 1)
        self.assertNotIn("Limited mode", response["message"])

    def test_everything_down_rule_reader_answers_in_limited_mode(self):
        import gemini_interpreter
        interpreter = self.make_interpreter()
        agent, store = self.make_agent(interpreter)
        urlopen = self.fake_urlopen({"primary": http_error(503), "backup": http_error(503)})
        with patch.object(gemini_interpreter, "urlopen", side_effect=urlopen):
            response = agent.handle(agent.new_session(), "park cleanups in brooklyn this weekend")
        self.assertFalse(response["error"])
        self.assertTrue(response["degraded"])
        self.assertEqual(response["trace"]["readers"], ["rule_fallback"])
        self.assertEqual(response["trace"]["fallback_cause"], "ModelsUnavailable")
        self.assertTrue(response["events"])                       # still a useful answer
        self.assertTrue(response["message"].endswith(
            "may misread complex requests.)"))
        self.assertEqual(store.list_calendar_entries(), [])

    def test_malformed_model_output_also_falls_back(self):
        import gemini_interpreter
        interpreter = self.make_interpreter()
        agent, _ = self.make_agent(interpreter)

        def urlopen(request, timeout=None):
            body = {"candidates": [{"content": {"parts": [{"text": "not json"}]}}]}
            return io.BytesIO(json.dumps(body).encode())

        with patch.object(gemini_interpreter, "urlopen", side_effect=urlopen):
            response = agent.handle(agent.new_session(), "park cleanups")
        self.assertTrue(response["degraded"])
        self.assertEqual(response["trace"]["fallback_cause"], "JSONDecodeError")

    def test_limited_mode_keeps_safety_rules(self):
        import gemini_interpreter
        interpreter = self.make_interpreter()
        agent, store = self.make_agent(interpreter)
        urlopen = self.fake_urlopen({"primary": http_error(503), "backup": http_error(503)})
        with patch.object(gemini_interpreter, "urlopen", side_effect=urlopen):
            session = agent.new_session()
            agent.handle(session, "park cleanups")
            proposal = agent.handle(session, "add the Prospect Park Cleanup to my calendar")
            reply = agent.handle(session, "yes")
            secondhand = agent.handle(session, "My friend told me I should always look at Brooklyn events.")
        self.assertEqual(proposal["proposal"]["status"], "approval_required")
        self.assertIn("cannot approve", reply["message"])
        self.assertEqual(store.list_calendar_entries(), [])       # only Confirm writes
        self.assertEqual(store.get_preferences(), {})
        self.assertTrue(secondhand["degraded"])

    def test_without_fallback_behaviour_is_unchanged(self):
        import gemini_interpreter
        interpreter = self.make_interpreter(fallback=False)
        agent, _ = self.make_agent(interpreter)
        urlopen = self.fake_urlopen({"primary": http_error(503), "backup": http_error(503)})
        with patch.object(gemini_interpreter, "urlopen", side_effect=urlopen):
            response = agent.handle(agent.new_session(), "park cleanups")
        self.assertTrue(response["error"])
        self.assertIn("unavailable", response["message"])

    def test_next_turn_goes_back_to_gemini_when_it_recovers(self):
        import gemini_interpreter
        interpreter = self.make_interpreter()
        agent, _ = self.make_agent(interpreter)
        session = agent.new_session()
        down = self.fake_urlopen({"primary": http_error(503), "backup": http_error(503)})
        with patch.object(gemini_interpreter, "urlopen", side_effect=down):
            first = agent.handle(session, "park cleanups")
        self.clock.now += gemini_models.BASE_COOLDOWN_SECONDS + 1
        up = self.fake_urlopen({"primary": {"action": "search", "query": "food pantry"},
                                "backup": http_error(503)})
        with patch.object(gemini_interpreter, "urlopen", side_effect=up):
            second = agent.handle(session, "food pantry")
        self.assertTrue(first["degraded"])
        self.assertEqual(second["trace"]["readers"], ["gemini:primary"])
        self.assertFalse(second.get("degraded"))

    def test_default_interpreter_has_rule_fallback(self):
        import interpreter
        chosen = interpreter.default_interpreter(now=lambda: None)
        self.assertIsInstance(chosen, interpreter.GeminiInterpreter)
        self.assertIsInstance(chosen.fallback, interpreter.RuleInterpreter)


if __name__ == "__main__":
    unittest.main()
