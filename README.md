# NYC Community EngAgent

A local, single-user web app for finding civic and community-engagement events
across New York City's five boroughs. It combines a scraped public-event catalog,
a conversational agent, saved preferences, feedback, a private local calendar,
and optional travel/weather integration.

This is a COMS 4995 course demo, not a production multi-user service.

## What the app currently does

- **Collects events** from NYC Council, community boards, New York Cares, Hope
  for New York, Brooklyn Public Library, Bronx River Alliance, Forest Park
  Trust, Hands Off NYC, Riders Alliance, and the NYS Senate. Listings are stored
  in `data/events.sqlite` with per-source refresh status.
- **Searches and ranks events** with a hybrid lexical/neural ONNX ranker when
  the local models are present, or a lexical fallback otherwise. Supported
  constraints include topic, date/time, borough, location text, online/in-person/
  hybrid attendance, indoor/outdoor setting, travel time, precipitation, and
  calendar-conflict avoidance. Day/time constraints are applied per occurrence
  (`code/day_times.py`), so filters such as "Saturday morning" or "after 6pm"
  show only the matching rows of a recurring event rather than the whole card.
- **Chats in multiple independent threads.** Each chat keeps its own search
  state, displayed-result references, pending clarifications, and calendar
  previews. The agent can refine searches, answer follow-ups about displayed
  cards (location, duration, day/time options) directly, handle bounded
  compound requests, reset conversational state, and ask needed clarifying
  questions. Ambiguous references offer explicit choices scoped to the
  relevant card.
- **Personalizes results.** Users can save interests, borough preference or
  strict borough requirement, availability, attendance mode, origin, transport
  mode, maximum travel time, and calendar-conflict avoidance. The travel origin
  can be picked from an MTA-derived subway-station dropdown
  (`code/subway_stations.py`, `code/subway_stations.json`) or entered as free
  text, which is normalized to a canonical waypoint before routing.
  Likes/dismissals are persisted; dismissals hide events from future results
  and Today's picks.
- **Provides Today's picks** from the saved profile outside any one chat.
- **Maintains a private local calendar** in `data/users.sqlite`. Adds, edits,
  removals, manual busy periods, and undo are conversational, but every write
  stops at an exact preview and must be committed through the Confirm control.
  Typing “yes” in chat is not approval.
- **Answers occurrence-specific travel and weather questions** when
  `GOOGLE_MAPS_API_KEY` is configured. Travel supports car, public transit,
  walking, and biking; weather is for the event's start hour. Missing routes,
  missing keys, provider errors, online events, and unknown locations are
  reported explicitly rather than fabricated.
- **Shows local event images when available:** scraper-downloaded event photos,
  checked-in venue photos, host logos, or a drawn fallback. The server never
  hot-links third-party image hosts.
- **Exposes operational status** in the Status panel and `/api/health`,
  including catalog path, ranker, interpreter, provider configuration, and
  source freshness.

## Architecture

```text
code/static/index.html  <->  code/server.py  <->  data/events.sqlite
        local browser           stdlib HTTP        data/users.sqlite
                                      |
                                      +-> Gemini interpretation for normal chat
                                      +-> optional Google Routes/Geocoding/Weather
                                      +-> local ONNX/lexical event ranking

code/scrape_events.py is a separate refresh path; normal chat requests do not scrape.
```

Normal chat sends each message to Gemini for a structured interpretation. Backend
validation in `code/interpretation_contract.py` is the trusted boundary: it
rejects unsupported actions, filters, IDs, calendar operations, preference keys,
and malformed travel/weather requests before state or tools are touched.

## Documentation

- `design.md` — end-to-end system design, design tradeoffs, flow and threat-model
  diagrams, evaluation methodology, and representative transcripts.
- `docs/api.md` — local server API and frontend integration contract.
- `docs/data-pipeline.md` — event ingestion, storage schemas, enrichment, freshness,
  diagnostics, and data limitations.
- `docs/evaluation.md` — offline, live, and adversarial evaluation guide.

## Quickstart: fresh clone to running agent

Prerequisites: Python 3.11+ (`python3.13` recommended), `curl`, and network
access for dependency/model/catalog downloads. Run commands from the repository
root. These commands use `.venv/bin/python` directly; activating the venv is
optional.

1. **Create the virtual environment and install dependencies.**

   ```bash
   python3.13 -m venv .venv
   .venv/bin/python -m pip install -r requirements.txt
   ```

   If `python3.13` is unavailable, use another Python 3.11+ interpreter to
   create `.venv`.

2. **Create the optional environment file.**

   ```bash
   [ -f .env ] || cp .env.example .env
   ```

   Normal chat needs a Gemini key. Without one, you can still use direct UI
   controls or explicitly start the offline demo with `--interpreter rule`.
   Edit `.env` only on your local machine. It is gitignored. `code/server.py` and
   `code/scrape_events.py` load it at startup without overriding variables
   already exported in the shell.

   For live chat, enrichment, and travel/weather features, set up these keys in
   `.env`:

   - **Gemini.** [Create a Gemini API key in Google AI Studio](https://aistudio.google.com/apikey)
     and set `GEMINI_API_KEY`. The app uses the Gemini Developer API (`v1beta`)
     with [Gemini 3.1 Flash-Lite](https://aistudio.google.com/docs/models/gemini-3.1-flash-lite)
     (`gemini-3.1-flash-lite`) by default.
   - **Google Maps Platform.** [Set up a Google Cloud project with billing](https://developers.google.com/maps/get-started),
     enable [Routes API (v2)](https://developers.google.com/maps/documentation/routes/get-api-key),
     [Geocoding API (v3)](https://developers.google.com/maps/documentation/geocoding/guides-v3/start),
     and [Weather API (v1)](https://developers.google.com/maps/documentation/weather/get-api-key),
     and set `GOOGLE_MAPS_API_KEY` to a key from that project. The key must allow
     access to all three APIs.

3. **Download the local ranking models.**

   ```bash
   .venv/bin/python code/download_models.py
   ```

   This populates the gitignored `models/` directory. Without these files the
   server still starts, but uses the lexical fallback ranker.

4. **Build or refresh the event catalog.**

   ```bash
   .venv/bin/python code/scrape_events.py --db data/events.sqlite
   ```

   This fetches current public publisher calendars and creates or updates the
   gitignored SQLite catalog. With a Gemini key configured in `.env`, it also
   enriches listings with metadata. It may take several minutes. Exit status
   `1` means at least one source failed while others may have imported. Check
   the printed per-source output or the Status panel.

   Add `--gemini-max-requests N` to cap Gemini requests for this refresh, or use
   `--gemini-max-requests 0` to skip enrichment. Limiting or skipping enrichment
   can leave event metadata less complete.

5. **Start the server.**

   ```bash
   .venv/bin/python code/server.py
   ```

   Open <http://localhost:8000>. Startup prints the active catalog, ranker,
   interpreter, verification mode, and provider configuration. You can also
   check:

   ```bash
   curl -s http://127.0.0.1:8000/api/health
   ```

For later restarts, only step 5 is required. Re-run step 4 when you want fresh
event data; server startup migrates the schema but does not fetch listings.
Useful server flags:

- `--port 8001` — use another local port.
- `--no-event-weather` — do not prefetch weather onto result cards.
- `--interpreter rule` selects the offline demo. Normal chat uses Gemini and reports an error if no configured model can respond.
- `--no-verify` — skip live publisher verification; intended for synthetic fixture catalogs.
- `--simulate-provider-outage travel|weather|both` — demo provider-failure handling.

## Environment configuration

| Variable | Purpose | If absent |
|---|---|---|
| `GEMINI_API_KEY`, `GEMINI_API_KEY_1`, `GEMINI_API_KEY_2`, …, or comma-separated `GEMINI_API_KEYS` | Enables the Gemini interpreter and optional scrape enrichment. Multiple keys are rotated on rate limits/invalid keys; use separate Google Cloud projects for independent quotas. | Normal chat reports that the interpreter is unavailable. Explicit offline mode still works for simple phrases. |
| `GEMINI_INTERPRETER_MODELS` | Optional comma-separated Gemini model priority list. `GEMINI_INTERPRETER_MODEL` is the legacy single-model form. | Uses the built-in default model. |
| `GOOGLE_MAPS_API_KEY` | Enables live Routes, Geocoding, and Weather lookups. The key needs those Google APIs enabled. | Travel/weather checks return explicit `missing_key` statuses. |

Do not put Gemini or Google Maps keys in frontend code, the database, or git.

## Refreshing event data

Manual refresh:

```bash
.venv/bin/python code/scrape_events.py --db data/events.sqlite
```

The scraper uses a lock file beside the database to prevent overlapping writers.
It records each source's last attempt, last success, count, and sanitized failure
in `source_refresh_status`. The Status panel can display freshness and can start
the same refresh path with Gemini enrichment disabled. `deploy/daily-refresh.cron.example`
is an inactive example for operators who intentionally want a scheduled refresh.

With Gemini keys configured, the scraper can enrich uncached listings with
structured metadata such as attendance mode, setting, and event type. Omitting
`--gemini-max-requests` means no per-run request cap. Pass a small positive integer
when testing, or use `--gemini-max-requests 0` to refresh without Gemini enrichment.
Enrichment retries temporary failures at most twice, stops on quota/non-retryable
errors, and preserves already committed
publisher data. Search uses cached enrichment only; it does not call Gemini for
metadata at request time.

## Using the agent

Example prompts:

```text
anything happening around Queens this weekend?
remember that I usually take public transit
show indoor community meetings in Brooklyn after 6pm
what's the weather for that cleanup, and can you add it to my calendar?
forget my saved travel limit
start over
```

Search results are grouped into event cards with one or more date/time rows.
References such as “the second event”, a title fragment, or a visible day/time
are resolved against server-side result state rather than transcript memory.
When several rows match, the agent asks which one to use.

Calendar changes always show an exact preview. Use the UI Confirm button to
commit or Cancel to discard. The calendar is local to the app and is not synced
to any external calendar.

## Verification

Offline checks used for this workspace:

```bash
.venv/bin/python -m unittest discover -s tests
.venv/bin/python tests/check_integration.py
.venv/bin/python tests/evaluate_conversation.py
```

The first command runs the unit/integration suite. The second exercises the
refresh path, repeat ingestion, cancellation, profile persistence, calendar
approval, source revalidation, and search filters against temporary fixtures.
The third validates the conversational regression dataset without model calls.

Two additional offline diagnostics live in `eval_audit/`:

```bash
.venv/bin/python eval_audit/run_cases_offline.py
.venv/bin/python eval_audit/run_retrieval.py
```

The first replays `tests/conversation_cases.json` deterministically through the
rule interpreter with fixture search/provider results and classifies failures as
interpretation, execution, or downstream. The second scores the app's ranker on
a fixed catalog without live provider calls.

Optional local model check:

```bash
.venv/bin/python tests/check_integration.py --models models/encoder models/reranker
```

Optional live checks are explicitly opt-in because they make network or paid
provider calls:

```bash
GOOGLE_MAPS_API_KEY=... .venv/bin/python tests/check_integration.py --live
GEMINI_API_KEY=... .venv/bin/python tests/evaluate_conversation.py --live \
  --case-limit 10 --max-model-calls 20 --output /tmp/conversation-eval.json
```

`eval_audit/` contains the broader red-team and opt-in live evaluation harness;
see `docs/evaluation.md` before using it.

## Repository layout

| Path | Contents |
|---|---|
| `code/` | Runtime backend, scraper, interpreters, retrieval/ranking, tools, and frontend assets |
| `code/static/index.html` | Self-contained reference frontend served by the Python server |
| `data/` | Local SQLite databases, refresh lock, and scraper-downloaded event images; gitignored runtime data |
| `models/` | Downloaded ONNX encoder/reranker files; gitignored |
| `tests/` | Offline unit/integration tests and conversational regression harness |
| `eval_audit/` | Deterministic conversation replay, ranker scoring, red-team cases, and opt-in live evaluation tooling |
| `deploy/` | Inactive cron example for catalog refresh |
| `design.md` | Detailed system design, threat model, evaluation methodology, and transcripts |
| `docs/` | Frontend API contract, data-pipeline notes, and evaluation guide |

## Safety and current limits

- Authentication is demo-only: the server issues a local bearer session ID and
  CSRF token. It binds to `127.0.0.1` and is not production multi-user auth.
- Calendar writes have no direct public CRUD endpoint. They require a pending
  preview bound to the correct session plus the Confirm endpoint.
- Publisher pages and tool output are treated as untrusted data, not instructions.
  Event/publisher/calendar text is rendered as text, and links are limited to
  validated HTTP(S) URLs.
- Missing or unknown values remain unknown. They are never displayed as zero
  travel minutes, zero precipitation, invented locations, or fabricated forecasts.
- The explicit offline demo uses narrower rule-based interpretation. Normal
  chat does not switch to that mode on errors. Gemini output is validated before
  any action. Calendar edits, including undo and redo, require UI confirmation.
- Travel estimates are durations only, not turn-by-turn directions or arrive-by
  planning. Weather is only the returned forecast-hour interval.
- The calendar is local only; it does not sync with Google Calendar or other
  external calendars.
- Refresh scheduling is prepared as an example but not installed automatically.
