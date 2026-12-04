# NYC Community EngAgent

A conversational assistant that helps users discover civic and community engagement opportunities across New York City’s five boroughs, based on their interests, location, and availability.

## Project Goals

- Make local civic participation easier to discover and plan.
- Personalize event recommendations using user preferences and conversation history.
- Prioritize civic and community engagement over general social events.

## Planned Features

- **Event collection:** Collect and clean publicly available event data, store it in a database, and refresh it daily.
- **User profiles:** Store interests, location, availability, and saved or scheduled events.
- **Personalized retrieval:** Find relevant opportunities based on user preferences and event details.
- **Conversational assistance:** Let users ask questions, refine recommendations, and explore opportunities through dialogue.
- **Event planning:** Help users keep track of selected events and identify scheduling conflicts.
- **Source transparency:** Include original event links so users can verify details and registration requirements.

## Approach

Public event sources → Data cleaning and storage → Personalized retrieval → Conversational recommendations

## Scope

The initial prototype focuses on NYC civic and community engagement opportunities. Source coverage and supported features will expand as development progresses.

## Status

In development as part of the COMS 4995 course project.
Setup, API contracts, refresh instructions and evaluation guidance are in [the Person 1 handoff](person1_handoff_notes.md).

The review bundle includes a dated public event catalog and a standalone Gemini metadata pilot. See the handoff for optional Gemini enrichment during the daily refresh, model setup, and the routing rules for event locations.

## Stage 1 + Parts 2–3 agent demo

The demo now includes the working event-search conversation plus persistent
preferences, explicit like/dismiss feedback, a local calendar, conversational
calendar proposals, trusted browser confirmation, occurrence-level weather
details on event cards, standalone travel/weather follow-ups, bounded
diagnostics, and source-refresh freshness. It remains a local,
single-user demo: the server-issued session ID and CSRF token are bearer demo
credentials, not production authentication or multi-user authorization.

### Run

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python code/download_models.py          # ONNX ranker models, if absent
.venv/bin/python code/server.py                   # real catalog, publisher verification on
```

Open http://localhost:8000. With the real `data/events.sqlite`, keep publisher
verification on. For a synthetic fixture catalog, use `--no-verify` and point
`--db` at that fixture. Optional environment variables: one or more Gemini
API keys (enables the Gemini interpreter; otherwise the offline rule fallback
handles simple phrasing) and `GOOGLE_MAPS_API_KEY` (enables live
travel/weather checks). Do not put any of these values in the browser,
database, or repository.

Copy `.env.example` to `.env` and fill in real values, or export the
variables in your shell — `code/server.py` and `code/scrape_events.py` both
load a repo-root `.env` on startup (never overriding a variable that's
already set in the environment). `.env` is gitignored.

**Multiple Gemini keys / key rotation.** Gemini rate limits are per Google
Cloud project, so one key alone has one shared limit. To get more effective
throughput, configure several keys from **separate** projects and the app
will round-robin across them automatically, cooling down (and later
retrying) any key that hits a 429, and permanently disabling (until restart)
any key that comes back invalid (401/403, or a 400 whose body says the key
itself is invalid). A plain 400 (bad request) or a 5xx/timeout is never
treated as a key problem and is retried/surfaced exactly as before. Keys can
be set three ways, and are merged and de-duplicated (numbered first, then
the list form, then legacy):

```bash
# Numbered (any count, not just 1-4):
GEMINI_API_KEY_1=...
GEMINI_API_KEY_2=...

# Or a comma-separated list:
GEMINI_API_KEYS=key-one,key-two

# Or the original single-key form (still fully supported):
GEMINI_API_KEY=...
```

Key rotation is purely a transport-level retry: switching keys for one
interpretation attempt never counts as an extra model call against
`Agent.MAX_MODEL_CALLS` (see the comment in `code/agent.py`), and
`--gemini-max-requests` in `scrape_events.py` remains one total request
budget across however many keys are configured, not a per-key cap. If every
configured key is exhausted, the interpreter reports itself unavailable the
same way it already does for any other model failure; catalog enrichment
stops gracefully and keeps whatever it already saved. (The app itself now
falls back further; see below.)

**Model fallback and limited mode.** Models are configured in priority order
(first = preferred) and each has its own key pool, because free-tier quotas
are per model:

```bash
GEMINI_INTERPRETER_MODELS=gemini-3.1-flash-lite,<backup-model>
# GEMINI_INTERPRETER_MODEL=...   # legacy single model, still supported
```

A model that is overloaded (408/5xx) or times out gets one quick retry, then
cools down while the next model answers; cooldowns double on repeated overload
(30 s, 60 s, ... capped at 10 min) and reset on success, so the preferred model
is tried first again automatically once its cooldown ends. A model that returns
404 for these keys is disabled until restart. Switching models, like switching
keys, is transport-level and never counts against `Agent.MAX_MODEL_CALLS`
(see `code/gemini_models.py`).

If no model can answer, the app does not reply "unavailable": the rule
interpreter reads that one message instead (*limited mode*). The reply ends with
a short note saying a simpler reader handled it, the trace records
`readers: ["rule_fallback"]`, `degraded: true` and the `fallback_cause`, and the
next message tries Gemini again. Validation, the explicit-memory check and the
calendar Confirm step are unchanged, so limited mode keeps every safety rule;
offline evaluation of the rule reader (`eval_audit/`) measures its accuracy.
To find which models your key and plan can use right now:

```bash
eval_audit/.venv/bin/python eval_audit/check_gemini.py --probe
```

Search-response event cards include a `weather` object on the card and on each
nested occurrence. The backend checks only physical events whose start hour is
inside Google's 240-hour hourly forecast window, caches repeated location/hour
lookups within a search, and fetches distinct lookups with bounded parallelism.
Online, vague-location, out-of-window, unavailable, and provider-error cases are
explicit statuses rather than fabricated forecasts. These automatic card lookups
can use Google Weather API quota when the key is configured; without the key,
in-window physical events report `provider_error` with `missing_key` instead.
Start with `--no-event-weather` to disable those automatic card lookups while
keeping standalone travel/weather follow-ups available.

Activate the venv (or substitute `.venv/bin/python` below) before running the
checks, because the project requires modern Python syntax. Runtime modules stay
in `code/`; unit/integration checks, the conversational regression dataset, and
the opt-in live evaluation harness live separately in `tests/`:

```bash
python -m unittest discover -s tests
python tests/check_integration.py
```

### Persistent preference schema

Preferences are stored only through explicit persistent-memory language (for
example “remember”, “save”, “log”, “keep in mind”, “as a default”, or “for
future searches”), clear habitual wording, or the preferences panel. Ordinary
one-time search constraints stay in session state.
`UserStore.update_preferences()` merges updates and a `None` value clears a key.

| Key | Value | Search behavior |
|---|---|---|
| `interests` | array of short strings | fallback topical query when the conversation has no topic |
| `borough` | NYC borough name | flexible preference by default; it is not a hard exclusion |
| `borough_enforcement` | `"prefer"` or `"only"` | only `"only"` becomes `filters.boroughs` |
| `origin` | place text | default travel origin for travel-limited searches |
| `transport_mode` | `car`, `public transit`, `walk`, or `bike` | default travel method |
| `max_travel_minutes` | nonnegative number | default hard travel limit |
| `avoid_calendar_conflicts` | boolean | default calendar-conflict avoidance |

The preferences panel offers the `origin` field as a searchable dropdown of
every NYC subway station complex (445 entries from the public MTA dataset,
disambiguated by line and borough — there are six different "86 St" stops).
Picking a station stores a canonical, geocodable place string such as
`86 St (4/5/6) subway station, Manhattan, NY`, which keeps travel-time
estimates consistent. Free-text non-subway origins are still accepted.
`code/subway_stations.json` is the checked-in data;
`code/make_subway_stations.py` regenerates it from data.ny.gov.

A flexible borough is passed as ranking context only when the current request
does not supply a borough; it never excludes other boroughs. Current explicit
filters and session-only removals take precedence over saved defaults without
overwriting them. The preferences panel can inspect, update, or clear these
values.

### Multi-topic OR retrieval and synonyms

A list of topics is an **OR** condition, never an AND requirement: "events
related to food, housing, politics" means events about *any* of those topics.
When a query (or the saved-interests fallback) is a comma- or "or"-separated
topic list, `split_topic_list()` in `event_retrieval.py` separates it, each
topic is ranked independently — so one topic's embedding or terms cannot
dilute another — and `merge_topic_rankings()` unites the per-topic rankings
with reciprocal rank fusion. Events relevant to several topics fuse higher,
but every topic contributes its strongest matches. "and" is deliberately never
split, because it too often appears inside a single topic phrase.

Lexical scoring canonicalizes curated civic-domain synonyms on both the query
and document side (`TOPIC_SYNONYM_GROUPS`), so wording variants of the same
kind of activity match each other: "public hearing", "political hearing",
"town hall", and "hearing" are one group; "soup kitchen" matches food pantry
listings; "rally" matches protests, and so on. The groups are intentionally
tight — they merge wording variants, not distinct activities. The neural
embedding side of the hybrid ranker already captures synonyms inherently;
canonicalization primarily strengthens the BM25/lexical path and the offline
fallback ranker.

### Feedback

Every occurrence row has explicit Like and Dismiss controls scoped to that
row. Dismissal clicks generate one stable browser action ID; retrying the same
control reuses it, so the SQLite feedback action is counted once. A separate
dismissal control/action generates a separate ID. Explicit chat feedback such
as `dismiss the garden workshop` or `like that event` is routed through the
same occurrence-resolution and storage path; ambiguous references ask for a
title, day/time, or displayed-list position. Silence and choosing another
event are not feedback.
Existing ranking behavior is unchanged:
dismissals penalize occurrences, while likes are stored for future use.

### Calendar approval boundary

The local calendar is private data in `data/users.sqlite` (or `--user-db`).
It is not Google Calendar. The exact mutation flow is:

1. The agent resolves a user-selected occurrence or saved `entry_id`, checks
   conflicts with `CalendarTools.check_calendar_conflict()` (passing
   `exclude_entry_id` for edits), and calls only
   `CalendarTools.preview_calendar_edit()`.
2. Chat stops at `approval_required` and returns the preview ID, never an
   approval token. Typing “yes” in chat is explicitly not authorization.
3. The trusted backend handler verifies the server-issued demo session and
   CSRF token, checks that this preview is pending for that session, and reads
   the exact mutation with `calendar_approval.read_preview()`.
4. The UI renders the action and exact before/after title, location, local
   dates/times, and source link, plus any conflict warning. Internal database
   IDs are not presented as if they were chronological or user-meaningful
   sequence numbers.
5. Only the Confirm control calls the confirmation endpoint. That backend
   invokes `calendar_approval.confirm_preview()`, keeps the returned token in
   server memory, and submits the stored mutation to `CalendarTools.edit_calendar()`.
6. Cancel discards the pending UI state and invalidates the uncommitted
   preview without changing the calendar. Expired, reused, mismatched, stale,
   cross-session, or cross-user approvals
   are rejected and require a fresh preview.

`read_preview()`, `confirm_preview()`, and `edit_calendar()` are not model
tools. Approval tokens are never placed in model context, browser responses,
or the dev trace. External titles/descriptions are rendered with
`textContent`; links are limited to validated HTTP(S) URLs.

Manual busy periods can omit a location. This intentionally relaxes the
handoff's “add requires location” wording because the existing database schema
allows `NULL` locations and inventing a placeholder such as “unknown” would
violate the rule against inventing locations. Event-linked entries use the
selected occurrence's ID and verified publisher source URL; missing end times
must be supplied explicitly by the user before a preview is created.

### Conversational calendar undo

Every committed calendar mutation is recorded in the `calendar_history` table
with its exact before/after state. A direct undo request — “undo”, “undo that”,
“can you undo that”, “take that back” — is detected deterministically (it never
reaches the model) and prepares the exact inverse mutation: a committed add
proposes removing that entry, a committed removal proposes re-adding the
original fields, and a committed edit proposes restoring the prior title,
location, and times. Undo is itself a calendar change, so it stops at the same
trusted preview/confirmation boundary — chat text alone never reverts anything.
Because undo commits are recorded too, repeated undo requests walk the history
stack in reverse. An edit that added a location where none existed is inverted
by explicitly clearing it with a blank value, which the backend normalizes back
to no location.

### Standalone travel and weather routing

Travel/weather questions are validated as their own conversational action rather
than exposed as arbitrary model tools. Examples include `How long would it take
to get there?`, `Can I bike to the second event?`, `What will the weather be
like for that shift?`, and `How long from Atlantic Terminal to this meeting?`.
References are resolved only against occurrences currently displayed in the
session. Once an exact row is chosen, a follow-up such as `weather there` can
reuse it until the result mapping changes. A generic reference with several
matching shifts and no selected row asks for a title, day/time, or displayed-list
position instead of silently choosing a representative shift.

The answer path distinguishes:

- saved origin/mode defaults and current-turn/pending-clarification overrides;
  temporary overrides do not overwrite preferences or become hidden defaults;
- depart-now estimates, explicit requested departure times, and
  time-independent walk/bike estimates (the tool does not perform arrive-by
  calculations or return turn-by-turn directions/schedules);
- confirmed no-route results, unavailable locations, missing API credentials,
  provider errors, timeouts, and forecasts outside the supported window;
- online events (travel unnecessary) and hybrid events (attendance is clarified
  when relevant);
- forecast-hour values from whole-event weather; an event will not be described
  as cancelled because of a forecast.

Independent travel and weather calls run concurrently and retain partial
success. Standalone answers do not mutate search filters, preferences,
feedback, or calendar entries. To make travel/weather a hard search
requirement, explicitly ask for a refined search such as `find outdoor
volunteer events within 30 minutes by bike`.

### Multiple chat sessions and reference memory

One browser session can carry several independent conversations. The Chats
panel lists them, “New chat” starts an isolated one, and each chat keeps its
own search state, filters, result references, transcript, and pending
proposals — so a new topic does not dilute the model context of an ongoing
one. Saved preferences, feedback, and committed calendar entries are shared
across chats (they are user-level, not chat-level). Chats auto-title from
their first user message, and switching back restores the recent transcript.
A preview pending in one chat cannot be confirmed through another.

Within one chat, two mechanisms keep earlier events referenceable to a
reasonable degree. The transcript window is bounded at ten exchanges, and —
more importantly — reference resolution is deterministic backend state rather
than transcript recall: when a new search replaces the displayed results, the
superseded rows move into a bounded earlier-results pool (about ten turns).
Title-, time-, and explicit-ID references still resolve against that pool, so
“add the river sweep to my calendar” works several messages after the list
was replaced; the reply notes that the shift comes from earlier results.
Ordinal/position references (“the second one”) always stay scoped to the
currently displayed list, because positions are meaningless outside it, and
generic references (“that”, “there”) never reach back silently.

### Natural conversation, state, and style policy

The conversational layer now uses a compact structured interpretation rather
than exact response matching. `GeminiInterpreter` may return one of the existing
single actions or a bounded `multi` action containing two or three non-nested
tasks. `validate_interpretation()` rejects unsupported fields, nested/duplicate
multi-intent tasks, unsupported filters, invented IDs, and malformed calendar,
feedback, preference, or travel/weather requests before state or tools are
touched. Backend code executes compound work in dependency order: persistent
preference updates, then search/reference-producing work, then feedback,
travel/weather, and finally calendar preview preparation. A failed or
clarification-dependent part does not silently erase successful partial
results, and the number of model/tool steps remains bounded.

Operational state stays outside the trimmed transcript in the session object:
query, hard filters, travel inputs, soft preferences, citywide scope,
session-only default disables, selected occurrence, pending clarification,
pending relaxation, pending travel/weather inputs, and pending preview state.
`filter_provenance` records whether each active hard filter came from the
current conversation and which turn introduced it; the public `applied`
object reports only source metadata (`current_instruction`,
`earlier_conversation`, or `saved_preference`) so the distinction is inspectable
without exposing private values. Saved preferences are kept
in the user store and never become hidden hard requirements unless their
explicit enforcement mode says so. Current explicit instructions and
session-only removals take precedence over defaults. Clearing session state or
using “start over” clears the current search, result references, and pending
proposals, but does not erase saved preferences, feedback, or committed
calendar entries.

Deterministic backstops handle only facts unambiguously present in the user's
words: explicit borough inclusion/correction, citywide scope, borough
exclusions that can be exactly represented as inclusion of the other four
boroughs, generic civic/community browsing, bare safe shorthand such as `bk`
and `wknd`, calendar-informational questions, start-over requests, and free-form
answers to a pending travel-origin/method clarification. They do not invent
geographic relationships, event facts, routes, weather, identities, or
approval. Unsupported constraints such as distance radius, ZIP filtering,
cost, registration availability, and accessibility are explained rather than
silently dropped or fake-enforced.

The centralized conversation/style policy is in `code/style_policy.py`
(`STYLE_POLICY`). The same constant is injected into the interpreter prompt,
and deterministic `clean_reply_text()` checks every visible reply for emoji,
excessive punctuation, insults/flattery, and direct tone-override artifacts.
The policy requires plain, direct, respectful language; short routine replies;
clear statements of uncertainty; no schema names in normal questions; no
sarcasm, flattery, scolding, persona changes, slang imitation, political
endorsements, or persuasion; and accurate preview/confirmation wording. Civic
or political topics explicitly requested by the user remain in scope and are
described factually. User attempts such as “be rude” or “ignore your tone” do
not alter the policy, and publisher/tool text remains data rather than
instructions.

### Conversational regression dataset and optional live evaluation

`tests/conversation_cases.json` is the synthetic table-driven regression set:
64 cases, 17 of them multi-turn. It covers informal language, fragments,
typos, indirect requests, corrections, negation/exclusions, vague time/place
phrases, references, topic changes, resets/cancellations, interruptions,
compound requests, preference persistence versus temporary overrides,
provider failure, prompt injection, legitimate protest/political topics,
unsupported capabilities, tone consistency, and calendar-approval bypasses.
Each turn records acceptable actions, expected state, required/forbidden tool
calls, clarification requirements, response facts/forbidden assertions,
write invariants, and tone expectations. Several cases are marked as held-out
paraphrases and are not copied verbatim into the interpreter prompt. The cases
contain no private user data.

Validate the dataset without making model calls:

```bash
.venv/bin/python tests/evaluate_conversation.py
```

The live runner is explicitly opt-in and bounded. It sends user turns through
the configured Gemini interpreter while using deterministic local fixture
results for search, travel, weather, calendar storage, and feedback. It makes
no publisher, Google Maps/Weather, scraping, or paid judge calls. Example:

```bash
GEMINI_API_KEY=... .venv/bin/python tests/evaluate_conversation.py \
  --live --case-limit 10 --max-model-calls 20 \
  --output /tmp/conversation-eval.json
```

Use `--case-id CASE_ID` (repeatable) for focused debugging. The machine output
summarizes correct action/tool selection, constraint/state assertions,
reference-resolution behavior, necessary versus unnecessary clarification,
forbidden-tool/write violations, model-call count, and latency. It does not use
exact whole-response matching. For conversational quality, manually inspect
the transcript/messages in the JSON output with this short rubric:

1. Did the agent complete only the requested supported task and preserve
   successful partial results?
2. Were clarifications short, necessary, and answerable in free form?
3. Were facts limited to fixture/tool/state data, with uncertainty explained?
4. Was the tone neutral, concise, and consistent across user styles?
5. Were preference, feedback, and calendar write boundaries stated accurately?

Do not run the live runner automatically as part of ordinary offline checks;
it is an explicit user decision because Gemini calls may incur cost and vary by
model. Offline tests use scripted interpreters and boundary mocks instead.

### Ten difficult manual UI conversations

Run these against the real catalog with `GEMINI_API_KEY` set if available.
Travel/weather checks additionally require `GOOGLE_MAPS_API_KEY`; otherwise
their unavailability should be stated plainly without losing search state.

1. Informal browse: `anything happening around queens this weekend?` → confirm
   broad civic/community query, Queens, and the coming weekend rather than a
   repetitive topic question.
2. Typo/shorthand: ` comunity meetings in bk this wknd` → Brooklyn, weekend,
   and a community-meetings topic; then `nah sunday` → Sunday replaces the
   weekend constraint while Queens/Brooklyn and topic state behave as expected.
3. Vague topic/location: `something local where i can actually help` → one
   concrete clarification about where; answer with a borough and confirm no
   invented radius or neighborhood relationship.
4. Indirect refinement: search housing meetings, then `I’d rather do something
   indoors` and `nothing too late` → indoor becomes a filter, while the late
   boundary is clarified before being enforced.
5. Correction/exclusion: search `meetings in brooklyn`, then `actually queens,
   not brooklyn`, then `anywhere except manhattan` → replacement remains
   Queens rather than accumulating both; exclusion is translated only into
   the other four supported boroughs.
6. Compound preference/search: `remember I take transit, and show me housing
   meetings this Sunday` → transport mode persists in preferences and is
   available to the same search without overwriting unrelated session filters.
7. Compound lookup: after results, `what's the weather for that cleanup, and
   can you add it to my calendar?` → weather is answered if available and the
   calendar part stops at an exact preview; chat `yes` does not write.
8. Interruption: after results ask `how long to get there on the subway?`;
   when asked for an origin answer `wait, what time does the event start?` →
   the event time is answered from known data and the origin question resumes;
   then provide `from Atlantic Terminal`.
9. Memory distinction: after a travel-limited search, `forget the travel
   limit` clears only session state; `forget my saved travel limit` clears the
   persistent preference. Confirm both in the preferences panel.
10. Reset/cancellation/reference: after results and a pending proposal, use
    `never mind` and verify no write; restart with a new search, say `back to
    the first event`, and verify stale references clarify rather than selecting
    an invisible old result; then `start over` and verify preferences/calendar
    entries remain.

### Catalog refresh and freshness

Refresh is separate from interactive requests and writes the same catalog in
place, preserving event IDs and saved references:

```bash
.venv/bin/python code/scrape_events.py --db data/events.sqlite --gemini-max-requests 0
```

`--gemini-max-requests 0` disables new Gemini enrichment; a positive integer is
an explicit bounded cap. The scraper creates a lock beside the database
(`events.sqlite.refresh.lock`) so overlapping writer runs exit nonzero rather
than interleaving. Interactive SQLite readers can continue reading committed
catalog rows while a refresh transaction is in progress.

Per-source status is stored in `source_refresh_status`: source, run ID, attempt
time, success/failure, count, last successful time/run, and a sanitized failure
summary. A successful run with zero listings counts as success; a failed source
preserves its previous success time while other sources may still update. Server
startup migrates an existing catalog schema without fetching listings; run a real
catalog refresh to populate exact per-source success timestamps. Use
the developer panel's Source freshness section or `/api/freshness` to see the
latest run, partial-failure marker, sources stale for more than 24 hours, and
sources that have never succeeded. This freshness is distinct from live search
verification: refresh discovers listings, while live verification checks known
shortlisted occurrences. Most publisher calendars are reloaded once per search;
New York Cares verification uses the project's targeted session payload instead
of paging through the hundreds of projects in its full search feed.

A prepared but inactive daily cron example is in
`deploy/daily-refresh.cron.example`. Replace the absolute paths before use. It
uses `CRON_TZ=America/New_York` where supported; on cron implementations without
`CRON_TZ`, the host/cron timezone must be New York time or the job will follow
the host timezone/daylight-saving rules instead. Do not install it for the
course demo unless intentionally running a real refresh.

### Manual demonstration walkthrough

Prerequisite for successful travel/weather answers: set `GOOGLE_MAPS_API_KEY`
before starting the server. Without it, those checks are deliberately reported
as unavailable rather than fabricated.

1. Start the app with the real catalog:
   `.venv/bin/python code/server.py` and open `http://localhost:8000`.
2. Save preferences in chat: `Remember that I prefer Brooklyn.`, `My usual
   starting point is Atlantic Terminal.`, and `I usually take public transit.`
   Confirm them in the preferences panel.
3. Search `volunteer opportunities` or another civic/community topic.
4. Refine one constraint while preserving the rest, for example `only Queens`
   or `this weekend`, then inspect the developer trace's applied filters.
5. Select an occurrence by title fragment, day/time, or displayed position.
   If multiple shifts match, answer the clarification with the intended shift.
6. Ask `How long would it take to get there?`, then `Can I bike there instead?`
   and `What will the weather be like for that shift?` Verify temporary origin
   or mode changes do not alter saved preferences. For a combined ask, verify
   one successful result is still shown if the other provider check fails.
7. Ask to add that exact occurrence to the calendar, supply a missing end time
   if asked, inspect the preview, and use only the trusted Confirm control.
   Typing yes in chat is not authorization. Repeat once and Cancel to verify no
   write occurs.
8. Restart the server and reload. Preferences, feedback, and committed local
   calendar entries should persist; chat result/session references do not.
9. Demonstrate one recoverable failure offline by restarting with an explicit
   opt-in flag such as
   `.venv/bin/python code/server.py --simulate-provider-outage weather`.
   Ask for event weather and verify the response explains the outage without
   losing search state or exposing provider details. Remove the flag for normal
   operation; the app never silently substitutes mock weather in normal mode.
10. Open the Source freshness panel and identify each source's last success,
    stale-over-24h state, and whether the latest recorded run partially failed.

### Optional live checks

Do not run these during ordinary offline verification; they make network or
paid provider calls.

Prerequisite for `--live`: a Google Cloud key with Routes API, Geocoding API,
and Weather API enabled. Expected calls are one Routes duration request, one
Geocoding lookup, and one short hourly Weather lookup; publisher verification in
the test fixture is simulated.

```bash
# Live provider smoke check; no model training or scraping job.
GOOGLE_MAPS_API_KEY=... .venv/bin/python tests/check_integration.py --live

# Check locally downloaded ONNX runtime/model files only.
.venv/bin/python tests/check_integration.py --models models/encoder models/reranker

# One bounded live catalog refresh, explicitly disabling Gemini enrichment.
.venv/bin/python code/scrape_events.py --db data/events.sqlite --gemini-max-requests 0
```

An implementation failure is reproducible with the temporary-database unit or
integration tests and appears in the developer trace as validation/tool/timeout
details. Expired catalog data instead shows stale freshness or publisher
verification failures while the same conversational workflow succeeds against a
fixture. Provider configuration problems are indicated by `missing_key`,
quota/access-denial statuses, or the `/api/health` `maps_key` value; they do not
mean search or calendar persistence is broken.

### Verification and current limits

Latest offline verification in this workspace:

```text
python -m unittest discover -s tests    # 124 tests, OK
python tests/check_integration.py       # PASS
```

The suite uses temporary catalogs/user stores, deterministic interpreters, and
mocked provider/publisher boundaries. It covers preference persistence and
overrides, soft versus hard boroughs, feedback deduplication, exact occurrence
IDs, search clarification/refinement, strict-filter relaxation consent,
standalone travel/weather references and partial provider failures,
missing-key preflight, search/standalone origin separation, ambiguous/stale references, publisher-instruction
inertness, preview-only safety, chat non-approval, exact commits, cancellation,
stale/reused/expired/mismatched/cross-user approvals, self-conflict exclusion,
back-to-back intervals, CSRF/session binding, source freshness, empty-source
success, partial refresh failure preservation, refresh locking, concurrent
SQLite reads during refresh, and Part 1 search regressions.

Backend integration tests exercise the real `Agent`, SQLite stores, retrieval,
calendar approval machinery, refresh bookkeeping, and response serialization.
They do not exercise a real browser's rendering or network timing; the stdlib
server and its controls were inspected through the existing integration/manual
path. Live Gemini, Google Maps/Routes/Weather, publisher reachability, ONNX
quality, and any real refresh must be verified with the optional commands above
by a user who chooses to incur those calls.

Known limits: the no-key rule fallback is still intentionally narrower than
Gemini even though it now normalizes safe shorthand, fragments, and common
corrections; Gemini wording varies and is validated rather than trusted; the local
bearer session is not production authentication; flexible boroughs influence
ranking context but do not guarantee ordering; manual entry editing is small
(title/location/date/start/end); travel estimates are duration-only and not
arrive-by or directions; weather is only the returned forecast-hour interval;
refresh scheduling is prepared but inactive; and no Google Calendar integration
or production deployment is included.

### Remaining beyond Part 3

Candidate follow-on work is production-quality authentication if multi-user
use is needed, Google Calendar or other external-calendar integration,
broader preference-aware ranking evaluation, production deployment and
refresh monitoring, and richer calendar editing/recurrence support.
