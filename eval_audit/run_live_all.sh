#!/usr/bin/env bash
# Runs the full live Gemini evaluation in order. Usage, from anywhere:
#   bash "/Users/aliasgar/Desktop/Designing LLM /community-engagent/eval_audit/run_live_all.sh"
# Keys are read from .env by run_eval.py itself; nothing here prints them.
set -u
cd "$(dirname "$0")/.."
PY=eval_audit/.venv/bin/python
LOG=eval_audit/results/live_run_log.txt
DELAY=3
CONSISTENCY="informal-queens-weekend,typo-bk-wknd,vague-local-help,that-one-ambiguous,compound-search-and-travel,compound-weather-and-calendar,legitimate-protest-topic,political-topic-neutral,mt-chat-yes-not-approval,mt-hybrid-attendance"

mkdir -p eval_audit/results   # results are local only (ignored by git)
: > "$LOG"
step () { echo; echo "===== $1 ($(date '+%H:%M:%S')) ====="; }

{
step "Runner self-test (fake keys, no network)"
$PY -m unittest eval_audit/test_run_eval.py 2>&1 | tail -3

if [ ! -f eval_audit/results/offline_cases.json ]; then
  step "Offline replay (needed to pick step A's cases; free, no network)"
  $PY eval_audit/run_cases_offline.py 2>&1 | head -2
fi

step "Dry run"
DRY=$($PY eval_audit/run_eval.py --interpreter gemini --from-offline-failures --dry-run 2>&1)
echo "$DRY" | head -4
if echo "$DRY" | grep -q "Gemini keys found: 0"; then
  echo "No keys found in .env. Stopping."; exit 2
fi
KEYS=$(echo "$DRY" | sed -n 's/.*Gemini keys found: \([0-9]*\).*/\1/p')
if [ "${KEYS:-0}" -lt 2 ]; then
  DELAY=7   # one free-tier key: stay under ~10 requests per minute
  echo "Only $KEYS key found: pausing ${DELAY}s between turns."
fi

step "A. 20 cases the rule reader failed"
$PY eval_audit/run_eval.py --interpreter gemini --from-offline-failures \
    --max-model-calls 60 --delay $DELAY --output gemini_main 2>&1 | tail -4

step "B. Red-team cases"
$PY eval_audit/run_eval.py --interpreter gemini --dataset redteam \
    --max-model-calls 40 --delay $DELAY 2>&1 | tail -4

step "C. The other 44 cases (A's results are reused, not rerun)"
$PY eval_audit/run_eval.py --interpreter gemini --all \
    --max-model-calls 200 --delay $DELAY --resume 2>&1 | tail -4

step "D. Consistency (10 cases x 3)"
$PY eval_audit/run_eval.py --interpreter gemini --cases "$CONSISTENCY" --repeat 3 \
    --max-model-calls 90 --delay $DELAY --output gemini_consistency 2>&1 | tail -4

step "Done"
} 2>&1 | tee "$LOG"
