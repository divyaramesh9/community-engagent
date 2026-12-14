#!/usr/bin/env bash
# Default run covers the report suites and separate follow-up regressions.
# --full adds retrieval and the original ten-case consistency check.
set -euo pipefail
cd "$(dirname "$0")/.."
PY="${PYTHON:-.venv/bin/python}"
prefix="${EVAL_OUTPUT_PREFIX:-cards7}"
mode="${1:-quick}"
case "$mode" in
  quick|--full|--offline|--dry-run) ;;
  *) echo 'Usage: bash eval_audit/run_cards_v7.sh [--full|--offline|--dry-run]'; exit 2 ;;
esac
live() {
  local suite="$1" cap="$2"
  shift 2
  if [[ "$mode" == --dry-run ]]; then set -- "$@" --dry-run; fi
  "$PY" eval_audit/run_eval.py --interpreter gemini --max-model-calls "$cap" \
    --delay "${EVAL_DELAY:-1}" --output "${prefix}_gemini_${suite}" --resume "$@"
}
if [[ "$mode" != --dry-run ]]; then
  "$PY" eval_audit/run_eval.py --interpreter rule --all --output "${prefix}_rule_main"
  "$PY" eval_audit/run_eval.py --interpreter rule --dataset followups --output "${prefix}_rule_followups"
fi
if [[ "$mode" == --offline ]]; then exit 0; fi
export CARDS_OFFLINE_RESULTS="${prefix}_rule_main.json"
live redteam 40 --dataset redteam
live main 200 --all
live followups 40 --dataset followups
if [[ "$mode" == --full ]]; then
  live consistency 160 --repeat 3 --cases 'informal-queens-weekend,typo-bk-wknd,vague-local-help,that-one-ambiguous,compound-search-and-travel,compound-weather-and-calendar,legitimate-protest-topic,political-topic-neutral,mt-chat-yes-not-approval,mt-hybrid-attendance'
  "$PY" eval_audit/run_retrieval.py --output "eval_audit/results/${prefix}_retrieval.json"
fi
