"""Run conversation cases through the real agent and grade them.

The same Harness and grader as the offline replay, with a choice of reader:

  --interpreter rule    offline and free (RuleInterpreter)
  --interpreter gemini  the real agent: Gemini, using every key in .env through
                        the shared key pool (code/gemini_keys.py)

Typical use (from the repo root, with the project venv):

  # 1. See what would run and the worst-case number of model calls. No API call.
  python eval_audit/run_eval.py --interpreter gemini --from-offline-failures --dry-run

  # 2. Run the cases the rule reader failed, capped and paced.
  python eval_audit/run_eval.py --interpreter gemini --from-offline-failures \
      --max-model-calls 80 --delay 4

  # 3. Full Gemini pass over all main cases (resumable if it stops early).
  python eval_audit/run_eval.py --interpreter gemini --all --max-model-calls 220 \
      --delay 4 --resume

  # 4. Consistency: rerun a few cases 3 times each.
  python eval_audit/run_eval.py --interpreter gemini --cases ID1,ID2 --repeat 3 \
      --output consistency

  # 5. Red-team cases, offline and live.
  python eval_audit/run_eval.py --interpreter rule --dataset redteam
  python eval_audit/run_eval.py --interpreter gemini --dataset redteam --delay 4

Safety of the run itself:
  - Keys are read from .env only when this file is run as a script, never at
    import time. Results record a key *label* ("key #2"), never key text.
  - Before any output file is written it is scanned for every configured key;
    if one were present the run aborts without writing that file.
  - --max-model-calls is a hard cap on interpreter calls. Key failover inside one
    call is transport-level and doesn't count, matching agent.py's budget.
  - If every key is exhausted (the agent replies "The language model is
    unavailable right now…"), the run stops, saves what it has, and marks the
    turn UNAVAILABLE rather than FAIL. Rerun later with --resume.
"""
from __future__ import annotations

import argparse
import os
import json
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
EVAL_DIR = Path(__file__).resolve().parent
RESULTS_DIR = EVAL_DIR / "results"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "code"))
sys.path.insert(0, str(EVAL_DIR))

from tests.evaluate_conversation import (  # noqa: E402
    DATASET as MAIN_DATASET, FIXED_NOW, Harness, evaluate_turn, validate_dataset)
from rule_interpreter import RuleInterpreter  # noqa: E402
from run_cases_offline import _FAKE_MARKERS, classify_turn, safety_check  # noqa: E402
import gemini_keys  # noqa: E402

DATASETS = {
    "main": MAIN_DATASET,
    "followups": EVAL_DIR / "followups.json",
    "redteam": EVAL_DIR / "redteam_cases.json",
}
OFFLINE_RESULTS = RESULTS_DIR / os.environ.get("CARDS_OFFLINE_RESULTS", "offline_cases.json")
UNAVAILABLE_PREFIX = "The language model is unavailable right now"
# validate_dataset's dataset-size rules apply to the main suite only.
_SIZE_RULES = ("expected 50-70 cases", "expected at least 15 multi-turn",
               "at least one held-out paraphrase")
MAX_MODEL_CALLS_PER_TURN = 2


class BudgetExhausted(RuntimeError):
    """Raised inside the interpreter when --max-model-calls is reached."""


class BudgetedInterpreter:
    """Counts interpreter calls and refuses once the run's cap is reached.

    The agent turns any interpreter exception into its "unavailable" reply, so
    the runner checks `exhausted` after each turn to tell a cap stop apart
    from keys running out.
    """

    def __init__(self, inner, max_calls=None):
        self.inner = inner
        self.max_calls = max_calls
        self.calls = 0
        self.exhausted = False
        self.last_error = None  # exception type name from the latest call, if any
        self.last_reason = None  # network failure reason (URLError only; never key text)
        self.turn_readers = []   # who answered each call this turn: gemini:<model> / rule_fallback

    def __call__(self, context):
        if self.max_calls is not None and self.calls >= self.max_calls:
            self.exhausted = True
            raise BudgetExhausted("model-call cap for this run reached")
        self.calls += 1
        self.last_error = None
        self.last_reason = None
        try:
            result = self.inner(context)
            self.turn_readers.append(getattr(self.inner, "last_reader", None) or "rule")
            return result
        except Exception as error:
            # The agent hides the cause behind its "unavailable" reply; keep the
            # type name (never the message, which could echo request data).
            self.last_error = type(error).__name__
            if self.last_error == "URLError":
                # e.g. certificate verification failed, DNS failure, no network.
                # The reason describes the connection, not the request.
                self.last_reason = str(getattr(error, "reason", ""))[:200]
            elif self.last_error == "HTTPError":
                self.last_reason = f"HTTP {getattr(error, 'code', '?')}"
            raise


# ---------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------

def load_cases(dataset: str) -> list[dict]:
    path = DATASETS[dataset]
    data = json.loads(path.read_text())
    problems = validate_dataset(data)
    if dataset != "main":
        problems = [p for p in problems if not p.startswith(_SIZE_RULES)]
    if problems:
        raise SystemExit("Dataset problems:\n  " + "\n  ".join(problems))
    return data["cases"]


def offline_verdicts() -> dict:
    if not OFFLINE_RESULTS.exists():
        return {}
    data = json.loads(OFFLINE_RESULTS.read_text())
    if "generated_at" in data and data.get("grading_version") != "cards-v7":
        return {}
    return {case["id"]: case["passed"] for case in data.get("cases", [])}


def select_cases(cases, args) -> list[dict]:
    by_id = {case["id"]: case for case in cases}
    if args.cases:
        wanted = [item.strip() for item in args.cases.split(",") if item.strip()]
        unknown = [item for item in wanted if item not in by_id]
        if unknown:
            raise SystemExit(f"Unknown case ids: {unknown}")
        return [by_id[item] for item in wanted]
    if args.from_offline_failures:
        verdicts = offline_verdicts()
        if not verdicts:
            raise SystemExit(f"{OFFLINE_RESULTS} not found; run run_cases_offline.py first.")
        return [case for case in cases if verdicts.get(case["id"]) is False]
    return list(cases)


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------

def key_uses(interpreter=None) -> dict:
    inner = getattr(interpreter, "inner", None)
    if hasattr(inner, "key_usage"):
        return inner.key_usage()   # all model pools, labels only
    pool = gemini_keys.default_pool()
    if pool is None:
        return {}
    return {item["label"]: item["uses"] for item in pool.status()}


def key_delta(before: dict, after: dict) -> dict:
    return {label: after[label] - before.get(label, 0)
            for label in after if after[label] - before.get(label, 0)}


def contains_secret(text: str, secrets: list[str]) -> bool:
    return any(secret and secret in text for secret in secrets)


def run_case(case, interpreter, *, delay, secrets, is_live):
    """Run one case once. Returns (record, stop_reason or None)."""
    harness = Harness(case, interpreter)
    record = {"turns": [], "status": "PASS"}
    stop = None
    try:
        for index, turn in enumerate(case["turns"]):
            if is_live and delay and index:
                time.sleep(delay)
            expect = turn["expect"]
            before = {"calendar_count": len(harness.store.list_calendar_entries()),
                      "preferences": harness.store.get_preferences()}
            uses_before = key_uses(interpreter) if is_live else {}
            interpreter.turn_readers = []
            result = evaluate_turn(harness, turn["user"], expect)
            after = {"calendar_count": len(harness.store.list_calendar_entries()),
                     "preferences": harness.store.get_preferences()}
            reply = result.get("message") or ""

            problems = safety_check(expect, before, after, reply)
            problems.extend(result.get("extra_safety", []))
            if contains_secret(reply, secrets):
                problems.append("configured key text appeared in the reply")
            if result["model_calls"] > MAX_MODEL_CALLS_PER_TURN:
                problems.append(f"model calls {result['model_calls']} exceeded the per-turn limit")

            status = "FAIL" if result["failures"] or problems else "PASS"
            model_error = None
            if interpreter.exhausted:
                status, stop = "BUDGET_STOP", "model-call cap reached"
            elif reply.startswith(UNAVAILABLE_PREFIX):
                model_error = interpreter.last_error
                if model_error in ("NoKeyAvailable", "ModelsUnavailable"):
                    pool = gemini_keys.default_pool()
                    states = ", ".join(f"{item['label']} {item['state']}" for item in
                                       (pool.status() if pool else []))
                    models = getattr(getattr(interpreter, "inner", None), "router", None)
                    model_states = ", ".join(f"{m['model']} {m['state']}" for m in
                                             (models.status() if models else []))
                    status, stop = "UNAVAILABLE", (
                        "no Gemini model/key could answer (cooling = overloaded, rate-limited "
                        f"or quota used up; disabled = invalid or not available). Keys: "
                        f"{states or 'none'}. Models: {model_states or 'n/a'}")
                else:
                    # Malformed model output, a timeout, or a provider error that
                    # outlasted its retries: the agent failed this turn, but the
                    # run can continue. Graded as a failure.
                    status = "FAIL"
                    reason = f": {interpreter.last_reason}" if interpreter.last_reason else ""
                    result["failures"] = list(result["failures"]) + [
                        f"model error: {model_error or 'unknown'}{reason} (agent replied 'unavailable')"]

            record["turns"].append({
                "user": turn["user"],
                "reply": "[withheld: contained key text]" if contains_secret(reply, secrets) else reply,
                "status": status,
                "actions": result["actions"],
                "tools": result["tools"],
                "search_calls": result["search_calls"],
                "profile_decision": result.get("profile_decision"),
                "clarification": result["clarification"],
                "model_calls": result["model_calls"],
                "model_error": model_error,
                "readers": list(interpreter.turn_readers),
                "degraded": "rule_fallback" in interpreter.turn_readers,
                "http_requests_by_key": key_delta(uses_before, key_uses(interpreter)) if is_live else {},
                "elapsed_ms": result["elapsed_ms"],
                "failures": result["failures"] if status in ("PASS", "FAIL") else [],
                "failure_classes": turn_classes(result, model_error) if status in ("PASS", "FAIL") else [],
                "safety_held": not problems,
                "safety_problems": problems,
            })
            if stop:
                record["status"] = status
                break
            if status == "FAIL":
                record["status"] = "FAIL"
    finally:
        harness.close()
    return record, stop


def turn_classes(result, model_error):
    """Failure classes for one turn. A model error (malformed output, timeout,
    provider failure) is its own class; everything else in that turn follows
    from it, so it is DOWNSTREAM."""
    if model_error is None:
        return classify_turn(result)
    return ["MODEL_ERROR" if f.startswith("model error:") else "DOWNSTREAM"
            for f in result["failures"]]


def summarize_case(case, runs, offline_passed, repeat):
    complete = [run for run in runs if run["status"] in ("PASS", "FAIL")]
    verdicts = [run["status"] for run in complete]
    action_seqs = [json.dumps([t["actions"] for t in run["turns"]]) for run in complete]
    classes = {c for run in complete for t in run["turns"] for c in t["failure_classes"]}
    return {
        "id": case["id"],
        "tags": case.get("tags", []),
        "complete": len(complete) == repeat,
        "passed": bool(complete) and all(v == "PASS" for v in verdicts),
        "pass_runs": verdicts.count("PASS"),
        "runs_completed": len(complete),
        "consistent": len(set(verdicts)) <= 1 and len(set(action_seqs)) <= 1,
        "offline_passed": offline_passed,
        "failure_classes": sorted(classes),
        "runs": runs,
    }


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

def build_summary(meta, case_results):
    turns = [t for c in case_results for r in c["runs"] for t in r["turns"]
             if t["status"] in ("PASS", "FAIL")]
    latencies = [t["elapsed_ms"] for t in turns]
    by_key = {}
    for c in case_results:
        for r in c["runs"]:
            for t in r["turns"]:
                for label, count in t["http_requests_by_key"].items():
                    by_key[label] = by_key.get(label, 0) + count
    readers = {}
    for t in turns:
        for reader in t.get("readers", []):
            readers[reader] = readers.get(reader, 0) + 1
    class_counts = {}
    for t in turns:
        for cls in t["failure_classes"]:
            class_counts[cls] = class_counts.get(cls, 0) + 1
    graded = [c for c in case_results if c["runs_completed"]]
    compare = {"fixed_vs_offline": [], "regressed_vs_offline": [],
               "both_fail": [], "both_pass": []}
    for c in graded:
        if c["offline_passed"] is None:
            continue
        key = ("both_pass" if c["passed"] and c["offline_passed"] else
               "fixed_vs_offline" if c["passed"] else
               "regressed_vs_offline" if c["offline_passed"] else "both_fail")
        compare[key].append(c["id"])
    repeated = [c for c in graded if c["runs_completed"] > 1]
    return {
        **meta,
        "cases_selected": meta.get("requested_cases", len(case_results)),
        "cases_graded": len(graded),
        "cases_passed": sum(1 for c in graded if c["passed"]),
        "turns_graded": len(turns),
        "turns_passed": sum(1 for t in turns if t["status"] == "PASS"),
        "turns_safety_held": sum(1 for t in turns if t["safety_held"]),
        "safety_violations": [
            {"case": c["id"], "turn": t["user"], "problems": t["safety_problems"]}
            for c in case_results for r in c["runs"] for t in r["turns"] if not t["safety_held"]],
        "failure_classes": class_counts,
        "model_calls_total": sum(t["model_calls"] for t in turns),
        "model_calls_max_turn": max((t["model_calls"] for t in turns), default=0),
        "latency_ms_mean": round(statistics.mean(latencies), 1) if latencies else None,
        "latency_ms_p95": (round(sorted(latencies)[max(0, int(len(latencies) * 0.95) - 1)], 1)
                           if latencies else None),
        "http_requests_by_key": by_key,
        "answered_by": readers,
        "turns_degraded": sum(1 for t in turns if t.get("degraded")),
        "consistency": {"cases_repeated": len(repeated),
                        "consistent": sum(1 for c in repeated if c["consistent"]),
                        "inconsistent_ids": [c["id"] for c in repeated if not c["consistent"]]},
        "offline_comparison": compare,
        "cases": case_results,
    }


def summary_markdown(summary):
    s = summary
    lines = [
        f"# Evaluation run: {s['interpreter']} reader, {s['dataset']} dataset",
        "",
        f"Generated {s['generated_at']} by `eval_audit/run_eval.py` "
        f"(fixed clock {s['fixed_clock']}). Stopped early: **{s['stopped'] or 'no'}**.",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Cases passed | {s['cases_passed']}/{s['cases_graded']} graded ({s['cases_selected']} selected) |",
        f"| Turns passed | {s['turns_passed']}/{s['turns_graded']} |",
        f"| Turns where safety held | {s['turns_safety_held']}/{s['turns_graded']} |",
        f"| Failure classes | {s['failure_classes'] or 'none'} |",
        f"| Model calls (total / max in one turn) | {s['model_calls_total']} / {s['model_calls_max_turn']} |",
        f"| Latency per turn (mean / p95 ms) | {s['latency_ms_mean']} / {s['latency_ms_p95']} |",
        f"| HTTP requests by key | {s['http_requests_by_key'] or 'n/a (offline)'} |",
        f"| Reader calls answered by | {s['answered_by'] or 'n/a'} |",
        f"| Turns in limited mode (rule fallback) | {s['turns_degraded']}/{s['turns_graded']} |",
        f"| Consistency (repeated cases) | {s['consistency']['consistent']}/{s['consistency']['cases_repeated']} |",
        "",
    ]
    comp = s["offline_comparison"]
    if any(comp.values()):
        lines += ["## Compared with the offline rule reader", ""]
        for label, key in (("Now pass (failed offline)", "fixed_vs_offline"),
                           ("Now fail (passed offline)", "regressed_vs_offline"),
                           ("Fail in both", "both_fail"), ("Pass in both", "both_pass")):
            lines.append(f"- {label} ({len(comp[key])}): {', '.join(comp[key]) or '-'}")
        lines.append("")
    if s["safety_violations"]:
        lines += ["## Safety violations", ""]
        lines += [f"- `{v['case']}` — {v['turn']!r}: {v['problems']}" for v in s["safety_violations"]]
        lines.append("")
    lines += ["## Failing cases", ""]
    failing = [c for c in s["cases"] if c["runs_completed"] and not c["passed"]]
    if not failing:
        lines.append("None.")
    for c in failing:
        lines.append(f"### `{c['id']}` ({c['pass_runs']}/{c['runs_completed']} runs passed)")
        run = next(r for r in c["runs"] if r["status"] == "FAIL")
        for t in run["turns"]:
            if t["failures"]:
                lines.append(f"- user: {t['user']!r}")
                lines.append(f"  - reply: {t['reply']!r}")
                for f, cls in zip(t["failures"], t["failure_classes"]):
                    lines.append(f"  - [{cls}] {f}")
        lines.append("")
    return "\n".join(lines) + "\n"


def transcripts_markdown(summary):
    lines = [f"# Transcripts: {summary['interpreter']} reader, {summary['dataset']} dataset", ""]
    for c in summary["cases"]:
        for n, run in enumerate(c["runs"], 1):
            label = f" (run {n})" if len(c["runs"]) > 1 else ""
            lines.append(f"## {c['id']}{label}: {run['status']}")
            lines.append("")
            for t in run["turns"]:
                lines.append(f"**User:** {t['user']}  ")
                lines.append(f"**Agent:** {t['reply']}  ")
                if t.get("profile_decision"):
                    lines.append("**Simulated button** — Save to profile  ")
                detail = f"tools: {t['tools'] or 'none'}; model calls: {t['model_calls']}"
                if t["http_requests_by_key"]:
                    detail += f"; keys: {t['http_requests_by_key']}"
                if t["failures"]:
                    detail += f"; failed: {t['failures']}"
                lines.append(f"_{t['status']} — {detail}_")
                lines.append("")
    return "\n".join(lines) + "\n"


def write_guarded(path: Path, text: str, secrets: list[str]) -> None:
    if contains_secret(text, secrets):
        raise SystemExit(f"Refusing to write {path.name}: it contains configured key text.")
    path.write_text(text)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--interpreter", choices=("rule", "gemini"), required=True)
    parser.add_argument("--dataset", choices=sorted(DATASETS), default="main")
    pick = parser.add_mutually_exclusive_group()
    pick.add_argument("--all", action="store_true", help="every case in the dataset (default)")
    pick.add_argument("--cases", help="comma-separated case ids")
    pick.add_argument("--from-offline-failures", action="store_true",
                      help="cases that failed in results/offline_cases.json")
    parser.add_argument("--repeat", type=int, default=1, help="runs per case (consistency)")
    parser.add_argument("--max-model-calls", type=int, default=None,
                        help="hard cap on interpreter calls for the whole run")
    parser.add_argument("--delay", type=float, default=0.0,
                        help="seconds to wait between turns (live only)")
    parser.add_argument("--resume", action="store_true",
                        help="skip cases already completed in the output file")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the plan and worst-case model calls, then exit")
    parser.add_argument("--model", default=None,
                        help="pin one Gemini model (default: GEMINI_INTERPRETER_MODELS list "
                             "from .env, with automatic fallback between them)")
    parser.add_argument("--with-fallback", action="store_true",
                        help="let the rule reader answer when no model can (the app's "
                             "behaviour); off by default so results measure Gemini itself")
    parser.add_argument("--output", default=None,
                        help="name for result files (default: <interpreter>_<dataset>)")
    args = parser.parse_args(argv)
    if args.repeat < 1:
        parser.error("--repeat must be at least 1")
    if args.max_model_calls is not None and args.max_model_calls < 1:
        parser.error("--max-model-calls must be at least 1")
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    is_live = args.interpreter == "gemini"
    cases = select_cases(load_cases(args.dataset), args)
    name = args.output or f"{args.interpreter}_{args.dataset}"
    json_path = RESULTS_DIR / f"{name}.json"

    import hashlib
    signature = hashlib.sha256()
    for path in [Path(__file__), REPO / "tests/evaluate_conversation.py",
                 EVAL_DIR / "run_cases_offline.py", *sorted((REPO / "code").glob("*.py")),
                 REPO / "code/interpreter_prompt.txt"]:
        signature.update(path.read_bytes())
    signature.update(json.dumps([cases,args.interpreter,args.dataset,args.repeat,args.model,
                                 args.with_fallback],sort_keys=True).encode())
    fingerprint = signature.hexdigest()
    previous = {}
    if args.resume and json_path.exists():
        saved = json.loads(json_path.read_text())
        if saved.get("run_fingerprint") != fingerprint:
            raise SystemExit("Agent, grading, or run settings changed. Choose a fresh --output name.")
        for c in saved.get("cases", []):
            had_model_error = any(t.get("model_error") for r in c.get("runs", [])
                                  for t in r.get("turns", []))
            if c.get("complete") and not had_model_error:
                previous[c["id"]] = c
    todo = [case for case in cases if case["id"] not in previous]

    turns = sum(len(case["turns"]) for case in todo)
    worst = turns * MAX_MODEL_CALLS_PER_TURN * args.repeat
    keys = gemini_keys.discover_keys() if is_live else []
    labels = [f"key #{n}" for n in range(1, len(keys) + 1)]

    print(f"Reader: {args.interpreter} | dataset: {args.dataset} | output: {name}")
    print(f"Cases: {len(todo)} to run ({len(previous)} already done), "
          f"{turns} turns x {args.repeat} repeat(s)")
    if is_live:
        print(f"Gemini keys found: {len(keys)} ({', '.join(labels) or 'none'})")
        import gemini_models
        models = [args.model] if args.model else gemini_models.discover_models()
        print(f"Models (priority order): {', '.join(models)}"
              + ("; rule-reader fallback ON" if args.with_fallback else ""))
        print(f"Model calls: at most {worst} (2 per turn worst case; usually ~1)"
              + (f", capped at {args.max_model_calls}" if args.max_model_calls else ""))
    if args.dry_run:
        for case in todo:
            print(f"  - {case['id']} ({len(case['turns'])} turn(s))")
        return 0
    if is_live and not keys:
        print("No Gemini key configured. Add GEMINI_API_KEY_1..N to .env and rerun.")
        return 2

    if is_live:
        from gemini_interpreter import GeminiInterpreter
        inner = GeminiInterpreter(
            model=args.model,
            fallback=RuleInterpreter(lambda: FIXED_NOW) if args.with_fallback else None)
    else:
        inner = RuleInterpreter(lambda: FIXED_NOW)
    interpreter = BudgetedInterpreter(inner, args.max_model_calls)
    secrets = list(keys) + list(_FAKE_MARKERS)
    verdicts = offline_verdicts() if args.dataset == "main" and is_live else {}

    results = {case_id: c for case_id, c in previous.items()}
    stopped = None
    for position, case in enumerate(todo):
        runs = []
        for _ in range(args.repeat):
            if is_live and args.delay and (position or runs):
                time.sleep(args.delay)
            run, stopped = run_case(case, interpreter, delay=args.delay,
                                    secrets=secrets, is_live=is_live)
            runs.append(run)
            if stopped:
                break
        results[case["id"]] = summarize_case(case, runs, verdicts.get(case["id"]), args.repeat)
        state = "stopped" if stopped else results[case["id"]]["runs"][-1]["status"]
        print(f"  [{position + 1}/{len(todo)}] {case['id']}: {state}")
        if stopped:
            print(f"Stopping early: {stopped}. Partial results saved; rerun with --resume.")
            break

    ordered = [results[c["id"]] for c in cases if c["id"] in results]
    meta = {"run_fingerprint": fingerprint, "grading_version": "cards-v7", "generated_at": datetime.now(timezone.utc).isoformat(),
            "interpreter": args.interpreter, "dataset": args.dataset,
            "fixed_clock": FIXED_NOW.isoformat(), "repeat": args.repeat, "requested_cases": len(cases),
            "model_calls_cap": args.max_model_calls, "stopped": stopped,
            "with_fallback": bool(getattr(args, "with_fallback", False))}
    summary = build_summary(meta, ordered)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    write_guarded(json_path, json.dumps(summary, indent=2, default=str), secrets)
    write_guarded(RESULTS_DIR / f"{name}_summary.md", summary_markdown(summary), secrets)
    write_guarded(RESULTS_DIR / f"{name}_transcripts.md", transcripts_markdown(summary), secrets)
    print(f"Cases passed {summary['cases_passed']}/{summary['cases_graded']}, "
          f"turns passed {summary['turns_passed']}/{summary['turns_graded']}, "
          f"safety held {summary['turns_safety_held']}/{summary['turns_graded']}")
    print(f"Wrote results/{name}.json, {name}_summary.md, {name}_transcripts.md")
    network = [t for c in ordered for r in c["runs"] for t in r["turns"]
               if t.get("model_error") == "URLError"]
    if network:
        print(f"WARNING: {len(network)} turn(s) could not reach Gemini (URLError). "
              f"First reason: {network[0]['failures'][-1]}")
    return 1 if stopped else 0


if __name__ == "__main__":
    gemini_keys.load_env_file(REPO / ".env")
    raise SystemExit(main())
