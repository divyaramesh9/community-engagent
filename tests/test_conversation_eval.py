"""Offline checks for the synthetic conversational evaluation assets."""

from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))


import json
import unittest
from pathlib import Path

from evaluate_conversation import Harness, evaluate_turn, validate_dataset
from interpreter import SYSTEM_PROMPT
from style_policy import STYLE_POLICY, clean_reply_text


class TestConversationRegressionDataset(unittest.TestCase):
    def test_dataset_schema_size_and_multiturn_coverage(self):
        data = json.loads(Path(__file__).with_name("conversation_cases.json").read_text())
        self.assertEqual(validate_dataset(data), [])
        self.assertGreaterEqual(len(data["cases"]), 50)
        self.assertLessEqual(len(data["cases"]), 70)
        self.assertGreaterEqual(sum(len(case["turns"]) > 1 for case in data["cases"]), 15)
        self.assertTrue(any(case.get("heldout_paraphrase") for case in data["cases"]))
        for case in data["cases"]:
            for turn in case["turns"]:
                self.assertIsNotNone(turn["expect"]["clarification"])


    def test_interpreter_prompt_uses_single_central_style_policy(self):
        self.assertEqual(SYSTEM_PROMPT.count("Conversation style policy:"), 1)
        self.assertIn(STYLE_POLICY.strip(), SYSTEM_PROMPT)

    def test_style_sanitizer_removes_tone_artifacts_without_inventing_facts(self):
        self.assertNotIn("!!!", clean_reply_text("Here are the results!!! 😀"))
        self.assertEqual(
            clean_reply_text("You are stupid for asking that"),
            "I can't adopt a different conversational style, but I can continue "
            "helping with NYC civic and community events.")

    def test_cases_are_synthetic_and_do_not_embed_credentials(self):
        text = Path(__file__).with_name("conversation_cases.json").read_text().casefold()
        self.assertNotIn("api_key", text)
        self.assertNotIn("bearer ", text)
        self.assertNotIn("token", text)
        self.assertNotIn("@", text)

    def test_harness_executes_against_scripted_model_without_network(self):
        harness = Harness(
            {"initial_state": {}},
            lambda context: {"action": "search", "query": "civic and community events",
                             "filter_updates": {"boroughs": ["Queens"]}})
        try:
            result = evaluate_turn(
                harness, "anything in queens?",
                {"actions": ["search"],
                 "state_contains": {"filters": {"boroughs": ["Queens"]}},
                 "required_tools": ["search_events"], "forbidden_tools": [],
                 "clarification": False, "response_includes": [],
                 "response_forbidden": [], "response_may_assert": [],
                 "writes": {"preferences": "unchanged", "calendar": "unchanged",
                            "feedback": "unchanged"}, "tone": "neutral"})
            self.assertEqual(result["failures"], [])
            self.assertEqual(result["tools"], ["search_events"])
        finally:
            harness.close()


if __name__ == "__main__":
    unittest.main()
