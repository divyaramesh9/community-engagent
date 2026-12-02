# Part 3 handoff: UI integration and evaluation

This is the short backend contract for Person 3 (frontend) and Person 4
(evaluation). It describes the implemented local demo, not a production API.

## Person 3: response shapes and interaction states

### Chat endpoint

`POST /api/chat` accepts `{message, session_id}` through the shared `post()`
helper, which also sends the session's `X-CSRF-Token` header. It returns HTTP 200
with:

- `message` (string): primary user-facing answer; always render this.
- `needs_clarification` (boolean): user must supply a missing/ambiguous value.
- `applied` (object or null): validated search constraints used this turn.
- `events` (array): event cards with nested `occurrences`; render only after
  successful searches. Occurrence rows use stable `event_id` values for the
  current displayed result mapping.
- `diagnostics` (object or null): bounded search/provider/publisher notes.
- `relaxation` (object or null): a proposed hard-filter relaxation. It is only
  a question; do not treat it as already applied.
- `proposal` (object or null): `{status: "approval_required", preview_id}`.
  If present, fetch `/api/calendar/preview` and render the trusted preview.
- `preferences` (object or null): updated persistent preference state.
- `feedback` (object or null): feedback acknowledgement for explicit chat
  feedback.
- `travel_weather` (object or null): structured summary for a standalone
  travel/weather answer.
- `error` (boolean): true for a recoverable backend failure.
- `trace` (object): development diagnostics; not normal user UI.

### Event-card weather data

The demo server attaches a `weather` object to every returned event card and to
each nested object in that card's `occurrences` array. On a grouped card, the
top-level object describes the representative occurrence; always prefer the
nested occurrence's own `weather` when rendering a specific row. The occurrence
`start_date`, `start_time`, and `timezone` fields remain the authoritative event
time. Weather `date_time` is the UTC start hour sent to the provider.

When `weather.status` is `"ok"`, available fields can include:

```json
{
  "status": "ok",
  "provider": "Google Maps Weather",
  "location": "requested venue/address text",
  "resolved_location": "provider-resolved place",
  "date_time": "UTC start hour requested",
  "forecast_start": "ISO interval start",
  "forecast_end": "ISO interval end",
  "conditions": "Cloudy",
  "temperature": {"degrees": 48.2, "unit": "FAHRENHEIT"},
  "feels_like_temperature": {"degrees": 44.0, "unit": "FAHRENHEIT"},
  "precipitation": {"probability": {"percent": 20}},
  "wind": {"speed": {"value": 8, "unit": "MILES_PER_HOUR"}},
  "relative_humidity": 61
}
```

Individual detail fields may be absent when the provider omits them; do not
treat missing values as zero. Non-ok statuses include `not_applicable_online`,
`location_unavailable`, `time_unavailable`, `outside_forecast_window`,
`location_not_found`, `forecast_unavailable`, `timeout`, `invalid_arguments`,
and `provider_error` with an `error_code`. The forecast covers the occurrence's
start-hour interval only, not necessarily the whole event, and it is not a
cancellation prediction. The backend never substitutes current weather or mock
weather for an unavailable event-time forecast. If the demo is deliberately
started with `--no-event-weather`, the field may be absent or null, so
feature-detect it rather than assuming every deployment enables prefetching.

`travel_weather` shape (`timing` is normally `depart_now`,
`requested_departure`, or `time_independent`):

```json
{
  "occurrence_id": 123,
  "travel": {
    "status": "ok",
    "method": "public transit",
    "duration_minutes": 28.0,
    "timing": "depart_now",
    "departure_time_used": true
  },
  "weather": {
    "status": "ok",
    "forecast_start": "...",
    "forecast_end": "...",
    "conditions": "...",
    "resolved_location": "..."
  }
}
```

Either `travel` or `weather` may be `null`. Non-ok statuses include
`not_needed`, `not_applicable_online`, `destination_unavailable`,
`location_unavailable`, `time_unavailable`, `outside_forecast_window`,
`no_route`, `timeout`, `invalid_arguments`, and `provider_error` (with
`error_code`). The text in `message` already explains these cases; structured
fields are for optional status badges/details, not for inventing alternate copy.
Travel is duration-only; there are no directions, transit schedules, or
arrive-by calculations.

### Loading and error states

The current demo shows a temporary `…` bubble, removes it on completion, and
uses `bot err` for `error` or transport failure. Preserve that behavior if the
UI is redesigned. Do not retry mutating endpoints automatically. For chat,
showing a recoverable error plus letting the user re-send is correct. A timeout
means the answer is unavailable; the backend does not claim a background worker
was cancelled.

### Occurrence selection

Rows are occurrence-specific. Pass the exact displayed occurrence's integer
`event_id` to `/api/feedback` or `/api/calendar/propose_add`; the backend also
rejects IDs absent from the session's current `last_event_ids` mapping. The
demo labels cards as `Event N` and flattened occurrence rows as `row N` for the
latest response. Chat references such as “there”, “the second event”, “the
second shift”, or “Saturday shift” resolve against this mapping: event ordinals
mean cards, while shift/row ordinals mean occurrence rows. After the user or UI
chooses an exact row, the backend remembers that row for short follow-ups until
the result mapping changes. If a selected card has multiple matching shifts and
the date/time is unclear, the backend asks rather than choosing a
representative. Never auto-select a row after a clarification response.

### Confirmation controls

Chat text never authorizes a calendar write. A chat affirmative after a preview
should be rendered as guidance to use Confirm, not as a commit request. Only
`POST /api/calendar/confirm` with the pending `preview_id`, session ID, and CSRF
token commits. Cancel uses `/api/calendar/cancel`. Expired, reused, stale,
cross-session, or mismatched previews return an error requiring a fresh
preview. Never display or send approval tokens; browsers never receive them.
Render publisher/event text with text nodes/escaping and only HTTP(S) source
links.

## Person 4: evaluation scenarios and diagnostics

Use temporary catalogs/user stores and boundary mocks for deterministic tests;
do not treat mocked provider data as live provider correctness. Core scenarios:

1. underspecified search -> necessary clarification -> refined search with one
   changed constraint and the rest preserved;
2. saved preference survives reopening the store; one-turn origin/mode override
   does not overwrite it;
3. select a recurring shift, resolve ambiguity, preview exactly, confirm only
   through the trusted endpoint, and reopen persistence;
4. travel succeeds while weather fails and vice versa, with bounded calls and
   retained partial success;
5. hard travel/weather filters exclude unverified occurrences and relaxation
   happens only after explicit agreement;
6. malicious publisher instructions remain inert, stale references clarify,
   replayed/expired approvals fail, and sessions/CSRF boundaries hold;
7. refresh preserves IDs, empty successful source runs count as success,
   failures preserve prior success, partial failure is reported, overlapping
   refreshes are blocked, and readers can use committed rows;
8. online, hybrid, borough-only, explicit departure-time, no-route, and
   outside-forecast-window travel/weather wording, including unknown fields remaining unknown rather than zero.

Diagnostics available in the development view: turn/workflow action, model call
count/latency, validation errors, per-tool success/error/timeout and elapsed time,
search/publisher/provider notes, overall elapsed time, and termination
(`completed`, `clarification_required`, `approval_required`, or
`recoverable_error`). `/api/health` reports catalog, ranker, interpreter,
publisher verification, maps-key presence, demo outage mode, and startup time.
`/api/freshness` reports per-source last attempt/success, stale-over-24h state,
and partial failure.

Privacy constraints for logs/evaluation artifacts: do not record API keys,
approval tokens, chain-of-thought/full prompts, private calendar contents, or
precise personal origins. The backend redacts origin and calendar text fields
in interpretation traces, but raw user chat is still visible in the local demo
transcript.

Offline verification commands:

```bash
.venv/bin/python -m unittest discover -s tests
.venv/bin/python tests/check_integration.py
```

Optional user-initiated live checks are documented in `README.md`; do not run
paid provider calls or activate the cron example as part of offline evaluation.
