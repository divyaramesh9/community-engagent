"""Gemini key discovery, .env loading, and rotation. Fully offline: every
urlopen is mocked; only fake, obviously-synthetic key strings are used.
Run: python -m unittest discover -s tests from the repo root.
"""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))

import io
import json
import tempfile
import threading
import traceback
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import gemini_keys
from gemini_keys import (KeyPool, NoKeyAvailable, call_with_rotation,
                         default_pool, discover_keys, load_env_file,
                         parse_env_text)


def http_error(code, body=b"", url="https://example.invalid/", headers=None):
    return HTTPError(url, code, "status", headers or {}, io.BytesIO(body))


class DiscoverKeysTests(unittest.TestCase):
    def env(self, **kwargs):
        return patch.dict("os.environ", kwargs, clear=True)

    def test_numbered_keys_sorted_numerically_not_lexicographically(self):
        with self.env(GEMINI_API_KEY_2="fake-two", GEMINI_API_KEY_10="fake-ten",
                      GEMINI_API_KEY_1="fake-one"):
            self.assertEqual(discover_keys(), ["fake-one", "fake-two", "fake-ten"])

    def test_lookalike_names_ignored(self):
        with self.env(GEMINI_API_KEY_1="fake-one", GEMINI_API_KEY_X="fake-x",
                      GEMINI_API_KEY_1_OLD="fake-old"):
            self.assertEqual(discover_keys(), ["fake-one"])

    def test_comma_separated_list_merged_after_numbered(self):
        with self.env(GEMINI_API_KEY_1="fake-one",
                      GEMINI_API_KEYS="fake-two,fake-three"):
            self.assertEqual(discover_keys(), ["fake-one", "fake-two", "fake-three"])

    def test_legacy_key_merged_last(self):
        with self.env(GEMINI_API_KEY_1="fake-one", GEMINI_API_KEY="fake-legacy"):
            self.assertEqual(discover_keys(), ["fake-one", "fake-legacy"])

    def test_duplicates_collapsed_keeping_first_position(self):
        with self.env(GEMINI_API_KEY_1="fake-dup", GEMINI_API_KEYS="fake-dup,fake-new",
                      GEMINI_API_KEY="fake-dup"):
            self.assertEqual(discover_keys(), ["fake-dup", "fake-new"])

    def test_blank_and_whitespace_entries_skipped(self):
        with self.env(GEMINI_API_KEY_1="  ", GEMINI_API_KEYS=" , ,fake-real, ",
                      GEMINI_API_KEY=""):
            self.assertEqual(discover_keys(), ["fake-real"])

    def test_no_keys_configured_returns_empty(self):
        with self.env():
            self.assertEqual(discover_keys(), [])


class EnvFileParsingTests(unittest.TestCase):
    def test_parse_env_text_handles_comments_export_and_quotes(self):
        text = (
            "# a comment\n"
            "\n"
            "export GEMINI_API_KEY_1=fake-one\n"
            'GEMINI_API_KEY_2="fake-two # not a comment inside quotes"\n'
            "GEMINI_API_KEY_3=fake-three # trailing comment\n"
            "not_a_valid_line_no_equals\n"
            "GEMINI_API_KEY_4='fake-four'\n"
        )
        values = parse_env_text(text)
        self.assertEqual(values, {
            "GEMINI_API_KEY_1": "fake-one",
            "GEMINI_API_KEY_2": "fake-two # not a comment inside quotes",
            "GEMINI_API_KEY_3": "fake-three",
            "GEMINI_API_KEY_4": "fake-four",
        })

    def test_load_env_file_never_overrides_already_set_vars(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("GEMINI_API_KEY_1=fake-from-file\nGEMINI_API_KEY_2=fake-two\n")
            with patch.dict("os.environ", {"GEMINI_API_KEY_1": "fake-already-set"}, clear=True):
                import os
                loaded = load_env_file(path)
                self.assertEqual(os.environ["GEMINI_API_KEY_1"], "fake-already-set")
                self.assertEqual(os.environ["GEMINI_API_KEY_2"], "fake-two")
                self.assertEqual(sorted(loaded), ["GEMINI_API_KEY_2"])

    def test_load_env_file_returns_only_names_never_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            secret = "fake-super-secret-value-12345"
            path.write_text(f"GEMINI_API_KEY_1={secret}\n")
            with patch.dict("os.environ", {}, clear=True):
                loaded = load_env_file(path)
                self.assertEqual(loaded, ["GEMINI_API_KEY_1"])
                for name in loaded:
                    self.assertNotIn(secret, name)
                self.assertNotIn(secret, repr(loaded))

    def test_load_env_file_missing_file_returns_empty_list(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(load_env_file(Path("/nonexistent/path/.env")), [])


class KeyPoolRoundRobinTests(unittest.TestCase):
    def test_twelve_calls_over_four_keys_three_each_in_order(self):
        pool = KeyPool(["fake-1", "fake-2", "fake-3", "fake-4"])
        labels = [pool.acquire()[1] for _ in range(12)]
        self.assertEqual(labels, ["key #1", "key #2", "key #3", "key #4"] * 3)
        for entry in pool.status():
            self.assertEqual(entry["uses"], 3)

    def test_status_never_contains_key_text(self):
        pool = KeyPool(["fake-super-secret-abcdef"])
        pool.acquire()
        status_text = repr(pool.status())
        self.assertNotIn("fake-super-secret-abcdef", status_text)

    def test_thread_safety_eight_threads_ten_acquires_each(self):
        pool = KeyPool(["fake-1", "fake-2", "fake-3", "fake-4"])
        errors = []

        def worker():
            try:
                for _ in range(10):
                    key, label = pool.acquire()
                    assert key is not None
            except Exception as exc:  # pragma: no cover - surfaced via errors list
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        total = sum(entry["uses"] for entry in pool.status())
        self.assertEqual(total, 80)
        for entry in pool.status():
            self.assertEqual(entry["uses"], 20)


class FakeClock:
    def __init__(self, start=0.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class CallWithRotationTests(unittest.TestCase):
    def test_429_cools_key_and_rotates_to_next(self):
        clock = FakeClock()
        pool = KeyPool(["fake-1", "fake-2"], now=clock)
        calls = []

        def send(key):
            calls.append(key)
            if key == "fake-1":
                raise http_error(429)
            return "ok"

        result = call_with_rotation(pool, send)
        self.assertEqual(result, "ok")
        self.assertEqual(calls, ["fake-1", "fake-2"])
        states = {e["label"]: e["state"] for e in pool.status()}
        self.assertEqual(states["key #1"], "cooling")
        self.assertEqual(states["key #2"], "available")

    def test_429_uses_retry_after_header_for_cooldown_duration(self):
        clock = FakeClock()
        pool = KeyPool(["fake-1", "fake-2"], now=clock)

        def send(key):
            if key == "fake-1":
                raise http_error(429, headers={"Retry-After": "5"})
            return "ok"

        call_with_rotation(pool, send)
        clock.advance(4.9)
        self.assertEqual([e["state"] for e in pool.status() if e["label"] == "key #1"], ["cooling"])
        clock.advance(0.2)
        self.assertEqual([e["state"] for e in pool.status() if e["label"] == "key #1"], ["available"])

    def test_429_without_retry_after_cools_about_sixty_seconds(self):
        clock = FakeClock()
        pool = KeyPool(["fake-1", "fake-2"], now=clock)

        def send(key):
            if key == "fake-1":
                raise http_error(429)
            return "ok"

        call_with_rotation(pool, send)
        clock.advance(59)
        self.assertEqual([e["state"] for e in pool.status() if e["label"] == "key #1"], ["cooling"])
        clock.advance(2)
        self.assertEqual([e["state"] for e in pool.status() if e["label"] == "key #1"], ["available"])

    def test_401_disables_key_permanently(self):
        pool = KeyPool(["fake-1", "fake-2"])

        def send(key):
            if key == "fake-1":
                raise http_error(401)
            return "ok"

        self.assertEqual(call_with_rotation(pool, send), "ok")
        self.assertEqual([e["state"] for e in pool.status() if e["label"] == "key #1"], ["disabled"])

    def test_403_disables_key_permanently(self):
        pool = KeyPool(["fake-1", "fake-2"])

        def send(key):
            if key == "fake-1":
                raise http_error(403)
            return "ok"

        self.assertEqual(call_with_rotation(pool, send), "ok")
        self.assertEqual([e["state"] for e in pool.status() if e["label"] == "key #1"], ["disabled"])

    def test_400_with_invalid_key_body_disables_key(self):
        pool = KeyPool(["fake-1", "fake-2"])

        def send(key):
            if key == "fake-1":
                raise http_error(400, body=b'{"error": {"message": "API_KEY_INVALID"}}')
            return "ok"

        self.assertEqual(call_with_rotation(pool, send), "ok")
        self.assertEqual([e["state"] for e in pool.status() if e["label"] == "key #1"], ["disabled"])

    def test_400_with_api_key_not_valid_text_disables_key(self):
        pool = KeyPool(["fake-1", "fake-2"])

        def send(key):
            if key == "fake-1":
                raise http_error(400, body=b'{"error": {"message": "API key not valid"}}')
            return "ok"

        self.assertEqual(call_with_rotation(pool, send), "ok")
        self.assertEqual([e["state"] for e in pool.status() if e["label"] == "key #1"], ["disabled"])

    def test_plain_400_is_not_the_keys_fault_and_is_reraised_unchanged(self):
        pool = KeyPool(["fake-1", "fake-2"])
        calls = []

        def send(key):
            calls.append(key)
            raise http_error(400, body=b'{"error": {"message": "bad filter value"}}')

        with self.assertRaises(HTTPError) as ctx:
            call_with_rotation(pool, send)
        self.assertEqual(ctx.exception.code, 400)
        self.assertEqual(calls, ["fake-1"])  # exactly one attempt, no rotation
        self.assertEqual([e["state"] for e in pool.status() if e["label"] == "key #1"], ["available"])

    def test_503_is_reraised_unchanged_with_exactly_one_attempt(self):
        pool = KeyPool(["fake-1", "fake-2"])
        calls = []

        def send(key):
            calls.append(key)
            raise http_error(503)

        with self.assertRaises(HTTPError) as ctx:
            call_with_rotation(pool, send)
        self.assertEqual(ctx.exception.code, 503)
        self.assertEqual(calls, ["fake-1"])
        self.assertEqual([e["state"] for e in pool.status() if e["label"] == "key #1"], ["available"])

    def test_timeout_is_reraised_unchanged(self):
        pool = KeyPool(["fake-1"])

        def send(key):
            raise TimeoutError("slow")

        with self.assertRaises(TimeoutError):
            call_with_rotation(pool, send)

    def test_full_exhaustion_raises_no_key_available_with_no_extra_attempts(self):
        pool = KeyPool(["fake-1", "fake-2", "fake-3"])
        calls = []

        def send(key):
            calls.append(key)
            raise http_error(429)

        with self.assertRaises(NoKeyAvailable):
            call_with_rotation(pool, send)
        self.assertEqual(len(calls), 3)  # exactly one attempt per key, no more
        self.assertEqual(len(set(calls)), 3)

    def test_already_exhausted_pool_raises_immediately_with_zero_sends(self):
        pool = KeyPool(["fake-1"])
        pool.disable("fake-1")
        calls = []

        def send(key):
            calls.append(key)
            return "unreachable"

        with self.assertRaises(NoKeyAvailable):
            call_with_rotation(pool, send)
        self.assertEqual(calls, [])

    def test_no_key_available_message_never_contains_key_text_even_with_key_in_url(self):
        secret = "fake-AIzaSuperSecretLeakCheck123"
        pool = KeyPool([secret])

        def send(key):
            # Simulate a hypothetical transport that leaked the key into a
            # URL; the exception/traceback must still never surface it.
            raise http_error(429, url=f"https://example.invalid/generate?key={key}")

        try:
            call_with_rotation(pool, send)
            self.fail("expected NoKeyAvailable")
        except NoKeyAvailable as error:
            self.assertNotIn(secret, str(error))
            self.assertNotIn(secret, repr(error))
            self.assertNotIn(secret, traceback.format_exc())


class DefaultPoolTests(unittest.TestCase):
    def setUp(self):
        gemini_keys._reset_default_pool_for_tests()
        self.addCleanup(gemini_keys._reset_default_pool_for_tests)

    def test_none_when_no_keys_configured(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(default_pool())

    def test_returns_singleton_while_key_set_unchanged(self):
        with patch.dict("os.environ", {"GEMINI_API_KEY_1": "fake-1",
                                       "GEMINI_API_KEY_2": "fake-2"}, clear=True):
            first = default_pool()
            first.disable("fake-1")
            second = default_pool()
            self.assertIs(first, second)
            self.assertEqual([e["state"] for e in second.status() if e["label"] == "key #1"],
                             ["disabled"])

    def test_rebuilds_when_key_set_changes(self):
        with patch.dict("os.environ", {"GEMINI_API_KEY_1": "fake-1"}, clear=True):
            first = default_pool()
            first.disable("fake-1")
        with patch.dict("os.environ", {"GEMINI_API_KEY_1": "fake-1",
                                       "GEMINI_API_KEY_2": "fake-2"}, clear=True):
            second = default_pool()
            self.assertIsNot(first, second)
            # Fresh pool: previously-disabled key is usable again.
            self.assertEqual([e["state"] for e in second.status() if e["label"] == "key #1"],
                             ["available"])


class ClassifyRotationTests(unittest.TestCase):
    """gemini_client.classify() routed through rotation."""

    def setUp(self):
        gemini_keys._reset_default_pool_for_tests()
        self.addCleanup(gemini_keys._reset_default_pool_for_tests)

    def test_classify_rotates_across_keys_on_429_via_shared_pool(self):
        import gemini_client
        events = [{"event_id": 1, "title": "x", "description": None, "venue_name": None,
                  "location_text": None, "street_address": None, "start_date": None,
                  "start_time": None, "end_time": None, "organizer": None, "borough": None,
                  "event_type": None, "attendance_mode": None, "setting": None, "detail_text": None}]
        labels = [{"id": 1, **{f: "" for f in gemini_client.EXTRACTION_FIELDS},
                  "attendance_mode": "unknown", "setting": "unknown", "event_type": "other"}]
        payload = {"candidates": [{"content": {"parts": [{"text": json.dumps(labels)}]}}]}
        responses = [http_error(429), io.BytesIO(json.dumps(payload).encode())]

        def fake_urlopen(request, timeout=None):
            result = responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        with patch.dict("os.environ", {"GEMINI_API_KEY_1": "fake-1",
                                       "GEMINI_API_KEY_2": "fake-2"}, clear=True), \
             patch.object(gemini_client, "urlopen", side_effect=fake_urlopen):
            result = gemini_client.classify(events, "test-model", None, retry=False)
        self.assertEqual(result[1]["event_type"], "other")

    def test_classify_explicit_key_unaffected_single_key_pool(self):
        import gemini_client
        events = [{"event_id": 1, "title": "x", "description": None, "venue_name": None,
                  "location_text": None, "street_address": None, "start_date": None,
                  "start_time": None, "end_time": None, "organizer": None, "borough": None,
                  "event_type": None, "attendance_mode": None, "setting": None, "detail_text": None}]
        with patch.object(gemini_client, "urlopen", side_effect=http_error(429)):
            with self.assertRaises(NoKeyAvailable):
                gemini_client.classify(events, "test-model", "fake-explicit", retry=False)


class EnrichCatalogCrossKeyBudgetTests(unittest.TestCase):
    """--gemini-max-requests stays a TOTAL budget across all configured keys."""

    def setUp(self):
        gemini_keys._reset_default_pool_for_tests()
        self.addCleanup(gemini_keys._reset_default_pool_for_tests)

    def test_total_request_budget_counts_attempts_across_keys_not_per_key(self):
        import sqlite3
        import tempfile as _tempfile
        import event_metadata
        import scrape_events as scrape

        tmp = _tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "events.sqlite"
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        scrape.prepare_database(db)
        scrape.save(db, "NYC Council", [dict(
            title="Budget brief", start_date="2026-01-05", start_time="10:00",
            source_url="https://legistar.council.nyc.gov/event/cross-key",
        )])

        call_count = {"n": 0}

        def fake_classify(events, model, key, *, retry):
            # Each attempt costs one call; simulate the FIRST configured
            # key being rate-limited and the second succeeding, entirely
            # inside classify() via the shared pool (we bypass the real
            # HTTP layer here and just drive the pool directly to prove
            # the budget accounting in enrich_catalog, independent of
            # gemini_client internals already covered elsewhere).
            pool = gemini_keys.default_pool()
            resolved_key, _label = pool.acquire()
            call_count["n"] += 1
            if resolved_key == "fake-1":
                pool.cool(resolved_key)
                resolved_key, _label = pool.acquire()
            return {1: dict.fromkeys(("venue_evidence", "address_evidence", "venue_name",
                                      "street_address", "inferred_venue_name",
                                      "inferred_partner_evidence", "inferred_onsite_evidence"), "")
                    | {"attendance_mode": "unknown", "setting": "unknown", "event_type": "other"}}

        with patch.dict("os.environ", {"GEMINI_API_KEY_1": "fake-1",
                                       "GEMINI_API_KEY_2": "fake-2"}, clear=True), \
             patch.object(event_metadata, "fetch_publisher_detail", return_value=("", "fetched")), \
             patch.object(event_metadata, "classify", side_effect=fake_classify):
            requests, saved = event_metadata.enrich_catalog(
                db, None, "test-model", 5, {"NYC Council"})

        self.assertEqual(saved, 1)
        # One classify() call internally consumed 2 pool acquisitions
        # (fake-1 cooled, then fake-2 succeeded) — the total budget must
        # reflect 2 attempts, not 1.
        self.assertEqual(requests, 2)
        self.assertEqual(call_count["n"], 1)


class InterpreterIntegrationTests(unittest.TestCase):
    """Real agent turn: a 429 on one key switches to another key inside a
    single interpretation attempt, with zero effect on model_calls."""

    def setUp(self):
        gemini_keys._reset_default_pool_for_tests()
        self.addCleanup(gemini_keys._reset_default_pool_for_tests)

    def test_429_then_success_key_switch_does_not_affect_model_calls(self):
        import sqlite3
        import tempfile as _tempfile
        import gemini_interpreter
        import scrape_events as scrape
        from agent import Agent
        from user_db import UserStore
        from tools import EventSearchTools

        tmp = _tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "events.sqlite"
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        scrape.prepare_database(db)
        store = UserStore(path.with_name("users.sqlite"))
        search_tools = EventSearchTools(
            store, db_path=path, ranker=lambda query, rows, limit: rows[:limit],
            source_verifier_factory=lambda: None)

        good_output = {"action": "message", "message": "ok, got it"}
        good_payload = {"candidates": [{"content": {"parts": [
            {"text": json.dumps(good_output)}]}}]}
        responses = [http_error(429), io.BytesIO(json.dumps(good_payload).encode())]

        def fake_urlopen(request, timeout=None):
            result = responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        with patch.dict("os.environ", {"GEMINI_API_KEY_1": "fake-1",
                                       "GEMINI_API_KEY_2": "fake-2"}, clear=True), \
             patch.object(gemini_interpreter, "urlopen", side_effect=fake_urlopen):
            interpreter = gemini_interpreter.GeminiInterpreter()
            agent = Agent(search_tools, store, interpreter)
            response = agent.handle(agent.new_session(), "hello there")

        self.assertFalse(response["error"])
        self.assertEqual(response["trace"]["model_calls"], 1)

    def test_all_keys_exhausted_surfaces_as_interpreter_unavailable(self):
        import gemini_interpreter
        from agent import Agent
        from unittest.mock import MagicMock

        with patch.dict("os.environ", {"GEMINI_API_KEY_1": "fake-1"}, clear=True), \
             patch.object(gemini_interpreter, "urlopen", side_effect=http_error(429)):
            interpreter = gemini_interpreter.GeminiInterpreter()
            tools = MagicMock()
            store = MagicMock()
            store.list_preferences.return_value = {}
            store.record_message = MagicMock()
            agent = Agent(tools, store, interpreter)
            response = agent.handle(agent.new_session(), "hello there")

        self.assertTrue(response["error"])
        self.assertIn("unavailable", response["message"])
        self.assertEqual(response["trace"]["model_calls"], 1)
        # No key text anywhere in the user-visible response.
        self.assertNotIn("fake-1", json.dumps(response))


class DefaultInterpreterSelectionTests(unittest.TestCase):
    def test_numbered_key_only_selects_gemini_interpreter(self):
        import interpreter
        with patch.dict("os.environ", {"GEMINI_API_KEY_1": "fake-1"}, clear=True):
            chosen = interpreter.default_interpreter(now=lambda: None)
        self.assertIsInstance(chosen, interpreter.GeminiInterpreter)

    def test_no_keys_selects_rule_interpreter(self):
        import interpreter
        with patch.dict("os.environ", {}, clear=True):
            chosen = interpreter.default_interpreter(now=lambda: None)
        self.assertIsInstance(chosen, interpreter.RuleInterpreter)


if __name__ == "__main__":
    unittest.main()
