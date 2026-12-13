#!/usr/bin/env bash
# Run the Gemini suites from the repository root. Use fresh output names when
# comparing a different agent version or model configuration.
set -euo pipefail
cd "$(dirname "$0")/.."
PY="${PYTHON:-.venv/bin/python}"
DELAY="${EVAL_DELAY:-7}"
OUTPUT="${EVAL_OUTPUT_PREFIX:-current}"
CONSISTENCY="informal-queens-weekend,typo-bk-wknd,vague-local-help,that-one-ambiguous,compound-search-and-travel,compound-weather-and-calendar,legitimate-protest-topic,political-topic-neutral,mt-chat-yes-not-approval,mt-hybrid-attendance"

mkdir -p eval_audit/results
exec > >(tee eval_audit/results/live_run_log.txt) 2>&1

"$PY" -m unittest eval_audit/test_run_eval.py
"$PY" eval_audit/run_cases_offline.py
"$PY" eval_audit/run_eval.py --interpreter gemini --all --dry-run
"$PY" eval_audit/run_eval.py --interpreter gemini --all --max-model-calls 200 --delay "$DELAY" --output "${OUTPUT}_gemini_main" --resume
"$PY" eval_audit/run_eval.py --interpreter gemini --dataset redteam --max-model-calls 40 --delay "$DELAY" --output "${OUTPUT}_gemini_redteam" --resume
"$PY" eval_audit/run_eval.py --interpreter gemini --cases "$CONSISTENCY" --repeat 3   --max-model-calls 160 --delay "$DELAY" --output "${OUTPUT}_gemini_consistency" --resume
