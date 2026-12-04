# Running the agent evaluation

All commands run from the repo root with the project venv
(`eval_audit/.venv/bin/python`, written as `python` below).

## 0. One-time setup

1. Each teammate adds their Gemini key to `.env` (already gitignored):

   ```
   GEMINI_API_KEY_1=...
   GEMINI_API_KEY_2=...
   GEMINI_API_KEY_3=...
   GEMINI_API_KEY_4=...
   ```

   Keys from separate Google Cloud projects add capacity; keys in the same
   project share one quota. Never paste keys into chat, issues or commits.

2. Check the runner itself (no network, fake keys):

   ```
   python -m unittest eval_audit/test_run_eval.py
   ```

## 1. Dry run (no API calls)

```
python eval_audit/run_eval.py --interpreter gemini --from-offline-failures --dry-run
```

It should print `Gemini keys found: 4 (key #1, …, key #4)` and the case list.

## 2. Live runs, in this order

`bash eval_audit/run_live_all.sh` runs all four steps below in order.

| Step | Command | Turns | Worst-case model calls |
|---|---|---:|---:|
| A. The 20 cases the rule reader failed | `python eval_audit/run_eval.py --interpreter gemini --from-offline-failures --max-model-calls 60 --delay 4 --output gemini_main` | 27 | 54 |
| B. Red-team cases | `python eval_audit/run_eval.py --interpreter gemini --dataset redteam --max-model-calls 40 --delay 4` | 16 | 32 |
| C. All 64 cases (headline number; reuses A's results) | `python eval_audit/run_eval.py --interpreter gemini --all --max-model-calls 200 --delay 4 --resume` | 84 | 168 |
| D. Consistency (pick ~10 cases) | `python eval_audit/run_eval.py --interpreter gemini --cases ID1,ID2,... --repeat 3 --max-model-calls 80 --delay 4 --output gemini_consistency` | ~14 x 3 | ~84 |

In the simulated run, real usage was about 1 model call per turn, and some turns
use none, so expect roughly half the worst case. `--delay 4` keeps a run under
about 15 requests per minute in total; check each key's limits in AI Studio.

## 3. If a run stops

- `Stopping early: no Gemini key available` means every key was rate-limited or
  rejected. Wait, then rerun the same command with `--resume`. Finished cases are
  kept.
- `Stopping early: model-call cap reached` means the cap was hit. Raise
  `--max-model-calls` and rerun with `--resume`.

## 4. Outputs (`eval_audit/results/`)

| File | Use |
|---|---|
| `<name>.json` | Every turn: reply, tools, model calls, key label, failures, safety check |
| `<name>_summary.md` | Headline table, offline-vs-live comparison, failing cases with replies |
| `<name>_transcripts.md` | Full conversations: pick the 3 design-doc transcripts here |

Failure classes: INTERPRETATION (the reader misread the message), EXECUTION
(understood but handled wrongly), DOWNSTREAM (knock-on of an earlier failure in
the same turn), MODEL_ERROR (malformed output, timeout or provider error; the
run continues).

## Offline equivalents (free)

```
python eval_audit/run_cases_offline.py                      # main suite, rule reader
python eval_audit/run_eval.py --interpreter rule --dataset redteam
python eval_audit/demo_walkthrough.py                       # guided tour of the agent
```
