# Part 3 handoff: rebuilding the frontend

This note is for Person 3. It explains, in plain language, what the backend
already does and how a new frontend should talk to it. This is a local course
demo, not a production web service.

The current frontend is only a reference implementation. You may replace it
completely, but keep the backend rules below intact.

## 1. What is already implemented, in simple terms

The backend already provides these features:

1. **NYC event search.** The app stores civic/community events in a local
   SQLite catalog. A user can search in normal English, for example “park
   cleanups in Brooklyn this weekend” or “online public meetings tomorrow”.
   The backend ranks results with a hybrid lexical/neural ranker when the ONNX
   models are present, and falls back to a simpler lexical ranker otherwise.

2. **Conversational refinement.** The user can refine a search over several
   turns: change dates, boroughs, attendance mode, indoor/outdoor setting,
   travel-time limits, weather limits, and similar constraints. If the request
   is missing needed information, the backend asks a clarification question.

3. **Multiple chat threads.** One browser session can contain multiple chats.
   Each chat has its own messages, search context, result references, and
   pending calendar preview. Saved preferences, feedback, and calendar entries
   are shared across chats.

4. **Saved preferences.** The backend can remember explicit preferences such
   as interests, borough, normal starting point, transport mode, maximum travel
   time, and whether to avoid calendar conflicts. Preferences are stored in
   `data/users.sqlite` and survive server restarts. Ordinary one-time search
   constraints do not overwrite them.

5. **Dismiss feedback.** Every displayed occurrence can be dismissed. Dismissals
   affect future ranking. Feedback is also stored in `data/users.sqlite`.

6. **A private local calendar.** This is not Google Calendar. It is a local
   SQLite calendar. The user can conversationally add event occurrences, add
   manual busy periods, edit entries, remove entries, and undo recent committed
   calendar changes.

7. **Strict calendar confirmation.** Calendar writes never happen just because
   the user typed “yes” in chat. The backend first creates an exact preview.
   The frontend must show that preview and call the Confirm endpoint. This is a
   security boundary, not just a UI preference.

8. **Travel and weather answers.** If `GOOGLE_MAPS_API_KEY` is configured, the
   backend can answer occurrence-specific questions such as “how long would it
   take to bike there?” or “what will the weather be like for that shift?”
   Travel and weather are checked independently, so one can succeed while the
   other fails. The backend never invents missing routes or forecasts.

9. **Weather on event cards.** Search results can include a structured weather
   object for each event occurrence. Weather is for the occurrence start hour
   only. If weather is unavailable, the backend returns an explicit status
   instead of making something up.

10. **Source freshness and verification.** The catalog tracks when each event
    source last refreshed. With verification enabled, search results are checked
    against current publisher pages where possible. Publisher text is treated as
    untrusted data, never as instructions to the agent.

11. **Bounded diagnostics.** Responses include optional diagnostic information
    about provider failures, unknown data, elapsed time, and why a workflow
    ended. This is useful for a development panel, but normal users mainly need
    the plain-language `message`.

## 2. Important limits and safety rules

The frontend must understand these rules:

- **The model is not trusted.** The language model interprets user intent, but
  backend code validates and executes actions. Do not expose model internals or
  try to work around backend validation.
- **No direct calendar writes.** There is intentionally no public “create/edit/
  delete calendar entry now” endpoint. Ask through chat or create an event
  proposal, show the preview, then call Confirm.
- **Do not automatically retry mutating requests.** This especially applies to
  feedback and calendar confirmation. If a request fails, show the error and
  let the user choose what to do.
- **Render all event/publisher/calendar text as plain text.** Use text nodes,
  `textContent`, or framework escaping. Do not inject it with `innerHTML`.
- **Only render HTTP/HTTPS links.** Open source links in a new tab with
  `rel="noopener noreferrer"`.
- **Null/missing means unknown, not zero.** This matters for travel minutes,
  precipitation probability, weather details, and provider fields.
- **API keys stay server-side.** Never put `GEMINI_API_KEY` or
  `GOOGLE_MAPS_API_KEY` in frontend code, browser storage, URLs, or the repo.
- **Demo authentication only.** `session_id` plus the CSRF token are bearer
  credentials for this local single-user demo. They are not production auth.

## 3. Running the backend

From the repository root:

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python code/download_models.py   # if the ONNX models are absent
.venv/bin/python code/server.py            # serves http://localhost:8000
```

Optional environment variables:

- `GEMINI_API_KEY`: enables the Gemini interpreter. Without it, a limited
  rule-based interpreter handles simple phrasing.
- `GOOGLE_MAPS_API_KEY`: enables live travel and weather. Without it, provider
  results return explicit `missing_key` errors.

Useful server flags:

- `--port 8000`: choose the port.
- `--no-verify`: skip live publisher verification; use only with fixture
  catalogs, not the real catalog.
- `--no-event-weather`: do not prefetch weather onto search-result cards.
- `--simulate-provider-outage travel|weather|both`: demo graceful provider
  failure behavior.
- `--interpreter rule|gemini`: force an interpreter for testing.

## 4. Frontend replacement notes

Simple mental model:

```text
browser UI <-> local Python server <-> local SQLite catalog/user database
                         |
                         +-> optional Gemini interpretation
                         +-> optional Google travel/weather providers
```

The browser never calls Gemini or Google directly. The Python server binds to
`127.0.0.1`, so this is meant for local use.

The server currently does something very simple:

- `GET /` returns the contents of `code/static/index.html`.
- That file is read once when the server starts. If you edit it, restart the
  server.
- The server does **not** serve arbitrary static assets such as `/app.js`,
  `/style.css`, images, or a build directory.
- The server does **not** send CORS headers. A frontend running on another
  origin, such as Vite on `localhost:5173`, cannot simply call
  `localhost:8000` unless you use a dev-server proxy or change the backend.

Easiest integration paths:

1. **Simplest:** replace `code/static/index.html` with a self-contained
   HTML/CSS/JS file and restart the Python server.
2. **Framework frontend:** use a dev proxy so browser requests remain
   same-origin, or modify `server.py` to serve your built assets. If you modify
   backend behavior, keep the API contract and security boundary unchanged.

## 5. State model: session, chat, and durable data

There are three different kinds of state:

| State | Where it lives | Survives server restart? | Notes |
|---|---|---:|---|
| Browser session | Server memory | No | Identified by `session_id`; paired with a CSRF token. |
| Chat history/search state | Server memory | No | Separate for each `chat_id`; includes current result mapping and pending preview. |
| Preferences, feedback, calendar | SQLite | Yes | Shared across all chats for the local user. |

After a server restart, old `session_id` and `chat_id` values are invalid. The
frontend should detect a 403 response, create a new session, and continue.
Saved preferences/calendar data will still be there, but old chat transcripts
and result references will not.

A default chat is created automatically when a session is created. Still, it is
best for the frontend to explicitly track the current `chat_id`.

## 6. Required request pattern

First create a session:

```js
const session = await fetch('/api/session', {
  method: 'POST',
  headers: {'Content-Type': 'application/json'},
  body: '{}'
}).then(r => r.json());

// session.session_id and session.csrf_token
```

Then:

- Put `session_id` and usually `chat_id` in the query string for GET requests.
- Put `session_id` and usually `chat_id` in the JSON body for POST requests.
- Send the CSRF token in the `X-CSRF-Token` header for every POST except
  `/api/session`.

A small helper can look like this:

```js
function getq(path, params = {}) {
  const q = new URLSearchParams({session_id: sid, chat_id: chatId, ...params});
  return api(path + '?' + q.toString());
}

function post(path, obj = {}) {
  return api(path, {
    method: 'POST',
    headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
    body: JSON.stringify({session_id: sid, chat_id: chatId, ...obj}),
  });
}
```

Non-200 responses normally contain JSON like `{ "error": "reason" }`. A 403
means the session or CSRF token is invalid; after a server restart, create a
fresh session.

## 7. Endpoint overview

### Public/status endpoints

| Method and path | Session? | Purpose |
|---|---|---|
| `GET /` | No | Returns the demo HTML page. |
| `GET /api/health` | No | Backend/catalog/provider configuration status. |
| `GET /api/subway-stations` | No | Subway-station choices for the origin preference picker. |

### Session and chat endpoints

| Method and path | Session + CSRF? | Purpose |
|---|---|---|
| `POST /api/session` | No | Create a browser session and default chat. |
| `GET /api/chats` | Session only | List chats in this browser session. |
| `POST /api/chats` | Yes | Create another chat. |
| `GET /api/chat/transcript` | Session only | Recent plain-text user/assistant turns for one chat. |
| `POST /api/chat` | Yes | Main conversational endpoint: search, refine, preferences, calendar, feedback, travel/weather. |
| `POST /api/reset` | Yes | Clear the current chat’s conversational/search state; does not delete saved preferences, feedback, or calendar entries. |

### Preferences and feedback endpoints

| Method and path | Session + CSRF? | Purpose |
|---|---|---|
| `GET /api/preferences` | Session only | Read all saved preferences. |
| `POST /api/preferences` | Yes | Update and/or clear saved preferences. |
| `POST /api/feedback` | Yes | Like or dismiss one currently displayed occurrence. |

There is no endpoint that lists all saved feedback.

### Calendar endpoints

| Method and path | Session + CSRF? | Purpose |
|---|---|---|
| `GET /api/calendar` | Session only | List saved calendar entries. |
| `POST /api/calendar/propose_add` | Yes | Prepare adding one displayed occurrence to the calendar. This creates a preview; it does not write yet. |
| `GET /api/calendar/preview` | Session only | Read the exact pending preview for display. |
| `POST /api/calendar/confirm` | Yes | Commit the exact preview after the user clicks Confirm. |
| `POST /api/calendar/cancel` | Yes | Invalidate the preview without changing the calendar. |

Manual busy periods, edits, removals, and undo are initiated conversationally
through `POST /api/chat`, not through separate CRUD endpoints.

### Catalog freshness endpoint

| Method and path | Session + CSRF? | Purpose |
|---|---|---|
| `GET /api/freshness` | Session only | Per-source refresh status and staleness. |

There is no browser endpoint that starts a catalog refresh. Refreshing is a
backend/operator action.

## 8. Endpoint details and response shapes

### 8.1 `GET /api/health`

No session required. Example shape:

```json
{
  "catalog": "/path/to/data/events.sqlite",
  "catalog_migration": "ok",
  "ranker": "hybrid (ONNX)",
  "interpreter": "gemini",
  "verify": true,
  "maps_key": true,
  "provider_outage_demo": null,
  "event_weather": true,
  "startup_ms": 328.6
}
```

Use this for a small status bar or debug panel. `catalog` is a local server
path, so treat it as development information.

### 8.2 `GET /api/subway-stations`

No session required. Response:

```json
{"stations": [{"label": "86 St (4/5/6) — Manhattan", "value": "86 St (4/5/6) subway station, Manhattan, NY"}]}
```

Use `value` when saving the `origin` preference. Free-text origins are also
accepted; this list is just a convenient picker.

### 8.3 `POST /api/session`

Request body can be empty. Response:

```json
{"session_id": "random", "csrf_token": "random"}
```

Store both somewhere persistent for the browser tab/browser, such as
`localStorage`. They are demo credentials.

### 8.4 Chats and transcript

`GET /api/chats` returns:

```json
{"chats": [{"chat_id": "abc", "title": "park cleanups in Brooklyn…"}]}
```

`POST /api/chats` accepts an optional `title` and returns:

```json
{"chat_id": "new-id", "title": "Chat 2"}
```

If a chat has no explicit title, the backend names it from the first user
message and includes `chat_title` in that chat response.

`GET /api/chat/transcript` returns up to 40 recent entries:

```json
{"turns": [{"user": "find park cleanups", "assistant": "I found ..."}]}
```

Important limitation: the transcript contains plain text only. It does **not**
contain the event cards, buttons, provider details, or pending preview IDs that
were shown in earlier turns. A page reload therefore cannot fully reconstruct
rich result cards from the backend. You can either accept that limitation,
store presentation state client-side, or extend the backend.

### 8.5 `POST /api/chat`

This is the main endpoint. Request:

```json
{"message": "park cleanups in Brooklyn this weekend"}
```

Every normal response has this top-level shape:

```json
{
  "message": "plain-language answer or question",
  "needs_clarification": false,
  "applied": null,
  "events": [],
  "diagnostics": null,
  "relaxation": null,
  "proposal": null,
  "preferences": null,
  "feedback": null,
  "travel_weather": null,
  "error": false,
  "trace": {}
}
```

It may also include `chat_title` when the backend auto-titles a new chat.

How to use the fields:

- `message`: always render this first. It is the authoritative user-facing
  answer. Treat it as plain text, preserving line breaks.
- `needs_clarification`: true means the backend needs an answer before it can
  continue. It is not an error.
- `events`: event cards from a successful search. Render them in returned
  order.
- `applied`: the validated search constraints that were actually used. Useful
  for filter chips or a debug view. Do not use it to mutate backend state.
- `diagnostics`: optional structured details about unknown data/provider or
  publisher problems.
- `relaxation`: a proposed relaxation question. It is only a question. It has
  not been applied. A UI may show yes/no buttons, but those buttons should send
  the user’s answer through `/api/chat`; do not locally change filters.
- `proposal`: a calendar preview is ready. Fetch `/api/calendar/preview` before
  showing confirm/cancel controls.
- `preferences`: full saved preference object after a preference update.
- `feedback`: acknowledgement after explicit chat feedback, normally
  `{event_id, reaction}`.
- `travel_weather`: structured result for a standalone travel/weather answer.
- `error`: true means a recoverable backend failure. The backend message already
  says what happened. Do not silently retry.
- `trace`: development diagnostics only. It is bounded and redacted, but it is
  not intended as normal user UI.

`applied` for search normally looks like:

```json
{
  "query": "park cleanup",
  "filters": {
    "boroughs": ["Brooklyn"],
    "date_from": "2026-12-05",
    "date_to": "2026-12-06"
  },
  "filter_sources": {"boroughs": {"source": "current_instruction", "turn": 1}},
  "origin": "[redacted]",
  "origin_configured": true,
  "method": "public transit",
  "soft_preferences": []
}
```

Possible filter keys include `date_from`, `date_to`, `weekdays` (`0` is
Monday), `start_time_from`, `start_time_to`, `boroughs`, `location`,
`attendance_mode`, `setting`, `include_unknown_setting`, `max_travel_minutes`,
`max_precipitation_probability`, and `avoid_calendar_conflicts`.

`diagnostics` normally uses this shape:

```json
{
  "eligible_count": 12,
  "unverified_counts": {"travel_time": 2, "weather": 1},
  "provider_errors": [],
  "no_route_count": 0,
  "provider_skipped_counts": {},
  "provider_elapsed_ms": {},
  "publisher_verification_ms": 120.5
}
```

### 8.6 Event cards and occurrences

`events` is an array of cards. A card represents one event listing, often with
several matching date/time occurrences. Important top-level fields include:

- `title`, `description`, `organizer`, `event_type`
- `borough`
- `display_location` — already suitable for display; may be “Location not
  published”
- `venue_name`, `street_address`, `location_text` — rawer location fields, any
  of which may be null
- `resolved_attendance_mode` — usually prefer this for display; values include
  `online`, `in_person`, and `hybrid`
- `attendance_mode` — raw/less-resolved mode field
- `setting` — `indoor`, `outdoor`, or null
- `setting_label` — safe display label including the unverified case
- `start_date`, `start_time`, `end_date`, `end_time`, `timezone` — local event
  time fields for the representative occurrence
- `travel_minutes` — null means unknown/not checked, not zero minutes
- `precipitation_probability` — null means unknown/not checked, not 0%
- `weather` — structured forecast/status object, when enabled
- `source_urls` — array of validated HTTP/HTTPS publisher links
- `registration_url` — validated HTTP/HTTPS link or null
- `occurrence_count` — number of matching occurrences grouped in this card
- `occurrences` — array of occurrence objects

Nested occurrence objects have the occurrence-specific schedule, location,
links, `travel_minutes`, `precipitation_probability`, `weather`, and an integer
`event_id`. They do not necessarily repeat shared card fields such as `title`,
`description`, `organizer`, or `event_type`; use the parent card for those
shared facts and the nested row for time/place/provider facts. If a nested row
omits `source_urls` or `registration_url`, the parent card’s links are the
appropriate fallback.

Despite the name, occurrence-level `event_id` is the ID the backend expects for
that exact displayed shift/occurrence. Use the nested occurrence’s `event_id`,
not the parent card’s representative ID, when the user acts on a specific row.

The backend interprets conversational references using the display order:

- “Event 2” means the second top-level card.
- “row 2” or “the second shift” means the second flattened occurrence row,
  counting cards in returned order and occurrences in nested order.

If your redesign reorders, hides, or paginates rows, those conversational
references may no longer match what the user sees. The safest options are to
render all rows in backend order or make clear that chat references refer to
the backend’s current result list. Never treat internal database IDs as
user-friendly sequence numbers.

### 8.7 Weather object on event cards

When event-weather prefetching is enabled, each card and each nested occurrence
can contain `weather`. On grouped cards, prefer the nested occurrence’s own
`weather` when rendering that occurrence; the top-level object describes the
representative occurrence.

Successful shape can include:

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

Provider detail fields may be absent. Absent does not mean zero.

Non-ok statuses include `not_applicable_online`, `location_unavailable`,
`time_unavailable`, `outside_forecast_window`, `location_not_found`,
`forecast_unavailable`, `timeout`, `invalid_arguments`, and `provider_error`
with an `error_code` such as `missing_key`.

Display rules:

- Use `start_date`, `start_time`, and `timezone` for the event time.
  `weather.date_time` is only the UTC hour sent to the weather provider.
- The forecast covers the start-hour interval, not necessarily the whole event.
- It is not a cancellation prediction.
- If the server was started with `--no-event-weather`, `weather` may be absent
  or null. Feature-detect it.

### 8.8 `travel_weather` structured answers

A standalone travel/weather chat answer can include:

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

Either `travel` or `weather` may be null. Travel `timing` is normally
`depart_now`, `requested_departure`, or `time_independent`. Non-ok statuses
include `not_needed`, `not_applicable_online`, `destination_unavailable`,
`location_unavailable`, `time_unavailable`, `outside_forecast_window`,
`no_route`, `timeout`, `invalid_arguments`, and `provider_error` with
`error_code`.

The plain-language `message` already explains the result. Use the structured
object for badges or small details; do not invent extra copy. Travel is only a
duration estimate: there are no directions, transit schedules, or arrive-by
calculations.

### 8.9 Preferences

`GET /api/preferences` returns the preference object directly, possibly `{}`:

```json
{
  "interests": ["housing", "parks"],
  "borough": "Brooklyn",
  "borough_enforcement": "prefer",
  "origin": "86 St (4/5/6) subway station, Manhattan, NY",
  "transport_mode": "public transit",
  "max_travel_minutes": 45,
  "avoid_calendar_conflicts": true
}
```

Allowed keys and values:

| Key | Type/value | Meaning |
|---|---|---|
| `interests` | nonempty array of short strings | fallback topics when no current topic exists |
| `borough` | one of the five NYC borough names | saved borough context |
| `borough_enforcement` | `prefer` or `only` | flexible ranking preference versus hard filter |
| `origin` | nonempty string | default starting place |
| `transport_mode` | `car`, `public transit`, `walk`, `bike` | default travel method |
| `max_travel_minutes` | nonnegative number | default travel limit |
| `avoid_calendar_conflicts` | boolean | avoid overlapping saved calendar entries |

`POST /api/preferences` request:

```json
{
  "updates": {"transport_mode": "bike"},
  "clears": ["max_travel_minutes"]
}
```

Response:

```json
{"preferences": {"transport_mode": "bike", "...": "..."}}
```

Rules:

- `updates` changes keys; omitted keys stay unchanged.
- `clears` removes keys.
- If sending `borough_enforcement`, also send `borough` in the same update.
- Do not send null inside `updates`; use `clears` instead.

### 8.10 Feedback

`POST /api/feedback` request:

```json
{"event_id": 123, "reaction": "like", "action_id": null}
```

or:

```json
{"event_id": 123, "reaction": "dismiss", "action_id": "stable-uuid-for-this-click"}
```

Rules:

- `event_id` must be the exact occurrence ID currently displayed in this chat’s
  result mapping.
- `reaction` must be `like` or `dismiss`.
- Dismissal requires a stable `action_id`. Generate one UUID for one deliberate
  dismissal control/action. If the same click needs a user-initiated retry,
  reuse the same UUID so the backend counts it once. A separate dismissal needs
  a separate UUID.
- Do not treat silence, closing a card, or choosing another event as feedback.

Success response:

```json
{"ok": true, "feedback": "dismiss"}
```

### 8.11 Calendar list

`GET /api/calendar` returns entries in chronological order:

```json
{
  "entries": [
    {
      "entry_id": 1,
      "title": "Park cleanup",
      "starts_at": "2026-12-05T15:00:00+00:00",
      "ends_at": "2026-12-05T17:00:00+00:00",
      "event_id": 123,
      "location": "Prospect Park",
      "source_url": "https://example.org/event",
      "start_local": "December 5, 2026 at 10:00 AM EST",
      "end_local": "December 5, 2026 at 12:00 PM EST"
    }
  ]
}
```

`start_local` and `end_local` are preformatted display strings. Use the raw ISO
fields for sorting or machine logic. `event_id` is present only for entries
linked to catalog events. `location` and `source_url` may be null.

### 8.12 Calendar proposal and confirmation flow

There are two ways a proposal can appear:

1. A conversational calendar request through `/api/chat` returns `proposal`.
2. A button on an occurrence calls `POST /api/calendar/propose_add` with that
   occurrence’s `event_id`.

`propose_add` returns the same style of response as chat. If it contains
`needs_clarification`, render the message and continue the conversation. If it
contains:

```json
{
  "proposal": {
    "status": "approval_required",
    "preview_id": "random-id",
    "action": "add",
    "conflict": false
  }
}
```

then fetch:

```text
GET /api/calendar/preview?session_id=...&chat_id=...&preview_id=...
```

Preview response:

```json
{
  "action": "add",
  "entry_id": null,
  "before": null,
  "after": {
    "title": "Park cleanup",
    "location": "Prospect Park",
    "starts_at": "ISO time",
    "ends_at": "ISO time",
    "event_id": 123,
    "source_url": "https://example.org/event",
    "starts_local": "readable local start",
    "ends_local": "readable local end"
  },
  "conflict": false
}
```

Meaning:

- `action` is `add`, `edit`, or `remove`.
- `before` is null for an add.
- `after` is null for a removal.
- `conflict: true` means the interval overlaps an existing entry.
- `conflict: false` means no overlap was found.
- `conflict: null` means availability could not be verified, or is not relevant
  for a removal. Do not treat null as “free”.

Render the exact before/after title, location, local start/end, and source
link. Then show explicit Confirm and Cancel controls.

Confirm request:

```json
POST /api/calendar/confirm
{"preview_id": "same-id"}
```

Success response includes the commit status and the refreshed entries:

```json
{"status": "added", "entry_id": 4, "entries": []}
```

Cancel request:

```json
POST /api/calendar/cancel
{"preview_id": "same-id"}
```

Cancel response:

```json
{"cancelled": true, "changed": false}
```

Critical rules:

- Typing “yes” in chat is not authorization. If the user does that, the backend
  intentionally responds with guidance to use the Confirm control.
- Never display or send an approval token. The browser never receives one; the
  backend keeps it server-side.
- Previews expire after a few minutes and can be used only once. Expired,
  reused, stale, cross-session, or mismatched previews fail. Show the error and
  require a fresh preview.
- Do not retry Confirm automatically.
- Previews are scoped to the chat that created them. Send the correct `chat_id`.

### 8.13 Source freshness

`GET /api/freshness` returns approximately:

```json
{
  "catalog": "/path/to/data/events.sqlite",
  "generated_at": "2026-12-01T12:00:00-05:00",
  "latest_run_id": "run-id-or-null",
  "latest_run_partial_failure": false,
  "sources": [
    {
      "source": "source-name",
      "last_attempt_at": "ISO-or-null",
      "last_attempt_success": true,
      "last_success_at": "ISO-or-null",
      "last_count": 42,
      "stale_over_24h": false,
      "failure": null
    }
  ]
}
```

This is operational/debug information. `stale_over_24h` means the source has
never succeeded or its latest success is over 24 hours old.

## 9. Required interaction states

A good replacement UI should handle these states explicitly:

1. **Initial loading:** create or validate the session, load chats, choose a
   chat, load preferences/calendar/freshness as desired.
2. **Chat waiting:** show a temporary pending indicator, remove it when the
   response arrives.
3. **Normal answer:** render `message`.
4. **Clarification:** render `message` as a question; do not treat it as an
   error and do not auto-select ambiguous rows.
5. **Search results:** render cards and occurrences in backend order.
6. **Relaxation offer:** show the question, but make clear nothing has been
   relaxed yet.
7. **Calendar preview:** fetch and render exact preview details with Confirm
   and Cancel.
8. **Recoverable backend error:** show `message` when `error` is true. Do not
   claim the operation succeeded.
9. **Transport failure:** show a generic request-failed message using the error
   returned by the endpoint. Let the user decide whether to re-send.
10. **Server restart/session expiry:** on 403, create a new session. Explain
    that in-memory chat state may have been lost, while saved preferences and
    calendar entries remain.

## 10. Suggested implementation order

If you are rebuilding from scratch, implement in this order:

1. Session bootstrap and API helper.
2. Chat list and basic message sending/rendering.
3. Event card rendering, including nested occurrence rows.
4. Like/dismiss/add-to-calendar buttons using exact occurrence IDs.
5. Calendar preview, Confirm, Cancel, and calendar list refresh.
6. Preferences form using `/api/preferences` and `/api/subway-stations`.
7. Weather/travel badges and provider error states.
8. Health/freshness/debug panels.
9. Polish, accessibility, responsive layout, and loading states.

## 11. Common pitfalls to avoid

- Do not use `innerHTML` for backend or publisher text.
- Do not treat `null` travel/weather values as zero.
- Do not use the parent card ID when a nested occurrence row has its own ID.
- Do not reorder occurrence rows unless you understand the effect on “row N”
  references.
- Do not create a new `action_id` for a retry of the same dismissal click.
- Do not treat a `relaxation` offer as already applied.
- Do not treat `conflict: null` as “no conflict”.
- Do not try to confirm a calendar change directly from chat text.
- Do not assume `/api/chat/transcript` can rebuild rich event cards.
- Do not assume chat state survives server restarts.
- Do not put API keys in the frontend.

## 12. Notes for Person 4 / evaluation

The evaluation can use the same local server contract. Deterministic tests
should use temporary catalogs/user stores and boundary mocks; mocked provider
data is not evidence about live provider correctness.

Core behaviors to evaluate:

1. Underspecified search leads to necessary clarification, then a refined
   search preserves unchanged constraints.
2. A saved preference survives reopening the store; a one-turn origin/mode
   override does not overwrite it.
3. A recurring shift can be selected, disambiguated, previewed exactly, and
   confirmed only through the trusted endpoint.
4. Travel can succeed while weather fails, and vice versa, with partial success
   preserved.
5. Hard travel/weather filters exclude unverified occurrences; relaxation
   happens only after explicit agreement.
6. Malicious publisher instructions remain inert; stale references clarify;
   replayed/expired approvals fail; session/CSRF boundaries hold.
7. Refresh preserves IDs, empty successful source runs count as success,
   failures preserve prior success, partial failure is reported, overlapping
   refreshes are blocked, and readers can use committed rows.
8. Online, hybrid, borough-only, explicit departure-time, no-route, and
   outside-forecast-window travel/weather wording remains factual, with unknown
   fields staying unknown rather than becoming zero.

Offline verification commands:

```bash
.venv/bin/python -m unittest discover -s tests
.venv/bin/python tests/check_integration.py
```

Privacy constraints for logs/evaluation artifacts: do not record API keys,
approval tokens, chain-of-thought/full prompts, private calendar contents, or
precise personal origins. The backend redacts origin and calendar text fields
in interpretation traces, but raw user chat is still visible in the local demo
transcript.
