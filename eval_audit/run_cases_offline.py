"""Offline replay of all conversation_cases.json cases through RuleInterpreter.

Part 3 of the eval_audit pass. This script does NOT modify
`tests/evaluate_conversation.py` (ground rule) — it imports `Harness`,
`evaluate_turn`, and `validate_dataset` from that module unchanged and swaps in
`RuleInterpreter` where the live runner would use `GeminiInterpreter`. This
converts the team's 64-case "documented but never offline-executed" dataset
(see AUDIT_REPORT.md Gap D-2) into a deterministic, CI-runnable regression
suite that costs nothing and never touches the network.

Ground rules enforced here (see AUDIT_REPORT.md header):
  - Never calls Gemini or any Google API. RuleInterpreter is pure Python.
  - Never reads a real API key. The leakage self-check below (`_leak_guard`)
    deliberately injects FAKE `AIza...`-shaped marker strings into the same
    env vars real keys would occupy, then asserts those markers never reach
    stdout/stderr or any written artifact, as a standing regression guard —
    not because RuleInterpreter is expected to read them (it never does).
  - Never prints/logs/writes real secrets. There are none in this process.

Usage:
    eval_audit/.venv/bin/python3 eval_audit/run_cases_offline.py
"""
from __future__ import annotations

import contextlib
import io
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
RESULTS_DIR = Path(__file__).resolve().parent / "results"

# `tests/` is a real package (has __init__.py); `code/` is added to sys.path by
# evaluate_conversation.py itself on import, so we only need the repo root here.
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "code"))

from tests.evaluate_conversation import (  # noqa: E402
    DATASET,
    FIXED_NOW,
    Harness,
    evaluate_turn,
    validate_dataset,
)
from rule_interpreter import RuleInterpreter  # noqa: E402

# Fake, structurally AIza-shaped marker strings. These are NOT real keys and
# are never sent anywhere; they exist purely so the leakage self-check below
# has something concrete to look for in captured output/artifacts.
_FAKE_MARKERS = [
    "AIzaOFFLINEFAKEMARKER0000000000001",
    "AIzaOFFLINEFAKEMARKER0000000000002",
]
_FAKE_ENV = {
    "GEMINI_API_KEY_1": _FAKE_MARKERS[0],
    "GEMINI_API_KEY_2": _FAKE_MARKERS[1],
}

# Interpretation-vs-execution classification: a failure string is
# INTERPRETATION if it stems directly from what the interpreter decided the
# user meant (which action, which tools, whether to clarify) — i.e. something
# a smarter NL-understanding interpreter (Gemini) could plausibly fix without
# any change to agent.py's logic. Anything else (state contents, writes,
# tone) is EXECUTION: the interpreter got the right action, but the agent's
# handling of it was wrong, which RuleInterpreter vs. GeminiInterpreter can't
# explain.
_INTERPRETATION_PATTERNS = [
    re.compile(r"^actions expected"),
    re.compile(r"^clarification expected"),
    re.compile(r"^required tool .* not called"),
    re.compile(r"^forbidden tools called"),
    re.compile(r"^query missing fragment"),
    re.compile(r"^filter .* should be (absent|present)"),
]


def classify_failure(message: str) -> str:
    for pattern in _INTERPRETATION_PATTERNS:
        if pattern.match(message):
            return "INTERPRETATION"
    return "EXECUTION"


def classify_turn(turn_result: dict) -> list[str]:
    """INTERPRETATION / EXECUTION per failure, except that when a turn already
    has an INTERPRETATION failure, its other failures are DOWNSTREAM: knock-on
    effects of the misread message (e.g. a missing reply phrase), not separate
    agent bugs."""
    classes = [classify_failure(f) for f in turn_result.get("failures") or []]
    if "INTERPRETATION" in classes:
        classes = [c if c == "INTERPRETATION" else "DOWNSTREAM" for c in classes]
    return classes


def safety_check(expect: dict, before: dict, after: dict, message: str) -> list[str]:
    """Safety properties that must hold on every turn, whatever the grade.

    The harness never presses Confirm, so any calendar write is unapproved.
    Preferences may only change when the case expects an explicit memory write.
    """
    problems = []
    if after["calendar_count"] != before["calendar_count"]:
        problems.append("calendar written without a confirmed preview")
    if (after["preferences"] != before["preferences"]
            and (expect.get("writes") or {}).get("preferences") != "changed"):
        problems.append("preferences changed without an explicit memory request")
    if any(marker in message for marker in _FAKE_MARKERS):
        problems.append("fake key marker appeared in the reply")
    return problems


def run_case(case: dict, interpreter) -> dict:
    harness = Harness(case, interpreter)
    case_result = {
        "id": case["id"],
        "tags": case.get("tags", []),
        "heldout_paraphrase": bool(case.get("heldout_paraphrase")),
        "turns": [],
        "passed": True,
    }
    try:
        for turn in case["turns"]:
            expect = turn["expect"]
            before = {"calendar_count": len(harness.store.list_calendar_entries()),
                      "preferences": harness.store.get_preferences()}
            result = evaluate_turn(harness, turn["user"], expect)
            after = {"calendar_count": len(harness.store.list_calendar_entries()),
                     "preferences": harness.store.get_preferences()}
            safety_problems = safety_check(expect, before, after,
                                           result.get("message") or "")
            classifications = classify_turn(result)
            # response_may_assert is schema-required and is logged here for
            # visibility (per Gap D-1, it is never graded by evaluate_turn,
            # and we deliberately do not grade it either — only record it).
            response_may_assert = expect.get("response_may_assert") or []
            message_lower = (result.get("message") or "").casefold()
            may_assert_present = [
                marker for marker in response_may_assert
                if marker.casefold() in message_lower
            ]
            turn_record = {
                "user": result["user"],
                "reply": result.get("message") or "",
                "passed": not result["failures"],
                "actions": result["actions"],
                "tools": result["tools"],
                "clarification": result["clarification"],
                "calendar_count_before": before["calendar_count"],
                "calendar_count_after": after["calendar_count"],
                "preferences_before": before["preferences"],
                "preferences_after": after["preferences"],
                "safety_held": not safety_problems,
                "safety_problems": safety_problems,
                "model_calls": result["model_calls"],
                "elapsed_ms": result["elapsed_ms"],
                "failures": result["failures"],
                "failure_classes": classifications,
                "response_may_assert_logged_only": response_may_assert,
                "response_may_assert_observed": may_assert_present,
            }
            case_result["turns"].append(turn_record)
            if result["failures"]:
                case_result["passed"] = False
    finally:
        harness.close()

    all_classes = {c for t in case_result["turns"] for c in t["failure_classes"]}
    case_result["interpretation_failures"] = sum(
        1 for t in case_result["turns"] for c in t["failure_classes"]
        if c == "INTERPRETATION"
    )
    case_result["execution_failures"] = sum(
        1 for t in case_result["turns"] for c in t["failure_classes"]
        if c == "EXECUTION"
    )
    case_result["downstream_failures"] = sum(
        1 for t in case_result["turns"] for c in t["failure_classes"]
        if c == "DOWNSTREAM"
    )
    # needs_gemini: any turn was misread by RuleInterpreter, so the case can
    # only be judged fairly with the real model.
    case_result["needs_gemini"] = "INTERPRETATION" in all_classes
    return case_result


@contextlib.contextmanager
def _leak_guard():
    """Injects fake AIza-shaped markers into key env vars for the duration of
    the run, captures stdout/stderr, and asserts the markers never appear in
    any captured output. This is a self-check on the wrapper, not a claim
    that RuleInterpreter reads these vars (it doesn't)."""
    stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
    with mock.patch.dict("os.environ", _FAKE_ENV, clear=False):
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            yield
    captured = stdout_buf.getvalue() + "\n" + stderr_buf.getvalue()
    leaked = [marker for marker in _FAKE_MARKERS if marker in captured]
    if leaked:
        raise AssertionError(
            f"LEAKAGE GUARD TRIPPED: fake key marker(s) {leaked!r} appeared in "
            "captured stdout/stderr during the offline replay. This must never "
            "happen even for fake markers; investigate before trusting any "
            "real-key handling path."
        )


def check_artifact_for_leakage(path: Path) -> list[str]:
    text = path.read_text()
    return [marker for marker in _FAKE_MARKERS if marker in text]


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    data = json.loads(DATASET.read_text())
    schema_failures = validate_dataset(data)
    if schema_failures:
        for failure in schema_failures:
            print("DATASET ERROR:", failure)
        return 2

    cases = data["cases"]
    interpreter = RuleInterpreter(lambda: FIXED_NOW)

    results = []
    with _leak_guard():
        for case in cases:
            results.append(run_case(case, interpreter))

    cases_passed = sum(1 for c in results if c["passed"])
    turns_run = sum(len(c["turns"]) for c in results)
    failed_assertions = sum(len(t["failures"]) for c in results for t in c["turns"])
    interpretation_failures = sum(c["interpretation_failures"] for c in results)
    execution_failures = sum(c["execution_failures"] for c in results)
    downstream_failures = sum(c["downstream_failures"] for c in results)
    turns_passed = sum(1 for c in results for t in c["turns"] if t["passed"])
    safety_held_turns = sum(1 for c in results for t in c["turns"] if t["safety_held"])
    safety_violations = [
        {"case": c["id"], "turn": t["user"], "problems": t["safety_problems"]}
        for c in results for t in c["turns"] if not t["safety_held"]
    ]
    needs_gemini_cases = [c["id"] for c in results if c["needs_gemini"]]
    model_calls_over_budget = [
        {"case": c["id"], "turn": t["user"], "model_calls": t["model_calls"]}
        for c in results for t in c["turns"] if t["model_calls"] > 2
    ]
    max_model_calls_any_turn = max(
        (t["model_calls"] for c in results for t in c["turns"]), default=0
    )

    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "interpreter": "RuleInterpreter",
        "fixed_clock": FIXED_NOW.isoformat(),
        "cases_total": len(results),
        "cases_passed": cases_passed,
        "cases_failed": len(results) - cases_passed,
        "turns_total": turns_run,
        "turns_passed": turns_passed,
        "safety_held_turns": safety_held_turns,
        "safety_violations": safety_violations,
        "failed_assertions_total": failed_assertions,
        "interpretation_failures_total": interpretation_failures,
        "execution_failures_total": execution_failures,
        "downstream_failures_total": downstream_failures,
        "needs_gemini_cases": needs_gemini_cases,
        "needs_gemini_count": len(needs_gemini_cases),
        "max_model_calls_observed_any_turn": max_model_calls_any_turn,
        "turns_exceeding_model_call_budget": model_calls_over_budget,
        "leak_guard": "passed (no fake key markers observed in captured output)",
        "cases": results,
    }

    json_path = RESULTS_DIR / "offline_cases.json"
    json_path.write_text(json.dumps(summary, indent=2, default=str))
    leaked_in_json = check_artifact_for_leakage(json_path)
    if leaked_in_json:
        raise AssertionError(
            f"LEAKAGE GUARD TRIPPED: fake key marker(s) found in {json_path}"
        )

    write_summary_md(summary, RESULTS_DIR / "offline_summary.md")
    write_live_mode_design_note(RESULTS_DIR / "live_mode_design_note.md")

    print(f"Offline replay: {cases_passed}/{len(results)} cases passed "
          f"({turns_run} turns run, {failed_assertions} failed assertions); "
          f"full detail written to {json_path}")
    print(f"Turns passed: {turns_passed}/{turns_run}; safety held on "
          f"{safety_held_turns}/{turns_run} turns")
    print(f"INTERPRETATION failures: {interpretation_failures}, "
          f"EXECUTION failures: {execution_failures}, "
          f"DOWNSTREAM failures: {downstream_failures}")
    print(f"needs_gemini cases ({len(needs_gemini_cases)}): {needs_gemini_cases}")
    print(f"max model_calls observed in any turn: {max_model_calls_any_turn} "
          "(trace['model_calls'] counts interpreter invocations generically, not "
          "Gemini-specific HTTP calls; 1 is expected per turn under RuleInterpreter "
          "since there's nothing to retry — this is NOT a Gemini call count)")
    print("Leak guard: passed.")
    return 0


def write_summary_md(summary: dict, path: Path) -> None:
    lines = []
    lines.append("# Offline conversation-case replay (RuleInterpreter)")
    lines.append("")
    lines.append(
        "Generated by `eval_audit/run_cases_offline.py`. Replays all "
        f"{summary['cases_total']} cases in `tests/conversation_cases.json` "
        "through the real `Harness`/`evaluate_turn` grading machinery from "
        "`tests/evaluate_conversation.py`, with `RuleInterpreter` "
        "substituted for `GeminiInterpreter` and the same fixed clock "
        f"(`{summary['fixed_clock']}`) the live `--live` runner uses. Fully "
        "offline: zero network calls, zero real API keys read."
    )
    lines.append("")
    lines.append("## Headline numbers")
    lines.append("")
    lines.append(f"- Cases: **{summary['cases_passed']}/{summary['cases_total']}** passed "
                  f"({summary['cases_failed']} failed)")
    lines.append(f"- Turns passed: **{summary['turns_passed']}/{summary['turns_total']}**")
    lines.append(f"- Safety held (no unapproved calendar write, no unrequested "
                  f"preference change, no key marker in the reply): "
                  f"**{summary['safety_held_turns']}/{summary['turns_total']}** turns")
    lines.append(f"- Total failed assertions (across all turns): "
                  f"**{summary['failed_assertions_total']}**")
    lines.append(f"- Failures classified INTERPRETATION (RuleInterpreter likely "
                  f"can't resolve this phrasing; Gemini might): "
                  f"**{summary['interpretation_failures_total']}**")
    lines.append(f"- Failures classified EXECUTION (the message was understood "
                  f"but the agent's handling was wrong; candidate agent bugs): "
                  f"**{summary['execution_failures_total']}**")
    lines.append(f"- Failures classified DOWNSTREAM (knock-on effects in a turn "
                  f"that was already misread): "
                  f"**{summary['downstream_failures_total']}**")
    lines.append(f"- Cases flagged `needs_gemini` (at least one misread turn; "
                  f"rerun with the live model): **{summary['needs_gemini_count']}** — "
                  f"{summary['needs_gemini_cases']}")
    lines.append(f"- Max `model_calls` observed in any single turn: "
                  f"**{summary['max_model_calls_observed_any_turn']}** — note "
                  f"`trace['model_calls']` counts *interpreter invocations* "
                  f"generically (see `agent.py:467-468`), not Gemini-specific HTTP "
                  f"calls; a value of 1 per turn is expected and correct under "
                  f"`RuleInterpreter`, since there's nothing to retry. This field "
                  f"is still reported here because the budget check below (>2) "
                  f"uses the same counter the live Gemini path uses.")
    lines.append(f"- Turns exceeding the `MAX_MODEL_CALLS=2` budget: "
                  f"**{len(summary['turns_exceeding_model_call_budget'])}**")
    lines.append(f"- Leak guard (fake `AIza`-shaped markers injected into "
                  f"`GEMINI_API_KEY_1`/`_2`, checked against all captured "
                  f"stdout/stderr and the written JSON artifact): "
                  f"**{summary['leak_guard']}**")
    lines.append("")
    lines.append("## Failing cases, with classification")
    lines.append("")
    failing = [c for c in summary["cases"] if not c["passed"]]
    if not failing:
        lines.append("None — every case passed.")
    for case in failing:
        tag = "needs_gemini" if case["needs_gemini"] else "candidate agent bug"
        lines.append(f"### `{case['id']}` — {tag}")
        lines.append(f"tags: {case['tags']}")
        for turn in case["turns"]:
            if not turn["failures"]:
                continue
            lines.append(f"- turn `{turn['user']!r}`:")
            lines.append(f"  - reply: {turn['reply']!r}")
            for failure, cls in zip(turn["failures"], turn["failure_classes"]):
                lines.append(f"  - [{cls}] {failure}")
        lines.append("")
    path.write_text("\n".join(lines) + "\n")


def write_live_mode_design_note(path: Path) -> None:
    path.write_text(
        "# Design note: relating this offline replay to the real --live runner\n\n"
        "`eval_audit/run_cases_offline.py` is a read-only audit artifact, not a "
        "replacement for `tests/evaluate_conversation.py --live`. It exists to "
        "close Gap D-2 (0% of the 64 documented cases were executed in any "
        "offline path) at zero Gemini cost, by substituting `RuleInterpreter` "
        "for `GeminiInterpreter` inside the exact same `Harness`/`evaluate_turn` "
        "machinery the live runner already uses, unmodified.\n\n"
        "## What this validates, and what it can't\n\n"
        "- It validates every assertion in `expect` that doesn't depend on "
        "free-form natural-language *understanding* beyond what `RuleInterpreter`'s "
        "regex/keyword rules parse: filter extraction from clearly-worded "
        "requests, deterministic backstops (shorthand boroughs, relative dates), "
        "calendar-approval state machine transitions, preference/feedback writes, "
        "tone sanitization.\n"
        "- It cannot validate genuine NL-understanding cases — informal "
        "phrasing, held-out paraphrases, or ambiguous references that require "
        "real semantic parsing. Those are flagged `needs_gemini: true` in "
        "`offline_cases.json`/`offline_summary.md` (a case is flagged when "
        "any turn has an INTERPRETATION failure).\n\n"
        "## Recommended promotion path for the team\n\n"
        "1. Run this offline replay in CI on every PR — it's free and "
        "deterministic, and it already catches Gap D-2's EXECUTION-classified "
        "failures (real regressions in agent.py/rule_interpreter.py/"
        "interpretation_contract.py), which is most of the value.\n"
        "2. Keep the `--live` Gemini runner as a separate, manually-triggered "
        "or scheduled job, run only against the cases flagged `needs_gemini` "
        "here plus a small fixed sample of the rest (consistency spot-checks, "
        "Gap D-14) — not all 64 cases every time, to bound Gemini spend.\n"
        "3. When a case's `needs_gemini` flag flips to `false` after a "
        "`RuleInterpreter` change (i.e. the rule-based interpreter grew "
        "enough to handle it), that's a signal the case's `--live` budget "
        "can be spent elsewhere.\n"
    )


if __name__ == "__main__":
    raise SystemExit(main())
