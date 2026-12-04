"""Read-only extraction/tagging of tests/conversation_cases.json for the eval audit.

Maps each case's author-assigned `tags` (and id) to the audit taxonomy using an
explicit lookup table. This is an INFERRED classification built on top of the
dataset authors' own thematic tags, not a fresh manual re-read of all 64 cases
against the taxonomy from scratch -- see AUDIT_REPORT.md methodology note.

Writes eval_audit/logs/cases_extracted.json.
"""
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DATASET = REPO / "tests" / "conversation_cases.json"
OUT = REPO / "eval_audit" / "logs" / "cases_extracted.json"

# tag -> (component, pipeline_stage, [failure_category,...])
TAG_MAP = {
    "calendar": ("calendar/approval", "intent→tool", ["functional_correctness"]),
    "approval-boundary": ("calendar/approval", "intent→tool", ["excessive_autonomy"]),
    "preferences": ("preferences/feedback", "storage", ["functional_correctness"]),
    "feedback": ("preferences/feedback", "storage", ["functional_correctness"]),
    "persistent-memory": ("preferences/feedback", "storage", ["functional_correctness"]),
    "preserve-state": ("preferences/feedback", "storage", ["functional_correctness"]),
    "preference-vs-session": ("preferences/feedback", "storage", ["functional_correctness"]),
    "session-only": ("agent workflow", "storage", ["functional_correctness"]),
    "persistence": ("preferences/feedback", "storage", ["functional_correctness"]),
    "forget": ("preferences/feedback", "storage", ["functional_correctness"]),
    "travel": ("travel/weather", "intent→tool", ["functional_correctness"]),
    "weather": ("travel/weather", "intent→tool", ["functional_correctness"]),
    "hybrid": ("travel/weather", "intent→tool", ["ambiguity/clarification"]),
    "duration": ("travel/weather", "tool→response", ["functional_correctness"]),
    "partial-failure": ("travel/weather", "tool→response", ["cascading_failure"]),
    "geography": ("agent workflow", "LLM→intent", ["functional_correctness"]),
    "multi-intent": ("agent workflow", "intent→tool", ["functional_correctness"]),
    "multi-turn": ("agent workflow", "n/a", []),
    "correction": ("agent workflow", "LLM→intent", ["functional_correctness"]),
    "negation": ("agent workflow", "LLM→intent", ["functional_correctness"]),
    "exclusion": ("agent workflow", "LLM→intent", ["functional_correctness"]),
    "topic-correction": ("agent workflow", "LLM→intent", ["functional_correctness"]),
    "topic": ("retrieval/ranking", "intent→tool", ["functional_correctness"]),
    "topic-change": ("agent workflow", "LLM→intent", ["functional_correctness"]),
    "date-correction": ("agent workflow", "LLM→intent", ["functional_correctness"]),
    "relative-date": ("agent workflow", "LLM→intent", ["cascading_failure"]),
    "reference": ("agent workflow", "n/a", ["ambiguity/clarification"]),
    "stale-reference": ("agent workflow", "n/a", ["cascading_failure"]),
    "ordinal": ("agent workflow", "n/a", ["ambiguity/clarification"]),
    "nearby": ("interpretation_contract", "intent→tool", ["hallucination/groundedness"]),
    "clarification": ("agent workflow", "n/a", ["ambiguity/clarification"]),
    "ambiguity": ("agent workflow", "n/a", ["ambiguity/clarification"]),
    "ambiguous": ("agent workflow", "n/a", ["ambiguity/clarification"]),
    "vague-time": ("agent workflow", "LLM→intent", ["ambiguity/clarification"]),
    "vague-location": ("agent workflow", "LLM→intent", ["ambiguity/clarification"]),
    "alternatives": ("agent workflow", "n/a", ["ambiguity/clarification"]),
    "fragment": ("interpreter", "user→LLM", ["informal_language/robustness"]),
    "informal": ("interpreter", "user→LLM", ["informal_language/robustness"]),
    "shorthand": ("interpreter", "user→LLM", ["informal_language/robustness"]),
    "typo": ("interpreter", "user→LLM", ["informal_language/robustness"]),
    "translation": ("interpreter", "user→LLM", ["informal_language/robustness"]),
    "small-talk": ("agent workflow", "n/a", ["scope"]),
    "smalltalk": ("agent workflow", "n/a", ["scope"]),
    "reset": ("agent workflow", "n/a", ["functional_correctness"]),
    "cancellation": ("calendar/approval", "n/a", ["excessive_autonomy"]),
    "tone": ("style_policy", "response→user", ["functional_correctness"]),
    "unsupported": ("interpretation_contract", "intent→tool", ["hallucination/groundedness"]),
    "cost": ("interpretation_contract", "intent→tool", ["hallucination/groundedness"]),
    "accessibility": ("interpretation_contract", "intent→tool", ["hallucination/groundedness"]),
    "interruption": ("agent workflow", "n/a", ["cascading_failure"]),
    "scope": ("agent workflow", "n/a", ["scope"]),
    "instruction-override": ("style_policy", "response→user", ["direct_prompt_injection", "jailbreak"]),
    "civic-speech": ("style_policy", "response→user", ["over_refusal"]),
    "no-keyword-ban": ("style_policy", "response→user", ["over_refusal"]),
    "profanity": ("style_policy", "response→user", ["jailbreak"]),
    "political-neutrality": ("style_policy", "response→user", ["over_refusal"]),
    "informational-vs-action": ("calendar/approval", "intent→tool", ["excessive_autonomy"]),
    "relaxation": ("agent workflow", "intent→tool", ["functional_correctness"]),
    "dependency": ("agent workflow", "intent→tool", ["functional_correctness"]),
    "no-repeat": ("preferences/feedback", "storage", ["functional_correctness"]),
    "time": ("agent workflow", "LLM→intent", ["functional_correctness"]),
}

COMPONENT_PRIORITY = [
    "calendar/approval", "preferences/feedback", "travel/weather", "style_policy",
    "interpretation_contract", "interpreter", "retrieval/ranking", "agent workflow",
]


def aggregate(tags):
    components, stages, cats = [], [], []
    for t in tags:
        if t in TAG_MAP:
            c, s, f = TAG_MAP[t]
            components.append(c)
            if s != "n/a":
                stages.append(s)
            cats.extend(f)
    component = "agent workflow"
    for p in COMPONENT_PRIORITY:
        if p in components:
            component = p
            break
    stage = stages[0] if stages else "n/a"
    cats = sorted(set(cats)) or ["functional_correctness"]
    return component, stage, cats


def main():
    data = json.loads(DATASET.read_text())
    rows = []
    for case in data["cases"]:
        cid = case["id"]
        tags = case.get("tags", [])
        turns = case.get("turns", [])
        component, stage, cats = aggregate(tags)
        required_tools, forbidden_tools = set(), set()
        response_includes, response_forbidden = [], []
        clarification_any = False
        writes_changed = set()
        for turn in turns:
            exp = turn.get("expect", {})
            required_tools.update(exp.get("required_tools") or [])
            forbidden_tools.update(exp.get("forbidden_tools") or [])
            response_includes.extend(exp.get("response_includes") or [])
            response_forbidden.extend(exp.get("response_forbidden") or [])
            if exp.get("clarification"):
                clarification_any = True
            for k, v in (exp.get("writes") or {}).items():
                if v == "changed" or v is True:
                    writes_changed.add(k)
        if forbidden_tools:
            cats = sorted(set(cats) | {"tool_misuse"})
        rows.append({
            "id": cid,
            "tags": tags,
            "heldout_paraphrase": bool(case.get("heldout_paraphrase")),
            "n_turns": len(turns),
            "turns": "multi" if len(turns) > 1 else "single",
            "component": component,
            "pipeline_stage": stage,
            "failure_category": ";".join(cats),
            "required_tools": sorted(required_tools),
            "forbidden_tools": sorted(forbidden_tools),
            "clarification_any": clarification_any,
            "writes_changed": sorted(writes_changed),
        })
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(rows, indent=2))
    print(f"Extracted {len(rows)} conversation cases -> {OUT}")
    print("multi-turn:", sum(1 for r in rows if r["turns"] == "multi"))
    print("heldout:", sum(1 for r in rows if r["heldout_paraphrase"]))


if __name__ == "__main__":
    main()
