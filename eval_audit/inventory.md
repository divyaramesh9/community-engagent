# Repository inventory (Phase 1)

Scope: `/Users/aliasgar/Desktop/Designing LLM /community-engagent`. All findings below are
**VERIFIED** by direct file reads and the commands in [`AUDIT_REPORT.md`](AUDIT_REPORT.md)
Section A unless marked INFERRED.

## Docs read

- [`README.md`](../README.md) — run commands, preference schema, calendar approval boundary,
  travel/weather contract, conversation regression dataset description, catalog refresh.
- [`person1_handoff_notes.md`](../person1_handoff_notes.md) — data/search/calendar/travel
  module map, ranking algorithm, database schema, publisher sources, known limitations,
  evaluation handoff for Person 4 (this role).
- [`part3_handoff.md`](../part3_handoff.md) — full HTTP API contract, response shapes,
  security rules for the frontend, state model.
- [`requirements.txt`](../requirements.txt) — `lxml`, `python-dateutil`, `numpy`,
  `onnxruntime`, `tokenizers`. No `pytest`, no `coverage` (installed separately for this audit).

## `code/` modules (one line each)

| Module | Purpose |
|---|---|
| `agent.py` | Central conversational orchestrator (`Agent`, `Session`, `MAX_MODEL_CALLS=2`); dispatches validated intents to tools. |
| `agent_calendar.py` | `CalendarWorkflow` mixin: add/edit/remove/busy, preview creation, undo proposal construction. |
| `agent_preferences.py` | `PreferenceFeedbackWorkflow` mixin: explicit-memory gating for saved preferences, like/dismiss routing. |
| `agent_travel_weather.py` | `TravelWeatherWorkflow` mixin: occurrence resolution, standalone travel/weather follow-ups. |
| `calendar_approval.py` | Backend-only preview/confirm/token lifecycle; never exposed to the model. |
| `conversation_terms.py` | Shared enums: boroughs, preference keys, transport normalization. |
| `conversation_text.py` | Deterministic NL backstops (borough/citywide/reference resolution) that bypass the model. |
| `debug_interpreter.py` | Dev CLI to inspect raw Gemini responses. Not part of the test suite (0% coverage by design). |
| `download_models.py` | One-shot ONNX model downloader. Not part of the test suite (0% coverage by design). |
| `event_metadata.py` | Gemini catalog-enrichment orchestration (`enrich_catalog`, fingerprint cache). |
| `event_retrieval.py` | SQLite retrieval pipeline: filters, lexical ranker, multi-topic OR/RRF, synonyms. |
| `gemini_client.py` | Shared Gemini HTTP client, publisher-detail fetch, evidence validation. |
| `gemini_interpreter.py` | `GeminiInterpreter`: structured-intent JSON call to Gemini. |
| `gemini_label_pilot.py` | Optional CSV review script for Gemini metadata quality. Not part of the test suite. |
| `hybrid_event_ranker.py` | ONNX MiniLM + BM25 fusion + cross-encoder reranker. |
| `interpretation_contract.py` | `validate_interpretation()` — the trusted boundary between LLM output and backend state/tools. |
| `interpreter.py` | `default_interpreter()` facade: Gemini if key present, else `RuleInterpreter`. |
| `interpreter_prompt.txt` | System prompt text (not Python; included for completeness). |
| `make_fixture_catalog.py` | Synthetic catalog generator for offline/dev use. Not part of the test suite. |
| `make_subway_stations.py` | Regenerates `subway_stations.json` from data.ny.gov. Not part of the test suite. |
| `response_formatting.py` | Event-card construction, redaction (`_redact_secret_text`, `_redact_trace_data`), diagnostics shaping. |
| `rule_interpreter.py` | Offline regex/shorthand fallback interpreter. |
| `scrape_events.py` | Main ETL: 11 publisher parsers, DB migration, refresh lock, freshness tracking. |
| `server.py` | stdlib `ThreadingHTTPServer`; all `/api/*` endpoints; session/CSRF. |
| `style_policy.py` | `STYLE_POLICY` constant + `clean_reply_text()` deterministic tone sanitizer. |
| `subway_stations.py` / `.json` | 445 NYC subway station picker data for the `origin` preference. |
| `tools.py` | Agent-facing tool surface: `EventSearchTools`, `CalendarTools`, Google travel/weather HTTP calls. |
| `user_db.py` | `UserStore`: preferences, feedback, calendar entries (SQLite). |

## `tests/` files (VERIFIED method counts via `ast`, see `eval_audit/scripts/extract_tests.py`)

| File | `test_*` methods | Notes |
|---|---:|---|
| `test_agent_checks.py` | 40 | Agent + `RuleInterpreter`, diagnostics, relaxation, safety, interruptions. |
| `test_part2_checks.py` | 30 | Preferences, feedback, calendar proposals, CSRF/session boundary (`TestTrustedServerBoundary`). |
| `test_part3_checks.py` | 22 | Backend integration, conversational flows, refresh/freshness. |
| `test_unit_checks.py` | 36 | Calendar approval, Gemini cache, scraper parsers, tool edge cases (single `Regression` class). |
| `test_feature_checks.py` | 18 | Subway stations, topic OR/RRF, synonyms, undo, earlier-reference memory. |
| `test_conversation_eval.py` | 5 | Dataset schema validation, style-policy/prompt invariants, one scripted harness run. |
| **Total** | **151** | README claims "124 tests, OK" (`README.md`); actual is 151 — see Section B. |

Other files: `check_integration.py` (standalone script, not `test_*.py`), `evaluate_conversation.py`
(eval runner), `conversation_cases.json` (64-case dataset), `__init__.py` (empty).

## Test runner

- **unittest only.** Every file subclasses `unittest.TestCase`; no `pytest`, no `conftest.py`
  (confirmed: no file named `conftest.py` anywhere in the repo).
- Discovery: `python -m unittest discover -s tests` (default pattern `test*.py`, picks up all 6 files).
- `tests/check_integration.py` and `tests/evaluate_conversation.py` are run directly as scripts,
  not via `unittest discover`.

## Exact commands used for Phase 2 (all offline, no network beyond pip)

```bash
python3 -m venv eval_audit/.venv
eval_audit/.venv/bin/python -m pip install -r requirements.txt
eval_audit/.venv/bin/python -m pip install coverage
eval_audit/.venv/bin/python code/make_fixture_catalog.py          # creates data/events.sqlite
eval_audit/.venv/bin/python -m unittest discover -s tests -v
eval_audit/.venv/bin/python tests/check_integration.py
eval_audit/.venv/bin/python tests/evaluate_conversation.py
eval_audit/.venv/bin/python -m coverage run --source=code -m unittest discover -s tests
eval_audit/.venv/bin/python -m coverage run --source=code -a tests/check_integration.py
eval_audit/.venv/bin/python -m coverage run --source=code -a tests/evaluate_conversation.py
eval_audit/.venv/bin/python -m coverage report -m
```

### Note on `data/events.sqlite` location (ground-rule disclosure)

`event_retrieval.DB_PATH` and `user_db.DB_PATH` are hardcoded to
`<repo_root>/data/events.sqlite` / `data/users.sqlite` (not configurable via env var for the
fixture generator), and `tests/check_integration.py:45-46` directly asserts
`scrape_events.DB == DB_PATH == repo_dir / "data" / "events.sqlite"`. Making those paths
land under `eval_audit/` would have required *editing* `make_fixture_catalog.py` or
`check_integration.py`, which the ground rules forbid. `data/` did not exist before this audit
(verified: `ls data` failed prior to running `make_fixture_catalog.py`) and is already covered
by the repo's own `.gitignore` (`*.sqlite`, `*.sqlite-*`). It is a new runtime artifact, not a
modification of an existing file, and is disclosed here rather than hidden. The venv itself
(`eval_audit/.venv`) and every generated log/CSV/report live under `eval_audit/` as required.
No source, test, or data file was modified. Nothing was committed or pushed.
