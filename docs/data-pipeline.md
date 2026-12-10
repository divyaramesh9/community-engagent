# Data pipeline and storage

The app uses two separate SQLite databases:

| Database | Contents and lifecycle |
|---|---|
| `data/events.sqlite` | Public event catalog. `events` stores normalized occurrences; `event_sources` maps publisher occurrence keys/URLs to event IDs; `source_refresh_status` tracks per-source attempts and successes; `event_enrichment` stores validated cached Gemini metadata. Built and refreshed by `code/scrape_events.py`; read by search. |
| `data/users.sqlite` | Private local-user data. `user_profiles` stores preferences JSON, `event_feedback` stores likes/dismissals, `feedback_actions` makes deliberate dismiss retries idempotent, `calendar_entries` stores confirmed entries, and calendar-approval tables store short-lived previews/history. Created and migrated by `UserStore`. |

Both database paths are gitignored runtime data. The catalog is public event
data; the user store is private local data. Calendar and feedback event IDs are
application-level references across the two databases, so replacing the catalog
with an unrelated rebuild can break those references.

## Sources and refresh path

`code/scrape_events.py` currently reads public listings from:

- NYC Council
- Brooklyn Community Board 17
- Manhattan Community Board 4
- Hope for New York
- New York Cares
- Brooklyn Public Library civic-engagement series
- Bronx River Alliance
- Forest Park Trust
- Hands Off NYC
- Riders Alliance
- NYS Senate

The normal chat path never scrapes. Refresh is a separate operator/browser-status
action:

```bash
.venv/bin/python code/scrape_events.py --db data/events.sqlite --gemini-max-requests 0
```

A lock file beside the database prevents overlapping writers. SQLite WAL mode
lets readers use committed catalog data while a refresh is in progress. Each
source is imported independently: a failed source can leave older rows in place
while successful sources commit new data. The process exits nonzero when any
source fails, even if others imported. `source_refresh_status` records the last
attempt, last success, count, and sanitized failure summary for monitoring; row
`last_checked_at` is only a last-seen timestamp and is not a complete source-run
health signal.

## Event catalog grain

A row in `events` is one scheduled occurrence or shift, including rows retained
with a non-scheduled status. A recurring project can have several rows and one
publisher URL. Search can group several occurrences into one card. A publisher
observation lives in `event_sources`; multiple publishers can point to the same
event.

Important field semantics:

| Field | Meaning and downstream consequence |
|---|---|
| `event_id` | SQLite integer primary key scoped to this catalog. Use the exact occurrence ID for feedback/calendar actions. Rebuilding the catalog can break saved references. |
| `title` | Required publisher listing title, normalized for whitespace. Used in ranking, grouping, display, and live verification; always treated as untrusted text. |
| `description` | Optional publisher excerpt/detail text. Used for ranking and returned with whitespace normalization and a bounded length. Missing or abbreviated text can reduce retrieval quality. |
| `organizer` | Publisher/partner/committee where parsed. Used for lexical ranking, recurring grouping, and source authority. It is not necessarily the physical host. |
| `event_type` | Parser-derived default or title-derived label. Gemini can refine broad labels only when cache validation passes. There is no dedicated event-type filter. |
| `start_date`, `end_date` | NYC-local `YYYY-MM-DD`; start required. Date/weekday filters use the start date. Missing end date does not get invented. |
| `start_time`, `end_time` | Event-local `HH:MM` when published. Used for time filters, grouping, weather, and calendar conflicts. Unknown endpoints remain unknown. |
| `timezone` | Defaults to `America/New_York`. Calendar writes convert local event times into timezone-aware UTC intervals. |
| `status` | Reconciled from publisher observations: authoritative cancellations first, then elapsed events as `past`, inactive sources as `withdrawn`, active scheduled reports as `scheduled`, otherwise `unconfirmed`. Search starts with scheduled rows and can reverify shortlists live. |
| `borough` | Canonical borough only when supported by source configuration, published locality, conservative venue lookup, or source-specific rules. Borough-only text is too coarse for routes/weather. |
| `location_text` | Publisher place string. It may be a venue, address, neighborhood, borough, online indicator, or placeholder. Used for phrase matching and display hints. |
| `venue_name`, `street_address` | Separate structured fields when published or conservatively validated. Used for display, grouping, filtering, routing, and weather when specific enough. |
| `attendance_mode` | `in_person`, `online`, `hybrid`, or null from structured fields/local rules. Search exposes the effective value as `resolved_attendance_mode`. |
| `setting` | `indoor`, `outdoor`, or null. Strict setting filters exclude unknowns unless the user explicitly accepts them. Fully online events have no physical setting. |
| `registration_url` | Validated HTTP/HTTPS registration link when separately published. Publisher source links remain the fallback for signup details. |

## Source mapping, merging, and status reconciliation

The scraper normalizes each source record, computes a source occurrence key,
and then:

1. reuses an existing mapping for the same source/key when present;
2. otherwise attempts a conservative cross-source match using time, title, and
   place evidence;
3. otherwise inserts a new event row.

When several sources describe the same event, non-null fields can fill gaps. A
single-source update can clear stale optional fields for that source. Source
rows record whether they are active, their reported status, and whether the
source is authoritative for that event.

For calendars with a distinct upcoming-events section, disappearance within the
observed date range can mark older mappings inactive. Empty responses do not
establish coverage and therefore do not delete anything.

## Gemini metadata enrichment

Gemini enrichment is optional and separate from interpretation at chat time.
It processes only public publisher/listing data, in batches, and stores proposed
metadata in `event_enrichment` rather than overwriting publisher fields.

The cached-entry fingerprint includes the prompt version and the public listing
fields used as input. Search uses an enrichment row only when:

- the fingerprint still matches the current listing;
- the model matches the cache entry; and
- the proposed value passes deterministic validation/review.

Supported uses include filling missing venue/address fields, refining broad
event types, and supplying attendance/setting labels. Unsupported or unquoted
location inference is rejected. Borough is never supplied by Gemini enrichment.
An inferred facility can be a display fallback, but routing needs independently
supported venue/address evidence.

Enrichment is cache-aware and partially commutative with refresh: completed
batches remain committed, quota/non-retryable errors stop enrichment for that
run, and unchanged events are skipped later. Search reads cached metadata only;
it does not call Gemini for metadata at request time.

## Live verification and search-time checks

Stored data is a starting point, not proof that an occurrence is still available.
When verification is enabled, search checks shortlisted occurrences against
current publisher pages where possible. A result with no verified publisher
source link is excluded and counted in `source_status` diagnostics. Publisher
content remains data, never instructions.

Travel, weather, and calendar-conflict checks are late filters because they are
expensive or private. They execute in rank order only until enough verified
opportunities are found. Missing keys, quota/access failures, and timeouts block
further dependent calls for the remainder of that search where appropriate, while
preserving already verified matches and explicit diagnostics.

## Diagnostic contract

Important diagnostics and their intended interpretation:

| Signal | Meaning | Correct user-facing behavior |
|---|---|---|
| `unverified_counts.borough`, `.location`, `.attendance_mode`, `.start_time` | A requested local requirement could not be established for some candidates reaching that check. | Explain the missing detail; do not claim those events matched or did not exist. |
| `unverified_counts.setting` | Unknown-setting listings would enter a broadened shortlist. | Offer to include them only with explicit approval and label them unverified. |
| `unverified_counts.calendar_conflict` | A shift interval or calendar data needed for conflict checking was unavailable. | Say availability could not be checked; never infer free time. |
| `unverified_counts.source_status` | Publisher verification failed or no usable start/source was available. | Say the occurrence could not be verified; do not claim cancellation. |
| `unverified_counts.travel_time`, `no_route_count` | Travel could not be estimated, or the provider successfully reported no route. | Distinguish unavailable estimates from no-route results. |
| `unverified_counts.weather` | The precipitation forecast could not be checked. | Explain that verification failed; suggest checking closer to the date or relaxing the requirement. |
| `provider_errors`, `provider_skipped_counts` | Provider failures and calls suppressed after systemic failure. | Keep verified matches and explain gaps without exposing credentials or internals. |
| Empty `events` with few diagnostics | No qualifying options in this bounded search; not proof none exist citywide. | Say none were found and ask what requirement to relax. |

## Media pipeline

Event images come only from local files:

1. scraper-downloaded listing images in `data/event_images/`;
2. checked-in venue photos and host logos under `code/static/media/`; or
3. a generated fallback drawing.

`code/fetch_media.py` is the maintenance script for the checked-in media. It
downloads venue photos with author/license metadata and host logos into the
manifest. Nothing hot-links third-party image hosts at request time. The server
uses restrictive content headers for media and does not expose arbitrary static
files.

## Private user data schema

Important `data/users.sqlite` tables:

| Table | Purpose |
|---|---|
| `user_profiles` | One local profile ID plus JSON preferences. The current store expects at most one profile per file. |
| `event_feedback` | Latest like/dismiss reaction per event ID, plus a dismissal count used to hide repeated series consistently. |
| `feedback_actions` | Stable user/action/event/reaction rows that make a deliberate dismissal retry idempotent. |
| `calendar_entries` | Confirmed entries: title, location, timezone-aware UTC start/end, optional catalog event ID and validated source URL. |
| `calendar_proposals` | Short-lived exact pending mutations. Confirmation creates a hashed single-use token server-side. |
| `calendar_history` | Committed mutations used to construct conversational undo proposals. |

Preference keys are conventions inside the JSON object rather than fixed columns.
The supported schema is documented in `docs/api.md`. The backend merges approved
preferences with the current request; the current request wins. A one-time
origin/mode override does not overwrite a saved preference.

## Known data limitations

- Metadata coverage varies widely by publisher and page layout. Missing evidence
  can exclude legitimate matches under strict filters.
- Venue/address extraction is conservative. Borough-only or neighborhood-only
  places are often insufficient for routing/weather.
- Local inference rules trade recall for precision: remote/hybrid cues are
  checked before physical defaults, but inferred labels can still be wrong.
- Live verification can be slow because some publisher feeds require pagination.
- Geocoding, routing, and forecasts add network latency and provider failure
  modes. Results are therefore bounded and diagnostics-oriented rather than
  exhaustive.
- Explicit dismissals affect future results; likes are recorded feedback but do
  not yet drive a rich personalization model.
