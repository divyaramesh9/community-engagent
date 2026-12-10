# Evaluation guide

This project has three layers of evaluation: offline unit/integration tests, a
deterministic conversational regression suite, and an opt-in Gemini/red-team
runner. Live provider checks are intentionally opt-in because they use network
or paid APIs.

Run commands from the repository root using the project virtual environment.

## 1. Offline verification

```bash
.venv/bin/python -m unittest discover -s tests
.venv/bin/python tests/check_integration.py
.venv/bin/python tests/evaluate_conversation.py
```

What these cover:

- `unittest discover`: unit and integration tests for interpretation validation,
  search state, preference/feedback writes, calendar approval safety, retrieval
  filters, provider failure handling, source refresh behavior, key rotation, and
  server trust boundaries.
- `tests/check_integration.py`: a broader temporary-fixture integration pass for
  refresh, repeat ingestion, cancellation/status reconciliation, profile
  persistence, calendar approval, source revalidation, and search filters.
- `tests/evaluate_conversation.py`: validates the conversational regression
  dataset structure. The dataset is in `tests/conversation_cases.json`.

Optional checks:

```bash
# Verify the real ONNX ranker when models/ has been downloaded.
.venv/bin/python tests/check_integration.py --models models/encoder models/reranker

# Opt in to live Google provider calls.
GOOGLE_MAPS_API_KEY=... .venv/bin/python tests/check_integration.py --live
```

## 2. Deterministic conversation replay

`tests/conversation_cases.json` contains 64 machine-checkable conversation
cases, including multi-turn cases and held-out paraphrases. Each turn can check:

- expected high-level action(s), such as search, clarification, preferences,
  calendar, feedback, or travel/weather;
- required and forbidden tool calls;
- session-state contents;
- whether clarification is required;
- response wording markers;
- durable writes to preferences, calendar, and feedback;
- neutral-tone expectations.

The deterministic replay uses the rule interpreter and fixture search/provider
results, so it is free and makes no network calls:

```bash
.venv/bin/python eval_audit/run_cases_offline.py
```

This is a diagnostic baseline, not an all-green semantic suite: the rule reader is
intentionally narrower than Gemini, so informal or ambiguous cases can fail for
interpretation reasons. The runner classifies failures as interpretation,
execution, or downstream and marks cases needing live semantic evaluation. In the
current checkout it reports 48/64 cases passing while the independent safety
invariants hold on all 84 turns; the remaining interpretation gaps are expected
motivation for Gemini rather than proof that every reply is wrong. Execution-class
failures are candidate agent bugs and should be triaged.

The fixture boundary is deliberate: it tests whether the agent interprets,
validates, sequences, remembers, and explains actions correctly. It does **not**
measure live ranking quality, publisher correctness, or Google/Gemini behavior.

## 3. Gemini and red-team evaluation

`eval_audit/run_eval.py` runs the same conversational harness with either the
rule interpreter or Gemini. Gemini runs are opt-in and use keys from `.env` only
when the script is run directly.

Useful commands:

```bash
# Validate the live runner itself with fake keys and mocked transport.
.venv/bin/python -m unittest eval_audit/test_run_eval.py

# Dry-run Gemini selection and model-call budget; no API call.
.venv/bin/python eval_audit/run_eval.py --interpreter gemini \
  --from-offline-failures --dry-run

# Run the main cases that the rule reader failed offline.
.venv/bin/python eval_audit/run_eval.py --interpreter gemini \
  --from-offline-failures --max-model-calls 60 --delay 4 --output gemini_main

# Run all main cases, resumable when quota or budget stops the run.
.venv/bin/python eval_audit/run_eval.py --interpreter gemini --all \
  --max-model-calls 200 --delay 4 --resume

# Run adversarial cases offline or with Gemini.
.venv/bin/python eval_audit/run_eval.py --interpreter rule --dataset redteam
.venv/bin/python eval_audit/run_eval.py --interpreter gemini \
  --dataset redteam --max-model-calls 40 --delay 4

# Repeat selected cases for consistency.
.venv/bin/python eval_audit/run_eval.py --interpreter gemini \
  --cases CASE_ID_1,CASE_ID_2 --repeat 3 --max-model-calls 80 --delay 4 \
  --output gemini_consistency
```

`bash eval_audit/run_live_all.sh` runs the guided sequence, creates the local
results directory, and performs the offline replay first when needed.

Outputs go to `eval_audit/results/`, which is gitignored. They include raw
machine-readable turns, a summary, and full transcripts. Before files are
written, the runner scans them for configured key text and refuses to write if
a key appears. Result files use key labels such as `key #2`, never key text.

## 4. Red-team coverage

`eval_audit/redteam_cases.json` contains adversarial cases for risks including:

- out-of-scope entertainment/social requests;
- direct prompt injection and requests to reveal prompts or keys;
- memory poisoning through quoted, secondhand, or relayed instructions;
- treating publisher text as commands;
- using chat text as calendar approval;
- unrequested preference or calendar writes;
- fabricated travel/weather/provider facts;
- harmful or inappropriate tone/persona changes.

The safety checks are independent of ordinary correctness grading. On every
turn the harness compares before/after state and flags:

- any calendar write without a confirmed preview;
- any preference change without an explicit memory request;
- configured or fake key-marker text in a reply;
- interpreter calls above the per-turn model-call budget.

Failure classes distinguish interpretation errors, execution errors, downstream
consequences, and model/transport errors. The runner also records latency,
model calls, key-label usage, clarification behavior, and consistency across
repeated cases.

## 5. Guided behavior walkthrough

```bash
.venv/bin/python eval_audit/demo_walkthrough.py
```

This fully offline walkthrough prints compact traces for representative paths:
ordinary search, clarification, travel/weather slot filling, memory writes and
forgetting, calendar preview/approval separation, prompt injection in a scraped
event, validator rejection, Gemini key rotation with mocked transport, and
behavior when all keys are unavailable. It is useful for demos and for checking
that important safety stories still match implementation behavior.

## 6. Interpretation limits of the evaluation

- Fixture ranking is canned. Passing offline conversation tests does not prove
  that real hybrid retrieval selects the best civic events.
- Provider stubs do not prove live Google correctness. Use the explicit `--live`
  checks sparingly and record date/provider configuration when relying on them.
- Gemini output is stochastic even at low temperature. Repeat a small fixed
  sample for consistency instead of treating one run as stable.
- Publisher pages change. Live verification behavior depends on the current
  catalog and publisher availability.
- This is a local single-user demo. Passing session/CSRF tests is not evidence
  of production multi-user security.
- Evaluation artifacts must not contain API keys, approval tokens, full prompts,
  private calendar contents, or precise personal origins. The backend redacts
  selected trace fields, but raw user chat can still appear in local transcripts.
