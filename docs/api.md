# Local server API and frontend contract

This document is the integration contract for the browser frontend. The backend
is a local, single-user demo server, not production multi-user infrastructure.

## State model

There are three different kinds of state:

| State | Where it lives | Survives server restart? | Notes |
|---|---|---:|---|
| Browser session | Server memory | No | Identified by `session_id` and paired with a CSRF token. |
| Chat/search state | Server memory | No | Separate for each `chat_id`; includes transcript, current result mapping, pending clarifications, and pending preview. |
| Preferences, feedback, calendar | `data/users.sqlite` | Yes | Shared across all chats for the local user. |

After a server restart, old `session_id` and `chat_id` values are invalid. On a
403 response, create a new session and continue. Saved preferences, feedback,
and calendar entries remain, but old in-memory chats and result references do
not.

A default chat is created with each browser session. Clients should still track
the current `chat_id` explicitly.

## Required request pattern

Create a session first:

```js
const session = await fetch('/api/session', {
  method: 'POST',
  headers: {'Content-Type': 'application/json'},
  body: '{}'
}).then(r => r.json());
// session.session_id and session.csrf_token
```

Then:

- Put `session_id`, and usually `chat_id`, in the query string for GET requests.
- Put `session_id`, and usually `chat_id`, in the JSON body for POST requests.
- Send the CSRF token in `X-CSRF-Token` for every POST except `/api/session`.

Non-200 responses normally contain `{ "error": "reason" }`. A 403 means the
session or CSRF token is invalid.

## Endpoint overview

### Public/status endpoints

| Method and path | Purpose |
|---|---|
| `GET /` | Returns the self-contained demo HTML page. |
| `GET /api/health` | Backend, catalog, interpreter, ranker, and provider configuration status. |
| `GET /api/subway-stations` | Subway-station choices for the origin preference picker. |
| `GET /media/...` | Locally saved event/venue/host media only; arbitrary static-file serving is intentionally not provided. |

### Session and chat endpoints

| Method and path | Session + CSRF? | Purpose |
|---|---|---|
| `POST /api/session` | No | Create a browser session and default chat. |
| `GET /api/chats` | Session only | List chats in this browser session. |
| `POST /api/chats` | Yes | Create another chat. |
| `GET /api/chat/transcript` | Session only | Recent plain-text user/assistant turns for one chat. |
| `POST /api/chat` | Yes | Main conversational endpoint: search, refinement, preferences, feedback, calendar proposals, travel/weather. |
| `POST /api/reset` | Yes | Clear current chat state; does not delete durable preferences, feedback, or calendar entries. |

The transcript endpoint returns only plain text. It does not reconstruct rich
cards, buttons, provider details, or pending previews after a reload.

### Preferences, picks, and feedback endpoints

| Method and path | Session + CSRF? | Purpose |
|---|---|---|
| `GET /api/preferences` | Session only | Read all saved preferences. |
| `POST /api/preferences` | Yes | Update and/or clear saved preferences. |
| `POST /api/picks` | Yes | Build Today's picks from the saved profile outside any one chat. |
| `POST /api/feedback` | Yes | Like, dismiss, unlike, or undismiss one currently displayed occurrence. |

There is no endpoint that lists all saved feedback.

### Calendar endpoints

| Method and path | Session + CSRF? | Purpose |
|---|---|---|
| `GET /api/calendar` | Session only | List saved calendar entries. |
| `POST /api/calendar/propose_add` | Yes | Prepare adding one displayed occurrence; creates a preview, not a write. |
| `POST /api/calendar/propose_remove` | Yes | Prepare removing one saved entry; creates a preview, not a write. |
| `GET /api/calendar/preview` | Session only | Read the exact pending preview for display. |
| `POST /api/calendar/confirm` | Yes | Commit the exact preview after the user clicks Confirm. |
| `POST /api/calendar/cancel` | Yes | Invalidate the preview without changing the calendar. |

Manual busy periods, edits, removals, and undo can also be initiated
conversationally through `POST /api/chat`. There is intentionally no direct
public calendar-create/edit/delete endpoint.

### Catalog status endpoints

| Method and path | Session + CSRF? | Purpose |
|---|---|---|
| `GET /api/freshness` | Session only | Per-source refresh status and staleness. |
| `GET /api/refresh` | Session only | Current refresh-task state. |
| `POST /api/refresh` | Yes | Start the same catalog refresh path used by the operator, with Gemini enrichment disabled. |

The refresh runner uses a lock beside the database to prevent overlapping
writers. Starting a refresh is an operational action and may take minutes.

## `POST /api/chat` response shape

Every normal response has some subset of this shape:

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

Field rules:

- `message` is the authoritative user-facing answer. Render it as plain text
  and preserve line breaks.
- `needs_clarification` means the backend needs an answer before continuing; it
  is not an error.
- `events` contains cards in backend result order.
- `applied` contains the validated search constraints actually used. It is
  display/debug information, not a state mutation mechanism.
- `diagnostics` explains unknown data, provider failures, and publisher
  verification outcomes.
- `relaxation` is only a proposed question; it has not been applied. Send the
  user's answer through `/api/chat` rather than changing filters client-side.
- `proposal` means a calendar preview is pending. Fetch `/api/calendar/preview`
  before showing Confirm/Cancel controls.
- `trace` is bounded development diagnostics. It is redacted but is not normal
  user UI.

A search `applied` object normally looks like:

```json
{
  "query": "park cleanup",
  "filters": {"boroughs": ["Brooklyn"], "date_from": "2026-12-05"},
  "filter_sources": {"boroughs": {"source": "current_instruction", "turn": 1}},
  "origin": "[redacted]",
  "origin_configured": true,
  "method": "public transit",
  "soft_preferences": []
}
```

Supported filters include `date_from`, `date_to`, `weekdays` (Monday = 0),
`start_time_from`, `start_time_to`, `boroughs`, `location`, `attendance_mode`,
`setting`, `include_unknown_setting`, `max_travel_minutes`,
`max_precipitation_probability`, and `avoid_calendar_conflicts`.

## Event cards and occurrences

Important card fields include:

- `title`, `description`, `organizer`, `event_type`, `borough`
- `display_location`, `venue_name`, `street_address`, `location_text`
- `resolved_attendance_mode`: usually the best attendance label (`online`,
  `in_person`, or `hybrid`)
- `setting`: `indoor`, `outdoor`, or null; `setting_label` is safe for display
- `start_date`, `start_time`, `end_date`, `end_time`, `timezone`
- `travel_minutes`: null means unknown/not checked, never zero minutes
- `precipitation_probability`: null means unknown/not checked, never 0%
- `weather`: optional structured forecast/status object
- `source_urls` and `registration_url`: validated HTTP/HTTPS links or null
- `occurrence_count` and nested `occurrences`

A card can group several date/time rows. Nested occurrence objects carry the
exact occurrence's schedule, location, links, provider facts, and integer
`event_id`. Use the nested occurrence ID when the user acts on a specific row;
do not use the parent card's representative ID.

The backend resolves conversational references in backend display order. "Event
2" means the second top-level card; "row 2" or "the second shift" means the
second flattened occurrence row. Reordering, hiding, or paginating rows can make
those references confusing.

## Weather and travel values

Card/occurrence weather may be successful:

```json
{
  "status": "ok",
  "conditions": "Cloudy",
  "temperature": {"degrees": 48.2, "unit": "FAHRENHEIT"},
  "precipitation": {"probability": {"percent": 20}},
  "forecast_start": "ISO interval start",
  "forecast_end": "ISO interval end"
}
```

or may carry an explicit non-ok status such as `not_applicable_online`,
`location_unavailable`, `time_unavailable`, `outside_forecast_window`,
`location_not_found`, `forecast_unavailable`, `timeout`, `invalid_arguments`,
or `provider_error` with an `error_code` such as `missing_key`.

Display rules:

- The forecast covers the event start-hour interval only.
- It is not a cancellation prediction.
- Absent detail fields are unknown, not zero.
- Travel is a duration estimate only, not directions, a transit schedule, or an
  arrive-by calculation.
- Travel and weather are independent; one can succeed while the other fails.

A standalone `/api/chat` travel/weather answer can include a structured
`travel_weather` object with `occurrence_id`, `travel`, and `weather` summaries.
The plain-language `message` remains authoritative.

## Preferences

`GET /api/preferences` returns the preference object directly, possibly `{}`.
Allowed keys:

| Key | Type/value | Meaning |
|---|---|---|
| `interests` | nonempty array of short strings | fallback topics when no current topic exists |
| `borough` | one of the five NYC borough names | saved borough context |
| `borough_enforcement` | `prefer` or `only` | flexible ranking preference versus hard borough filter |
| `origin` | nonempty string | default starting place |
| `transport_mode` | `car`, `public transit`, `walk`, `bike` | default travel method |
| `max_travel_minutes` | nonnegative number | default travel limit |
| `avoid_calendar_conflicts` | boolean | avoid overlapping saved calendar entries |
| `attendance_mode` | `in_person` or `online` | default attendance mode |
| `availability` | `weekends`, `weekday_evenings`, `daytime` | broad default availability window |

`POST /api/preferences` accepts:

```json
{"updates": {"transport_mode": "bike"}, "clears": ["max_travel_minutes"]}
```

`updates` changes keys; omitted keys stay unchanged. `clears` removes keys. If
sending `borough_enforcement`, send `borough` in the same update. Do not send
null inside `updates`; use `clears` instead.

## Feedback

`POST /api/feedback` supports:

- `like` / `unlike`
- `dismiss` / `undismiss`

The event ID must identify an occurrence currently visible to this browser
session. Dismissal requires a stable `action_id`: generate one UUID for one
deliberate dismissal action and reuse that same UUID only if the user explicitly
retries the same action. Silence, closing a card, or choosing another event is
not feedback.

## Calendar proposal and confirmation flow

A proposal can arise conversationally or through `propose_add`/`propose_remove`.
When a response contains a proposal, fetch the exact preview:

```text
GET /api/calendar/preview?session_id=...&chat_id=...&preview_id=...
```

The preview contains `action`, `entry_id`, `before`, `after`, and `conflict`.
Render the exact before/after title, location, local start/end, and source link.
`conflict: true` means overlap; `false` means no overlap was found; `null` means
availability could not be verified or is not relevant. Never treat null as free.

Confirm with:

```json
POST /api/calendar/confirm
{"preview_id": "same-id"}
```

Critical rules:

- Typing "yes" in chat is not authorization.
- Approval tokens never leave the backend.
- Previews expire, are single-use, and are scoped to the chat that created them.
- Expired, reused, stale, cross-session, cross-chat, or mismatched previews fail.
- Do not retry Confirm automatically; show the error and let the user decide.
- Cancel invalidates the preview without writing.

## Required frontend safety rules

- Render all backend, publisher, event, and calendar text as plain text using
  text nodes, `textContent`, or framework escaping. Do not use `innerHTML` for
  external data.
- Render only validated HTTP/HTTPS links; open them in a new tab with
  `rel="noopener noreferrer"`.
- Null/missing means unknown, not zero.
- Never put `GEMINI_API_KEY` or `GOOGLE_MAPS_API_KEY` in frontend code, browser
  storage, URLs, or git.
- Do not automatically retry mutating requests, especially feedback and
  calendar confirmation.
- `session_id` plus the CSRF token are demo bearer credentials, not production
  authentication.

## Interaction states to handle

A frontend should explicitly handle initial session loading, waiting chat turns,
normal answers, clarification questions, result cards, relaxation offers,
calendar previews, recoverable backend errors, transport failures, refresh
progress, and server restarts/session expiry.
