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

## Stage 1 + Part 2 agent demo

The demo now includes the working event-search conversation plus persistent
preferences, explicit like/dismiss feedback, a local calendar, conversational
calendar proposals, and trusted browser confirmation. It remains a local,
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
`--db` at that fixture. Optional environment variables: `GEMINI_API_KEY`
(enables the Gemini interpreter; otherwise the offline rule fallback handles
simple phrasing) and `GOOGLE_MAPS_API_KEY` (enables live travel/weather checks).
Do not put either value in the browser, database, or repository.

Activate the venv (or substitute `.venv/bin/python` below) before running the
checks, because the project requires modern Python syntax:

```bash
python -m unittest discover -s code
python code/check_integration.py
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

A flexible borough is passed as ranking context only when the current request
does not supply a borough; it never excludes other boroughs. Current explicit
filters and session-only removals take precedence over saved defaults without
overwriting them. The preferences panel can inspect, update, or clear these
values.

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

### Manual Part 2 walkthrough

1. In chat send `Remember that I prefer Brooklyn.`, `My usual starting point
   is Atlantic Terminal.`, and `I usually take public transit.` Confirm the
   values in the preferences panel.
2. Search `volunteer opportunities`. Then search with a temporary constraint
   such as `volunteer opportunities in Queens`; verify the current borough is
   used for that search while the saved Brooklyn preference remains in the
   preferences panel.
3. In a result with occurrence rows, choose a row and use its `Add to
   calendar` control, or chat `Add the Saturday shift to my calendar.` You can
   also refer to a title fragment, day/time, or displayed-list position. If
   several shifts match, reply with one of those details. If the end time is
   missing, supply one such as `5 pm`.
4. Review the exact preview in the Calendar preview panel, including the
   before/after values and any conflict warning. Select Confirm. Verify that
   the calendar list refreshes. Repeat once and select Cancel to verify that
   cancellation leaves the calendar unchanged.
5. Chat `Move that calendar entry to 3 p.m.` or `Remove the cleanup from my
   calendar.` (use the title, day/time, or list position shown in your list),
   review the new exact
   preview, and Confirm or Cancel. Try `Block tomorrow from 2 to 4 p.m.` for
   a manual busy period.
6. Restart the server and reload the page. Confirm that preferences, feedback,
   and committed calendar entries persist while chat session state does not.

### Verification and current limits

The offline suite uses temporary catalogs/user stores, deterministic
interpreters, and mocked provider behavior. It covers preference persistence
and overrides, soft versus hard boroughs, feedback deduplication, exact
occurrence IDs, ambiguity and missing-end-time clarification, preview-only
safety, chat non-approval, exact commits, cancellation, stale/reused/expired/
mismatched/cross-user approvals, self-conflict exclusion, back-to-back
intervals, publisher-instruction inertness, CSRF/session binding, and Part 1
search regressions.

Known limits: the rule fallback understands only the documented simple
phrasing; the local bearer session is not production authentication; flexible
boroughs can influence ranking context but do not guarantee borough ordering;
manual entry editing is intentionally small (title/location/date/start/end);
and no Google Calendar integration, travel/weather conversation, deployment,
or daily scheduling is included.

### Remaining for Part 3

Candidate follow-on work is production-quality authentication if multi-user
use is needed, Google Calendar or other external-calendar integration,
standalone travel/weather conversations, broader preference-aware ranking
evaluation, deployment and refresh scheduling/monitoring, and richer calendar
editing/recurrence support.
