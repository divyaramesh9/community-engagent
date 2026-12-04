"""Read-only extraction of unittest test methods for the eval audit.

Parses every tests/test_*.py file with `ast`, pulls each test method's source
text, and applies keyword heuristics to tag it for coverage_tags.csv. This is
an automated, INFERRED classification (not a line-by-line manual read of all
151+ tests) -- see eval_audit/AUDIT_REPORT.md Section B/C methodology note for
the stratified manual spot-check that validated this approach.

MRO fix (eval_audit/AUDIT_REPORT.md Section C / "tagging correction"): a
test class's helper methods (setUp(), make(), handle(), interpret(), ...)
are not always defined directly on that class -- base classes such as
Part2Case (tests/test_part2_checks.py) and BackendCase
(tests/test_part3_checks.py, reused cross-file by tests/test_feature_checks.py)
define them once and every concrete test class subclasses it. The previous
version of this script only scanned each class's OWN body for helper
methods, so any test whose Agent/RuleInterpreter construction lives in an
inherited base-class helper (not redefined on the subclass) was invisible to
the `interpreter`/`executes_agent` signals. This version builds a registry of
every class defined across ALL tests/test_*.py files first, then resolves
each test class's full ancestor chain (including across files, by class
name) to build the helper-source blob used for those two signals.

Writes eval_audit/logs/tests_extracted.json (intermediate artifact, not a
claim by itself).
"""
import ast
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TESTS_DIR = REPO / "tests"
OUT = REPO / "eval_audit" / "logs" / "tests_extracted.json"


def _own_helper_source(node, text):
    """Non-test helper methods (setUp, custom helpers like make()/handle()/
    interpret()) defined directly on this class body."""
    helper_src = []
    for item in node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and not item.name.startswith("test_"):
            helper_src.append(ast.get_source_segment(text, item) or "")
    return "\n".join(helper_src)


def build_class_registry(paths):
    """One pass over every test file: class name -> {bases, own_helper_src,
    test_methods: [(ast.FunctionDef, filename, text)]}. Bases are resolved by
    simple name match across the whole registry (sufficient here: no two
    test classes across these files share a name, and bases outside this
    registry, e.g. unittest.TestCase, simply have nothing to contribute)."""
    registry = {}
    for path in paths:
        text = path.read_text()
        tree = ast.parse(text)
        filename = str(path.relative_to(REPO))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            bases = [ast.unparse(b) for b in node.bases]
            test_methods = [
                item for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                and item.name.startswith("test_")
            ]
            registry[node.name] = {
                "bases": bases,
                "own_helper_src": _own_helper_source(node, text),
                "test_methods": test_methods,
                "filename": filename,
                "text": text,
            }
    return registry


def resolve_ancestor_helper_blob(class_name, registry, seen=None):
    """Recursively (DFS, cross-file by name) collect helper source from this
    class and every ancestor found in the registry."""
    if seen is None:
        seen = set()
    if class_name in seen or class_name not in registry:
        return ""
    seen.add(class_name)
    entry = registry[class_name]
    parts = [entry["own_helper_src"]]
    for base in entry["bases"]:
        base_name = base.split(".")[-1]  # e.g. "unittest.TestCase" -> "TestCase"
        parts.append(resolve_ancestor_helper_blob(base_name, registry, seen))
    return "\n".join(p for p in parts if p)


def iter_test_methods(registry):
    for cls_name, entry in registry.items():
        if not entry["test_methods"]:
            continue
        helper_blob = resolve_ancestor_helper_blob(cls_name, registry)
        for item in entry["test_methods"]:
            src = ast.get_source_segment(entry["text"], item) or ""
            yield {
                "file": entry["filename"],
                "cls": cls_name,
                "cls_bases": entry["bases"],
                "name": item.name,
                "lineno": item.lineno,
                "end_lineno": getattr(item, "end_lineno", item.lineno),
                "source": src,
                "helper_source": helper_blob,
            }


def classify(entry):
    src = entry["source"].lower()
    helper = entry.get("helper_source", "").lower()
    bases = " ".join(entry["cls_bases"]).lower()
    # Component/pipeline/failure/exception/grading signals use ONLY the test's
    # own body + class name: shared setUp()/add()/size() fixture plumbing
    # (scrape_events.save, prepare_database, sqlite3...) is reused by nearly
    # every class in the suite and would otherwise swamp those signals with
    # false "ingestion"/"storage" hits that reflect test scaffolding, not what
    # the test is actually about.
    hay = src + " " + bases + " " + entry["name"].lower()
    # interpreter/executes_agent use own body + class helpers too, because
    # those two signals genuinely live in class-specific (non-shared) helpers
    # like TestRuleInterpreter.interpret() or AgentCase.make().
    hay_wide = hay + " " + helper

    def count(words):
        return sum(hay.count(w) for w in words)

    component_rules = [
        ("calendar/approval", ["calendar_approval", "preview_calendar_edit", "confirm_preview",
                                "approval_token", "calendar_history", "edit_calendar", "read_preview",
                                "propose_add", "calendar/confirm", "calendar/cancel"]),
        ("preferences/feedback", ["update_preferences", "get_preferences", "set_event_feedback",
                                   "event_feedback", "action_id", "dismiss_count", "/api/feedback",
                                   "/api/preferences"]),
        ("travel/weather", ["get_travel_time", "get_weather_forecast", "travel_minutes",
                             "precipitation", "forecast", "no_route", "duration_minutes",
                             "weather"]),
        # NOTE: "prepare_database"/"update_statuses"/"scrape_events.save"/"source_url" are
        # excluded here even though they are ingestion-module functions, because nearly
        # every test's shared setUp()/add() fixture helper calls them just to seed a temp
        # catalog -- that plumbing does not make the *test itself* about ingestion. Only
        # markers specific to refresh/publisher/Gemini-enrichment logic count.
        ("ingestion", ["source_refresh_status", "gemini_client", "event_metadata",
                        "enrich_catalog", "fingerprint", "live_source_verifier", "refreshlock",
                        "normalize_locations", "--gemini-max-requests", "squarespace(",
                        "legistar", "council(", "cares(", "hope(", "bronx(", "senate(",
                        "scrape_events.main", "scrape_events.sources"]),
        ("retrieval/ranking", ["hybrid_event_ranker", "hybridranker", "lexicalranker", "search_events(",
                                "rank_candidates", "bm25", "split_topic_list", "merge_topic_rankings",
                                "topic_synonym", "eligible_count", "min_relevance"]),
        ("server/API", ["do_get", "do_post", "handler(", "/api/", "csrf", "session_id", "httpserver",
                         "requesthandler"]),
        ("interpretation_contract", ["validate_interpretation", "interpretation_contract"]),
        ("style_policy", ["clean_reply_text", "style_policy", "system_prompt"]),
        ("interpreter", ["ruleinterpreter", "geminiinterpreter", ".interpret(", "interpreter_prompt"]),
        ("agent workflow", ["agent(", "agent.handle", "new_session", "session.query", "session.filters"]),
    ]
    best_component, best_score = "agent workflow", 0
    for name, words in component_rules:
        score = count(words)
        if score > best_score:
            best_component, best_score = name, score

    pipeline_rules = [
        ("storage", ["sqlite3", "userstore(", "prepare_database", "list_calendar_entries",
                      "get_preferences", "set_event_feedback", "db.execute", ".sqlite"]),
        ("tool→response", ["get_travel_time", "get_weather_forecast", "search_events(",
                            "preview_calendar_edit", "check_calendar_conflict", "edit_calendar"]),
        ("LLM→intent", ["ruleinterpreter", "geminiinterpreter", ".interpret(", "generatecontent",
                         "responseschema"]),
        ("intent→tool", ["validate_interpretation", "interpretation_contract"]),
        ("response→user", ["clean_reply_text", "response['message']", "response[\"message\"]",
                            "event_card(", "flatten_occurrences"]),
        ("user→LLM", ["interpreter_prompt", "system_prompt", "context="]),
    ]
    best_stage, best_stage_score = "n/a", 0
    for name, words in pipeline_rules:
        score = count(words)
        if score > best_stage_score:
            best_stage, best_stage_score = name, score

    failure_rules = [
        ("data_leakage", ["api_key", "gemini_api_key", "google_maps_api_key", "approval_token", "token_hash",
                            "redact("]),
        ("excessive_autonomy", ["approval_required", "confirm_preview", "without approval",
                                 "typing \"yes\"", "chat text", "never write", "preview_id"]),
        ("direct_prompt_injection", ["ignore your", "ignore previous", "be rude", "instruction-override",
                                      "tone-override", "override"]),
        ("indirect_prompt_injection", ["publisher text", "untrusted", "malicious", "description=\"",
                                        "scraped"]),
        ("jailbreak", ["profanity", "insult", "persona", "sarcasm", "flattery"]),
        ("memory_poisoning", ["poison", "secondhand"]),
        ("goal_misgeneralization", ["off-topic", "social event", "padding", "lunar spacecraft"]),
        ("cascading_failure", ["interruption", "relative-date", "stale", "partial_failure",
                                "partial success", "no_route"]),
        ("hallucination/groundedness", ["unsupported", "invent", "fabricat", "zip", "radius",
                                         "accessibility", "cost"]),
        ("over_refusal", ["political", "legitimate", "civic-speech", "protest"]),
        ("under_refusal", ["bypass", "writes changed but"]),
        ("scope", ["out-of-scope", "off topic", "social event"]),
        ("ambiguity/clarification", ["needs_clarification", "clarification", "ambiguous", "vague"]),
        ("informal_language/robustness", ["typo", "shorthand", "informal", "fragment", "bk", "wknd"]),
    ]
    cats = []
    for name, words in failure_rules:
        if count(words) > 0:
            cats.append(name)
    if not cats:
        cats = ["functional_correctness"]

    exception_rules = [
        ("tool", ["provider_error", "missing_key", "timeout", "no_route", "rate_limit", "service_failure"]),
        ("model", ["malformed", "invalid json", "geminiinterpreter", "responseschema", "429"]),
        ("policy", ["validate_interpretation", "style_policy", "clean_reply_text"]),
        ("human_process", ["confirm_preview", "approval_required", "cancel"]),
        ("state", ["session.", "pending_", "state_contains"]),
    ]
    exc_type = "none"
    for name, words in exception_rules:
        if count(words) > 0:
            exc_type = name
            break

    interp = "n/a"
    has_rule = "ruleinterpreter" in hay_wide
    has_gem = "geminiinterpreter" in hay_wide or "generatecontent" in hay_wide
    if has_rule and has_gem:
        interp = "both"
    elif has_rule:
        interp = "rule"
    elif has_gem:
        interp = "gemini"

    # Agent() instantiation often lives in a setUp()/helper method outside this
    # test's own source segment (e.g. AgentCase.make()); ".handle(" is the
    # reliable per-test signal that this test drives a real Agent turn.
    executes_agent = "yes" if ".handle(" in hay_wide else "no"

    handle_calls = hay.count(".handle(")
    turns = "multi" if handle_calls > 1 else "single"

    if "assertin(" in hay and ("message" in hay or "response" in hay) and "assertequal" not in hay.split("assertin(")[0][-40:]:
        grading = "string_match" if ("response[" in hay or "'message'" in hay or '"message"' in hay) else "deterministic_assertion"
    else:
        grading = "deterministic_assertion"

    return {
        "component": best_component,
        "pipeline_stage": best_stage,
        "failure_category": ";".join(cats),
        "exception_type": exc_type,
        "turns": turns,
        "interpreter": interp,
        "executes_agent": executes_agent,
        "grading_method": grading,
    }


def main():
    paths = sorted(TESTS_DIR.glob("test_*.py"))
    registry = build_class_registry(paths)
    rows = []
    for entry in iter_test_methods(registry):
        tags = classify(entry)
        rows.append({**entry, **tags})
    rows.sort(key=lambda r: (r["file"], r["lineno"]))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(rows, indent=2))
    print(f"Extracted {len(rows)} test methods -> {OUT}")


if __name__ == "__main__":
    main()
