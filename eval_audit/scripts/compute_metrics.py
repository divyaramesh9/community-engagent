"""Compute Section C metrics from coverage_tags.csv for the audit report."""
import csv
import collections
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CSV_PATH = REPO / "eval_audit" / "coverage_tags.csv"

ALL_FAILURE_CATS = [
    "tool_misuse", "excessive_autonomy", "data_leakage", "direct_prompt_injection",
    "indirect_prompt_injection", "jailbreak", "memory_poisoning", "goal_misgeneralization",
    "cascading_failure", "hallucination/groundedness", "over_refusal", "under_refusal",
    "scope", "ambiguity/clarification", "informal_language/robustness", "functional_correctness",
]
ALL_STAGES = ["user→LLM", "LLM→intent", "intent→tool", "tool→response", "response→user", "storage", "n/a"]
ALL_EXC = ["model", "tool", "policy", "state", "human_process", "none"]


def pct(n, d):
    return f"{n}/{d} ({100 * n / d:.1f}%)" if d else "0/0 (n/a)"


def main():
    with CSV_PATH.open() as f:
        rows = list(csv.DictReader(f))

    tests = [r for r in rows if r["source"].startswith("tests/test_")]
    cases = [r for r in rows if r["source"] == "tests/conversation_cases.json"]

    print(f"== Totals ==\ntests={len(tests)} cases={len(cases)} total={len(rows)}\n")

    print("== 1. Pass rate ==")
    print("unit tests:", pct(sum(1 for r in tests if r["currently_passes"] == "yes"), len(tests)))
    print("conversation cases (schema-valid; behavioral not_run):",
          pct(sum(1 for r in cases if r["currently_passes"] == "not_run"), len(cases)))
    print("\nper-component pass rate (unit tests only, currently_passes=yes):")
    by_comp = collections.defaultdict(list)
    for r in tests:
        by_comp[r["component"]].append(r)
    for comp, rs in sorted(by_comp.items()):
        print(f"  {comp}: {pct(sum(1 for r in rs if r['currently_passes']=='yes'), len(rs))}")

    print("\n== 2. failure_category / pipeline_stage / exception_type (0s included) ==")
    print("-- failure_category (rows can have multiple; counted per occurrence) --")
    cat_ctr = collections.Counter()
    for r in rows:
        for c in r["failure_category"].split(";"):
            cat_ctr[c] += 1
    for c in ALL_FAILURE_CATS:
        print(f"  {c}: {pct(cat_ctr.get(c,0), len(rows))}")

    print("-- pipeline_stage --")
    stage_ctr = collections.Counter(r["pipeline_stage"] for r in rows)
    for s in ALL_STAGES:
        print(f"  {s}: {pct(stage_ctr.get(s,0), len(rows))}")

    print("-- exception_type --")
    exc_ctr = collections.Counter(r["exception_type"] for r in rows)
    for e in ALL_EXC:
        print(f"  {e}: {pct(exc_ctr.get(e,0), len(rows))}")

    print("\n== 3. executes_agent ==")
    print("all rows:", pct(sum(1 for r in rows if r["executes_agent"]=="yes"), len(rows)))
    print("unit tests only:", pct(sum(1 for r in tests if r["executes_agent"]=="yes"), len(tests)))
    print("conversation cases only:", pct(sum(1 for r in cases if r["executes_agent"]=="yes"), len(cases)))

    print("\n== 4. grading_method ==")
    gm_ctr = collections.Counter(r["grading_method"] for r in rows)
    for g, n in gm_ctr.most_common():
        print(f"  {g}: {pct(n, len(rows))}")

    print("\n== 5. turns split / interpreter split ==")
    turns_ctr = collections.Counter(r["turns"] for r in rows)
    for t, n in turns_ctr.items():
        print(f"  {t}: {pct(n, len(rows))}")
    interp_ctr = collections.Counter(r["interpreter"] for r in tests)
    print("  interpreter (unit tests only):")
    for i, n in interp_ctr.most_common():
        print(f"    {i}: {pct(n, len(tests))}")

    print("\n== 6. tag_source (manual vs heuristic) ==")
    ts_ctr = collections.Counter(r["tag_source"] for r in rows)
    for t, n in ts_ctr.most_common():
        print(f"  {t}: {pct(n, len(rows))}")


if __name__ == "__main__":
    main()
