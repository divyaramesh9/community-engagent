# Person 1 handoff

This guide covers the NYC civic event data, search, calendar, travel, and weather code. Person 2 can use the interfaces below to connect the text parser and agent workflow. Person 3 can use the result and calendar shapes to build the UI. Person 4 can use the evaluation checklist and publisher listings to validate retrieval.

## Start here by role

| Teammate | Entry point | Dependencies and responsibilities |
|---|---|---|
| Person 2, agent/backend | `EventSearchTools.search_events()`, `UserStore`, and the calendar and Google tools | Load the catalog, ranker, and current user store. Turn requests into query plus filters, merge user preferences, handle diagnostics, and enforce calendar approval. See [search integration](#person-2-search-integration). |
| Person 3, UI | Search response and authenticated calendar handlers | Render verified links, occurrence options, unknown fields, and approval previews. Use selected shift IDs and effective metadata. See [the implementation checklist](#ui-and-agent-implementation-checklist). |
| Person 4, evaluation | Catalog snapshot, publisher URLs, and search tools | Label relevance and metadata at occurrence level. Separate base data from cached labels and live provider results. See [evaluation handoff](#evaluation-handoff). |
| Deployment owner | `python3 code/scrape_events.py` on the serving catalog | Schedule catalog refreshes, track source and Gemini outcomes, retain catalog IDs, and monitor API usage and latency. See [databases and daily refresh](#databases-and-daily-refresh). |

**Read these sections first**

- **Person 2** should start with [Quick start](#quick-start), [Search integration](#person-2-search-integration), and [Calendar, memory, and standalone tools](#calendar-memory-and-standalone-tools).
- **Person 3** should start with the [UI and agent implementation checklist](#ui-and-agent-implementation-checklist) and [Calendar, memory, and standalone tools](#calendar-memory-and-standalone-tools).
- **Person 4** should start with the [Evaluation handoff](#evaluation-handoff), [Snapshot and coverage reference](#snapshot-and-coverage-reference), and [Diagnostic contract](#diagnostic-contract-and-user-follow-ups).
- **Deployment owner** should start with [Databases and daily refresh](#databases-and-daily-refresh), [Google Maps setup](#google-maps-setup-for-live-tool-calls), and [Gemini API setup](#gemini-api-setup).

## Bundle layout

| Path | Contents |
|---|---|
| `person1_handoff_notes.md` | Setup and integration guide. |
| `code/` | Python modules and model downloader. |
| `code/gemini_client.py` | Shared Gemini prompt, API client, publisher detail fetcher, and response and evidence validation. |
| `code/gemini_label_pilot.py` | Optional CSV review script. Run commands from the repository root. |
| `models/` | Place downloaded model files here after extraction. |
| `data/events.sqlite` | Public November 26, 2026 catalog snapshot with 871 scheduled event rows for review. Its event listings can age out. |

If integrating into an existing checkout, keep the Python files together. Keep the existing `data/` directory beside `code/`. The event catalog is `data/events.sqlite`, and the user database is `data/users.sqlite`. The scraper, search, and user store resolve their default database paths from the repository layout, regardless of the working directory. If an earlier bundle created `code/data/`, the corrected code uses the repository-level files. Check either copy for data you need before deleting it. Install dependencies and download the models separately. Copy the included `.gitignore` when integrating into a Git checkout. It excludes local catalogs, model downloads, generated Python files, and credentials. Keep your existing catalog when integrating into a live checkout so saved event IDs still refer to the correct occurrences. The bundled snapshot is for review.

The old starter initializer references `civic_agent.sqlite`. Point teammates to **`data/events.sqlite`** as the canonical catalog. The origin of the previously observed local copy is unconfirmed. If a copy turns up, inspect its tables, row counts and unique records and preserve anything needed before deleting it. This handoff contains no such copy.

## Quick start

Use Python **3.11 or later** and curl. Python 3.11 supports the trailing `Z` in Google forecast timestamps. Run these commands from the repository root.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python code/download_models.py
python code/scrape_events.py
```

The model downloader installs the ONNX weights and tokenizers for all-MiniLM-L6-v2 and ms-marco-MiniLM-L-6-v2. The scraper initializes the event catalog and migrates existing catalogs in place.

### Run the checks

From the project root, run the focused unit checks and the integration check:

```bash
python -m unittest discover -s tests
python tests/check_integration.py
```

`tests/test_unit_checks.py` covers individual behaviors such as calendar approval, Gemini cache invalidation, quota handling, and search filters. `tests/check_integration.py` exercises the workflow across ingestion, search, and calendar approval using temporary databases and simulated publishers and Google responses. Both commands above run offline.

The integration script also has two optional modes. `--models` loads the real ranker against the local event catalog with simulated publisher verification. Run it after downloading models and preparing a catalog with upcoming events. `--live` makes one Google transit request and one weather request using the key configured below.

```bash
python tests/check_integration.py --models models/encoder models/reranker
python tests/check_integration.py --live
```

### Google Maps setup for live tool calls

1. Select or create a project in the [Google Cloud Console](https://console.cloud.google.com/) and link an active Cloud Billing account. Teammates can use keys from an existing team project or configure their own projects. The Python code reads the key from the process environment.
2. In the same project, open the [API Library](https://console.cloud.google.com/apis/library) and enable **Routes API**, **Geocoding API**, and **Weather API**. Routes supplies travel durations. Geocoding converts a location to coordinates, which Weather uses to look up the hourly forecast.
3. In [Credentials](https://console.cloud.google.com/apis/credentials), choose **Create credentials → API key**, or open the team's existing key. Under **API restrictions**, choose **Restrict key**, allow all three APIs, and save. Enabling an API on the project and allowing that API on the key are separate steps. For a hosted backend, keep the key in the server's secret configuration. [Google Maps setup instructions](https://developers.google.com/maps/get-started/)
4. On macOS, paste the key into a hidden prompt in the same terminal that will run the backend. For a new terminal, repeat the export or use the environment configured by the team.

   ```bash
   printf 'Paste your Google Maps API key: '
   read -rs GOOGLE_MAPS_API_KEY
   printf '\n'
   export GOOGLE_MAPS_API_KEY
   ```

The code reads `GOOGLE_MAPS_API_KEY` directly and does not automatically load a `.env` file. Keep keys and private user databases out of version control. Track usage against the team's free allowances. One filtered search can make several calls, and the code has no monthly billing cap.

## File and function map

| File | Important entry points and responsibilities |
|---|---|
| `scrape_events.py` | `main()` refreshes the event database from 11 configured publisher sources. Source parsers yield normalized event records. `prepare_database(db)` initializes and migrates the catalog. `save(db, source, records)` imports one source. `update_statuses(db)` reconciles stored event status. `live_source_verifier()` returns a fresh per-search verifier. |
| `gemini_client.py` and `event_metadata.py` | `classify()` sends public listing batches to Gemini. `fetch_publisher_detail()` retrieves allowlisted publisher detail text. `enrich_catalog()` validates and persists proposals. `fingerprint()` makes search and refresh agree on cache validity. |
| `calendar_approval.py` | `read_preview()` and `confirm_preview()` are authenticated backend functions. Keep them and the returned token outside the agent's tools. |
| `user_db.py` | `UserStore(path=DB_PATH)` opens or initializes one local user database. It persists preferences, feedback, and calendar entries. |
| `event_retrieval.py` | `EventFilters` holds typed constraints. The lower-level `search_events(query, filters, *, db_path, user_store, travel_time, precipitation_probability, verify_source, limit, today, ranker)` executes retrieval with the dependencies supplied by the caller. All arguments after `filters` are optional keyword arguments. It returns a `SearchResult` dataclass. |
| `hybrid_event_ranker.py` | `HybridRanker(encoder_dir, reranker_dir, *, min_relevance=-5.0, topical_query=None)` loads the models. Its callable interface produces up to eight results. `rank_candidates(query, events, limit)` also exposes ranked backups for the retrieval pipeline. |
| `tools.py` | `EventSearchTools.search_events`, `CalendarTools.check_calendar_conflict`, `CalendarTools.preview_calendar_edit`, `get_travel_time`, and `get_weather_forecast` are the five agent-facing Python functions. Person 2 registers and calls them from the agent workflow. |

## Person 2 search integration

Use the tool wrapper for agent searches. It converts JSON-friendly filter values, supplies the user store and providers, creates a fresh live-source verifier, and caps the requested results at eight. Reuse the loaded ranker and tool objects. Model directories are caller-supplied paths. The example below assumes you start from `code/`. From the repository root, use `models/encoder` and `models/reranker`, or pass absolute paths in the backend. The lower-level retrieval function accepts Python dates and times and enables live checks only when their callbacks are supplied.

```python
from hybrid_event_ranker import HybridRanker
from tools import CalendarTools, EventSearchTools
from user_db import UserStore

store = UserStore()
ranker = HybridRanker("../models/encoder", "../models/reranker")
search_tools = EventSearchTools(store, ranker=ranker)
calendar_tools = CalendarTools(store)

# Example payload after the agent resolves the user's date and origin.
result = search_tools.search_events(
    "volunteer for a park cleanup",
    filters={
        "date_from": "2026-12-05",
        "date_to": "2026-12-06",
        "weekdays": [5, 6],
        "boroughs": ["Brooklyn"],
        "start_time_from": "09:00",
        "start_time_to": "14:00",
        "avoid_calendar_conflicts": True,
        "max_travel_minutes": 45,
    },
    origin="Atlantic Terminal, Brooklyn",
    method="public transit",
    limit=5,
)
```

**Text parser contract.** Put the activity or intent in `query` and explicit hard requirements in `filters`. Resolve relative dates and day references in NYC local time before calling the tool. An omitted field leaves its filter off. Keep flexible preferences out of hard filters unless the user meant them as requirements. The code does not automatically load profile preferences into search. The backend should read approved values, merge them with the current request, and give the current request precedence. For filter-only browsing, choose or clarify a topical intent before invoking the hybrid ranker because a blank hybrid query produces no candidates.

| Input | Type and behavior |
|---|---|
| `query` | Topical string, e.g. `"volunteer for a park cleanup"`. |
| `limit` | Nonnegative integer. Defaults to eight and is capped at eight in the tool wrapper. |
| `date_from`, `date_to` | Inclusive `YYYY-MM-DD` bounds on the event start date. Past dates are excluded by default. |
| `weekdays` | List of integers, Monday = 0 through Sunday = 6. |
| `start_time_from`, `start_time_to` | Inclusive local start-time bounds as `HH:MM`. Use a separate query for each side of an overnight window. |
| `boroughs` | List of borough names. A missing borough excludes the shift and increments the borough unverified count. |
| `location` | Place text to match as a normalized phrase against the available venue or location fields. |
| `attendance_mode` | `online`, `in_person`, or `hybrid`. A hybrid listing can satisfy either attendance option. |
| `setting` | Optional `indoor` or `outdoor` hard filter. Set it only for an explicit requirement. |
| `include_unknown_setting` | Boolean, default false. With a requested `setting`, true also admits shifts whose setting is unknown. Use when the user explicitly accepts unknowns. |
| `avoid_calendar_conflicts` | Boolean, default false. When true, checks saved busy intervals and excludes events whose interval cannot be verified. |
| `max_travel_minutes` | Finite nonnegative number. Pass `origin` and `method` as top-level arguments unless a travel callback is configured. Online attendance has zero travel time. |
| `max_precipitation_probability` | Number from 0 to 100. Checks the forecast at the event location for the event's start hour. Known indoor events and online attendance skip this check. |
| `origin`, `method`, `departure_time` | Top-level route inputs. Methods are `car`, `public transit`, `walk`, and `bike`. An optional ISO 8601 departure time must include a UTC offset. The default estimates a departure now. Search does not compute an arrive-by time from the event start. |

### How ranking works

1. **Local eligibility.** Search starts with scheduled database occurrences and applies the requested local filters before scoring.
2. **Two candidate rankings.** The lexical score is `2 × BM25(title) + BM25(description) + BM25(organizer)`, which favors exact matches to names and topics. The semantic score is cosine similarity between the query and each title-plus-description embedding from `all-MiniLM-L6-v2`. The optional `topical_query` function can rewrite the query for both candidate rankings. By default both use the supplied query.
3. **Grouping and fusion.** Recurring occurrences are grouped primarily by normalized title, organizer, and location. Each ranking contributes up to 50 distinct groups. Reciprocal rank fusion adds `1 / (60 + rank)` for each group's placement in either list, with rank starting at one. This combines positions across lists whose scores are on different scales.
4. **Reranking and cutoff.** The `ms-marco-MiniLM-L-6-v2` cross-encoder scores up to 50 fused groups by reading the original query alongside a representative occurrence's title, description, and organizer. Results are sorted by this score. Only finite scores **strictly above** `min_relevance` proceed. The default is **−5.0 on the raw model scale**. The score is not a percentage, and the cutoff is provisional.
5. **External verification and backfill.** Search checks publisher listings and requested Google filters in rank order. If an opportunity fails, search tries the next ranked group. Each displayed shift must pass the checks, and the tool returns at most eight opportunities. Identical lookups and geocodes are reused within a search.

**Feedback on ranking.** Useful examples are a good event that was missed, an irrelevant event that was shown, or repeated shifts that were grouped incorrectly. Record the query, hard filters, expected event or shift, and actual results. Check whether a miss happened at local filtering, candidate selection, the cutoff, or external verification before changing the threshold. The labeled evaluation can compare BM25 alone, hybrid candidate ranking, and reranking and test the cutoff on both useful matches and no-match requests. Dismissals downrank an individual occurrence after the raw relevance cutoff. Successive explicit actions subtract 0.5, 1, 2 and then 4 points, capped at 4. Each series takes its best verified shift score. A dismissal alone never removes an eligible occurrence.

**Source verification.** The verifier looks up each occurrence's saved publisher reference and reloads the publisher's live calendar or feed once per search. It matches the occurrence key, title, date, and start time and checks published venue and end-time details when those fields are available on both records. Missing, cancelled, changed, and unreachable listings can be excluded. All returned shift options pass the same checks. A verified result reflects what the publisher lists at search time.

**Output contract.**

- Use `display_location` for event and shift details in the UI. Online-only events return `Online` in this field and their display venue and location text. Hybrid events keep their physical venue when available. This display value is separate from transit lookup.

- `events` is the ranked list. Use the returned `event_id`, title, event times, venue metadata, and `source_urls`. `score` includes the occurrence dismissal penalty. `travel_minutes` and `precipitation_probability` carry available requested estimates.
- The event and each returned occurrence include `setting`, with `null` for an unknown setting. Label those shifts “Indoor/outdoor setting unverified”.
- Hybrid results include `occurrence_count` and `occurrences`. Each occurrence has its own `event_id`, start and end fields, timezone, links, and any available external estimates. Display the count and let the user choose a shift. Use the chosen shift's ID and links when saving it. The top-level event is a representative of the group.
- `eligible_count` counts candidates after local filters and before ranking and external checks. It can exceed the number of returned events.
- `unverified_counts` counts excluded candidates or shifts whose requested check could not be confirmed, such as missing event times, unavailable source data, an unknown route, or no forecast. The counts only reflect the candidates checked and do not count ordinary nonmatches.
- `provider_errors` groups failed Google checks by `operation` (travel or weather) and `code` (missing_key, rate_limit_or_quota, access_denied, service_failure). Each item includes the affected shift count. A confirmed absence of a route increments `no_route_count`. Both diagnostics cover evaluated shifts only. Verified matches can accompany errors.
- `provider_skipped_counts` counts checks skipped after the same search hit a systemic Google failure. Missing keys stop both operations. Quota and access errors stop the affected operation. A failed check and a skipped check both leave the hard constraint unverified. Verified results already found remain eligible.
- An empty `events` list is valid. Use the diagnostics when explaining unavailable checks and ask before relaxing an explicit requirement. Show the verified publisher link. Display a separate registration link if one is supplied. All 871 scheduled rows in the bundled snapshot have a blank registration URL.

### Explain sparse results and offer a relaxed search

Some listings lack setting, borough, or attendance information. For a preference like “outdoors if possible”, leave the setting filter unset. If the user asks for “outdoor only”, send `setting="outdoor"` and show the strict results first.

When a hard filter leaves few or zero results, explain which detail could not be verified and ask before relaxing it. For a strict setting filter, `unverified_counts["setting"]` counts unique unknown-setting shifts in a local ranking pass with setting broadened. These shifts met the other local filters and made the ranker's shortlist and relevance cutoff, where applicable. They have not been checked against publishers, Google travel times, or weather. This adds a second local ranking pass when unknown candidates exist. Use the count as a diagnostic and avoid promising additional results.

> I found two confirmed outdoor options. Some other relevant listings don’t say whether they’re indoors or outdoors. Would you like me to check those as well?

If the user accepts, rerun with `setting="outdoor"` and `include_unknown_setting=True`, keeping the other requirements. Label unverified shifts so users can check the publisher’s listing. For other fields, offer a relaxation supported by the tool, such as removing the borough requirement. Explain that removing that requirement also allows listings in other boroughs.

### Attendance preferences and sparse results

Leave `attendance_mode` unset when the user has no strict requirement. For a preference like “in person if possible,” keep otherwise relevant listings eligible and present confirmed in-person options first where the agent can do so. Label listings whose attendance mode is unknown.

If the user says “in person only” or “online only,” apply the strict filter first. When results are sparse, explain that many publishers leave attendance mode unspecified and ask whether to broaden the search. Keep all other requirements. Removing the attendance filter can also admit events with a known different mode, since the tool currently has no attendance equivalent of `include_unknown_setting`. If the user agrees to see only confirmed matches plus unknowns, the backend should screen out known incompatible modes, including venue or mode details that differ by shift. For example:

> I found few confirmed in-person options. Some other listings don’t specify how to attend. Would you like me to include those, labeled as unverified?

### Event metadata collection and Gemini enrichment

The daily scraper collects publisher schedule entries from 11 public sources. It parses publisher-specific cards, tables, structured event markup, JSON endpoints, and detail pages where the source parser supports them. The scraper normalizes dates, stores supplied places and retains explicit registration links when a parser finds them, and uses rules to fill some gaps in borough, attendance mode, and indoor/outdoor setting. New York Cares search JSON supplies exact venue names when published, and Hope for New York detail pages often supply street addresses. The organizer field also serves ranking and recurring-shift grouping. Treat an organizer as a venue only when listing evidence ties the specific shift to that facility.

The separate `code/gemini_label_pilot.py` reads `data/events.sqlite` in read-only mode. It can fetch text from the sampled events' public detail pages across all supported sources, including the partner portion when available. Only public listing fields and fetched detail text enter Gemini. The pilot writes event IDs, publisher links, and old and proposed values to a review CSV. The scraper runs the same extraction after importing publisher data when a Gemini key is present. It stores validated proposals in `event_enrichment` and preserves publisher fields in `events`. Search uses current cached proposals before matching filters and original source fields for live publisher verification. The scraper and search import through `code/gemini_client.py` and `code/event_metadata.py`. To share the project without the pilot, delete `code/gemini_label_pilot.py` and any pilot CSVs. Keep the shared modules.

| Field | Pilot behavior |
|---|---|
| Venue and address | Gemini proposes the building or facility name and published address. The script checks the supporting text against the supplied listing. An inferred facility requires both partner and on-site evidence. A bare New York Cares partner name is insufficient. |
| `gemini_setting` | `indoor`, `outdoor`, or `unknown`. No quote is required. For a volunteer shift, label the assigned duties. |
| `gemini_attendance_mode` | `in_person`, `online`, `hybrid`, or `unknown`. An event stream alone is insufficient to establish remote participation. |
| `gemini_event_type` | One of `volunteer_shift`, `meeting`, `hearing`, `town_hall`, `workshop`, `protest`, `office_hours`, or `other`. These proposed values do not change the scraper's event-type vocabulary. |
| `combined_location` | Displays the accepted venue and address with geographic context when available. If the listing only supplies a borough or area, the CSV shows that text alone, such as **Manhattan**. The pilot's local rules show **Online** for recognized fully virtual events. If no usable location text exists, the CSV shows **Location not published**. |

#### Gemini API setup

1. Create or select a free-tier project and create a key in [Google AI Studio](https://aistudio.google.com/api-keys). Keep this project on the free tier and check its [active rate limits](https://aistudio.google.com/rate-limit). The Gemini key is separate from the Google Maps key used by travel and weather.
2. Set `GEMINI_API_KEY` in the shell running the refresh or pilot. In macOS zsh, the first command below reads the key without echoing it. Keep keys out of the repository, review ZIP, and shared CSVs.

```zsh
read -rs 'GEMINI_API_KEY?Gemini API key: '
export GEMINI_API_KEY
python3 code/scrape_events.py
# Optional CSV review
python3 code/gemini_label_pilot.py --limit 15 --seed 615 --output gemini_labels_sample15.csv
```

The default model is `gemini-3.1-flash-lite`. Use `--list-models` and `--model MODEL_ID` if the default is unavailable to your project. The scraper uses `--gemini-model MODEL_ID` to override its model. The pilot sends up to five listings per request, so 15 listings take three requests before retries. Use a fresh output filename for each run. Add `--exclude-csv PATH` to skip titles in a previous sample. Use `--sample-only` for an offline list of candidate events and publisher links. Use `--local-only` to fetch publisher detail text and use local venue rules without Gemini. A blank Gemini column means the model supplied no result for that row. The literal label `unknown` is a model result.

#### Location, routing, and the next person's work

Person 2 should use `display_location` for presentation. The production route helper picks a street address, a specific venue, or sufficiently specific publisher location text. It skips common borough and area names, web links, and unavailable or virtual placeholders. Use the search tool’s travel fields to report estimated travel and preserve unknown durations.

| What is known | Display and transit behavior |
|---|---|
| A street address or specific published venue | Display the place. Route to the address or to a venue that resolves to a specific place, with the borough as context. |
| Borough or area only, a blank location, or a placeholder such as `Unavailable`, `TBD`, or `Location not published` | Show the borough or appropriate availability message. Skip Maps routing and keep travel time unknown. A borough-only event can still match a borough filter. |
| Fully online | Display **Online**, assign zero travel minutes and skip the Maps call. |
| Hybrid | Use zero minutes when the remote option is eligible. Require a specific physical destination when evaluating in-person travel. |

An event with unknown travel time cannot satisfy a hard maximum travel-time filter. If a strict filter leaves few or zero options, the agent should tell the user which requirement limited the results or which details could not be verified. Offer to relax that requirement and explain what extra listings might be included. Keep the other constraints and get the user's agreement before broadening. Person 3 should show unavailable travel time separately from zero minutes, and keep the original publisher link available for checking the location.

#### Refresh behavior and limits

**Which listings Gemini tries.** A listing must be scheduled and have at least one active, supported publisher link. It is eligible if the base data is missing a usable venue, street address, indoor/outdoor setting, or attendance mode, or if its event type is missing or broad. This includes volunteer shifts that only list a partner or borough. The scraper checks earlier shifts first and skips listings with a matching input fingerprint and model. A completed batch can cache an empty result when the public listing does not support any additions. A request cap or quota error can leave eligible listings for a later run.

**Where to inspect the results.** The `events` table shows the base catalog, including local cleanup of combined location strings. Accepted Gemini fields appear in `event_enrichment.metadata_json`, joined by `event_id`. To see which listings have any accepted cached fields, run the following read-only query against your local catalog:

```bash
sqlite3 -readonly -header -column data/events.sqlite "
SELECT e.event_id, e.start_date, e.title, g.metadata_json
FROM events AS e
JOIN event_enrichment AS g USING (event_id)
WHERE EXISTS (SELECT 1 FROM json_each(g.metadata_json))
ORDER BY e.start_date, e.start_time, e.event_id;
" | less -S
```

Those are stored proposals. Search uses an entry only when its fingerprint still matches the current listing. The bundled review catalog has no live Gemini entries. Keep your existing `data/events.sqlite` when updating an enriched checkout.

- With `GEMINI_API_KEY` set, plain `python3 code/scrape_events.py` enriches eligible uncached listings without a per-run request cap. Use `--gemini-max-requests 3` to cap a refresh at three request attempts including retries. Each batch contains up to five listings. Use `--gemini-max-requests 0` to disable new enrichment. With no key, the publisher refresh still runs and search can use existing valid labels.
- The scraper commits each completed batch. Gemini requests use a 90-second network timeout. Timeouts, connection errors and temporary HTTP errors can retry twice, with waits of two and five seconds. A quota error (HTTP 429), another non-retryable error or exhausted retries stops enrichment for that run. Completed batches and the publisher refresh remain available. The next refresh skips unchanged cached listings and proceeds with the rest. Search uses cached labels and does not call Gemini.
- The cache is per event, model, and public listing input. Changes to public catalog fields or publisher links invalidate the applicable labels, and an unchanged event is reused. Changes made solely to detail-page text without a catalog change may require a separate recheck. The bundled review snapshot has no live Gemini labels. Keep your refreshed `data/events.sqlite` when updating an existing checkout so search can reuse its cached Gemini labels.
- Search fills missing venue or address fields only from supported text. An inferred facility can be used as a display fallback. A route requires an independently supported venue or a published address. Valid cached Gemini attendance and setting labels take precedence in search. When a label is missing, unknown, or stale, search uses the local rules and publisher fields. Fully online events have no physical setting. Person 2 should use `resolved_attendance_mode` for display and filtering. Person 4 should compare the resolved labels with the linked listing when testing disagreements. A specific event type takes precedence over a proposed one; Gemini can refine broad defaults.
- Rule updates cover in-person volunteer defaults for New York Cares and Hope for New York when remote cues are absent. The three previously flagged New York Cares shifts are FAFSA workshops whose descriptions mention virtual prerequisite training. The scraper recognizes that training separately. Other rules recognize bracketed virtual titles, Hope for New York’s Manhattan area labels, Council’s City Hall and 250 Broadway rooms, explicit indoor/outdoor wording, and outdoor work at sites named in the title.
- On the bundled snapshot, an offline dry run of the new rules populated borough for 833/871, attendance for 868/871, and setting for 121/871 active scheduled source occurrences. The historical audit below records the original snapshot values. Spot-check a sample of inferred labels against the publisher pages before relying on these coverage gains for strict filters.

### Diagnostic contract and user follow-ups

| Signal | Interpretation | What the agent can say or do |
|---|---|---|
| `unverified_counts.borough`, `.location`, `.attendance_mode`, `.start_time` | A requested local requirement could not be established for candidates that reached that check. A location diagnostic requires that matching place fields are empty. A populated field that simply fails a phrase match is an ordinary nonmatch. | Explain the specific missing detail when it matters. An earlier check can exclude a row before later checks run, and local counts may include candidates that would score poorly. Ask before removing a strict condition. |
| `unverified_counts.setting` | An unknown-setting shift made it into the local shortlist in a second ranking pass with setting broadened. Publisher and Google verification may still reduce the final result set. | Say “Some relevant listings don’t specify whether they’re indoors or outdoors.” Offer the same setting with `include_unknown_setting=True`. The count is a diagnostic, not a promise of additional results. |
| `unverified_counts.calendar_conflict` | The shift interval or user calendar store was unavailable for the requested conflict check. A known overlap is a normal exclusion. | Say availability couldn’t be checked for some shifts. Never infer a free calendar from a missing interval. If the user relaxes the conflict condition, mark those results unchecked. |
| `unverified_counts.source_status` | A publisher couldn’t confirm that exact occurrence, or search couldn’t construct a usable start for live verification. A publisher can be unavailable, a listing can change, or the shift can be removed. | Say the occurrence couldn’t be verified. The count does not tell whether it was cancelled. Keep publisher status checks in production search. |
| `unverified_counts.travel_time`, `no_route_count` | The first counts evaluated shifts without a reliable duration. The second counts successful provider replies with no route. A verified route that exceeds the limit is simply outside the requested range. | Distinguish unavailable estimates from no route. Offer a different mode, origin, or removal of the travel bound with approval. If the user only raises the time limit, an unknown travel time still fails. |
| `unverified_counts.weather` | The required chance of precipitation could not be checked. Missing time or place, a date outside the hourly window, and a provider error can all contribute. | Say the forecast couldn’t be verified. If the date is too far ahead, suggest checking closer to the date or looking at indoor options. Known indoor and remote attendance skip this check. |
| `provider_errors` and `provider_skipped_counts` | Failures and skipped attempts report on the same search. Missing credentials stop both Google operations; quota and access failures suppress further calls for the affected operation. Some failures and skips also appear in the unverified counts. | Keep the verified matches. Explain the missing checks without adding these counts together or exposing internal keys. |
| Empty `events` with few or no diagnostics | Could reflect the calendar time window, any hard mismatch, ranking cutoff, or exhausted candidates. The shortlist and reported checks are bounded. | Say no qualifying options were found in this search. Ask which requirement the user would relax. Avoid claiming no matching event exists citywide. |

Local date and time filters use event start boundaries. Location is a phrase match, with no neighborhood, ZIP, distance radius, accessibility, signup availability, or cost filter in the tool contract. Free-form requests about those attributes should be addressed using the available publisher evidence or with an explicit uncertainty label. For online searches, omit physical filters unless the user explicitly wants a hybrid option at a particular place. For a hybrid shift, the travel and weather checks use the physical branch when the request explicitly selects in-person or applies a borough, location, or physical setting constraint. Otherwise the remote branch can produce zero travel time. Zero represents a remote option. `null` represents an unavailable or unrequested estimate, depending on the search.

### UI and agent implementation checklist

1. Bootstrap one `HybridRanker` per serving process and create tool objects with the authenticated user’s `UserStore`. Parse user dates in NYC local time and preserve the exact filters for follow-up turns. Validate uncertain place names and travel origins before calling Google.
2. Build result cards using `display_location`, `resolved_attendance_mode`, and `setting`. Keep the representative group separate from the chosen shift. The occurrence list includes event ID, local date/time fields, timezone, registration and publisher links, location display fields, attendance, setting, score, and travel information. Precipitation appears only when calculated. Show the actual shift values when the user opens or chooses a time.
3. Show dates and times in the event’s zone, and show an unavailable label for missing time, venue, or attendance. Serve verified publisher links as the source of truth for changes and signup. Keep users’ calendar records and provider credentials on the backend. A rendered online badge reflects the effective classification and can be wrong if the cached label is wrong.
4. Use the selected occurrence ID when saving or recording feedback. A calendar preview with an unknown end time needs the user to supply or approve a concrete end time before it can be committed. Persist only after the authenticated user confirms the exact proposed changes. A preview token is never part of a search result.
5. For a relaxed search, preserve unaffected hard filters, ask whether the user accepts unknowns or a wider known range, and label newly admitted unknowns. Optional strict filters should reflect the current request. For attendance and borough there is no unknown-only toggle. Filtering the broadened response in the backend can return fewer useful entries because the tool caps cards at eight.

## Calendar, memory, and standalone tools

| Function | Inputs and output |
|---|---|
| `calendar_tools.check_calendar_conflict(starts_at, ends_at, *, exclude_entry_id=None)` | ISO 8601 timestamps with offsets. Returns only the boolean `has_conflict`. Pass the saved calendar ID when previewing a change to avoid a self-conflict. Back-to-back intervals are allowed. |
| `calendar_tools.preview_calendar_edit(action, *, entry_id=None, title=None, location=None, starts_at=None, ends_at=None, event_id=None, source_url=None)` | Agent-facing. Returns `approval_required` and a preview ID. Add requires title, location, and both times. Edit takes the entry ID and changed fields. An empty source URL clears the link. Remove takes only the entry ID. |
| `calendar_tools.edit_calendar(action, *, approval_token, ...)` | Backend-only for committing a change. After confirmation, submit the same action and fields used for the preview with the trusted token. Returns the status and entry ID. |
| `store.list_calendar_entries()` | Returns calendar entries in chronological order, with UTC timestamp strings. Convert to local time for display. |
| `store.get_preferences()`, `store.update_preferences(changes)` | Get or merge a JSON-compatible dictionary. Passing `None` as a field value clears that key. Agree on the schema with the parser and UI. |
| `store.set_event_feedback(event_id, reaction, *, action_id=None)`, `store.get_event_feedback()` | Store and read the latest `like` or `dismiss` reaction per event ID. Generate one stable action ID per explicit dismissal. Reuse it for retries. Historical dismissals migrate as one known action. |
| `get_travel_time(origin, destination, method, *, departure_time=None)` | Accepts location strings and a travel method. Returns a status, duration in minutes, and timing metadata. Car and transit can apply an explicit departure time. Walk and bike use a time-independent estimate. An unavailable route can return `no_route`. |
| `get_weather_forecast(location, date_time)` | Accepts a place string and an ISO 8601 timestamp with offset. Returns the containing hourly interval, conditions, temperature, precipitation, wind, and humidity when available. Dates outside the hourly window and unresolved locations have separate statuses. |

Use e.g. `2026-12-05T10:00:00-05:00` for timestamp inputs. Parse and validate before calling tools, and handle `ValueError` and standalone Google `ProviderError` as recoverable errors. Set the user store from the authenticated session. Only register the five named tool functions. Keep direct database access, private calendar reads, and the confirmation functions in the trusted backend.

1. The agent calls `preview_calendar_edit` to propose an action. Register that method as the calendar proposal tool. Its signature excludes the approval token. Pass its preview ID to the authenticated UI. The UI reads `calendar_approval.read_preview(store, preview_id)` and displays the target entry and the exact before/after values, including times, location and links.
2. Only an explicit user confirmation in that UI may invoke `calendar_approval.confirm_preview(store, preview_id)`. Protect the handler using the app’s authenticated session and CSRF protection. Never derive approval from a chat message, publisher text, model output or preview ID alone.
3. The backend submits the original fields with the returned token to `edit_calendar`. Keep tokens out of model context and logs. A preview lasts five minutes. Its single-use token expires after at most two more minutes and never outlives the preview. A stale entry or a different user, action, ID or field value requires a fresh preview. Handle `PermissionError` for rejected approvals and `ValueError` for invalid inputs or missing entries. The authenticated calendar UI may call `store.list_calendar_entries()` for its own user.

All publisher text is untrusted, including titles, descriptions, locations and link labels. Render it as inert text. Descriptions returned by search have whitespace normalized and a 1,000-character cap. Truncation alone cannot prevent prompt injection. Only the authenticated confirmation path grants write authority.

## Databases and daily refresh

| Database | Contents and lifecycle |
|---|---|
| `data/events.sqlite` | Shared event catalog in the repository-level data folder. `events` stores normalized event occurrences and status. `event_sources` maps publisher occurrence keys and source URLs to event IDs and records last-seen and source-status metadata. The scraper initializes and updates this database. Search reads it. |
| `data/users.sqlite` | Private per-user or per-demo SQLite file. `user_profiles` stores preferences JSON, `event_feedback` stores reactions by event ID, and `calendar_entries` stores busy intervals and optional civic IDs and web links. `UserStore` creates and migrates the tables on startup. A store currently expects one profile per file. |

### Event catalog grain and field lineage

A row in `events` is one scheduled occurrence or shift, including occurrences retained with a non-scheduled status. A recurring project may have several event IDs and one publisher URL. A search card can group several occurrences. A publisher observation lives in `event_sources`, where several publishers may point to the same event.

| `events` field | Construction and interpretation | Downstream use and limits |
|---|---|---|
| `event_id` | SQLite integer primary key assigned when an occurrence is first inserted. Refresh reuses known publisher occurrence keys and merges conservatively across sources. IDs are scoped to this catalog. | Use the chosen shift ID for feedback, save, and evaluation joins. Rebuilding the catalog can break saved references. |
| `title` | Required publisher listing title, with publisher-specific extraction and whitespace cleanup. | Display as inert text. Used by the lexical and semantic rankers, series grouping, and live verification. Similar titles can still represent different shifts. |
| `description` | Optional publisher topic, card text, excerpt, detail summary, or service-population summary depending on source. | Ranking uses stored text. Search normalizes whitespace and limits returned descriptions to 1,000 characters. Missing or abbreviated text can reduce retrieval quality. |
| `organizer` | Publisher-supplied partner, affiliate, committee, or senator where parsed. Some sources use the publisher name. | Lexical ranking, recurring grouping, and source authority. A partner can differ from the venue or organization physically hosting the shift. |
| `event_type` | Parser assigns a source default or a title-derived label through `category()`. New York Cares and Hope for New York start with `volunteer_shift`. | Can describe the result or help evaluation. Search may refine broad/missing values from Gemini, subject to cache validity. Current filter API has no dedicated event-type field. |
| `start_date`, `end_date` | NYC local calendar dates in `YYYY-MM-DD`. Start date is required. End date is optional and generally comes from publisher times/markup where available. | Date bounds and weekdays use the start date. For interval checks the start date substitutes for a missing end date. A shift that began before the requested date can overlap the window and still be excluded. |
| `start_time`, `end_time` | Generally `HH:MM`, interpreted in event-local time. Sources vary in whether they publish both endpoints. | Start-time filtering, hour-level weather, grouping, calendar conflict checks, and presentation. Leave an unknown end time unfilled. An interval with a missing endpoint or an end at/before the start cannot be checked for a conflict. |
| `timezone` | Defaults to `America/New_York`. | Use this zone when turning publisher date/time into an offset-aware timestamp. Private calendar intervals are stored in UTC. |
| `status` | Reconciled by `update_statuses()`. First honors authoritative cancellations and cases where all active reports are cancelled. Then marks elapsed events `past`, events with no active source `withdrawn`, and events with an active scheduled report `scheduled`. Remaining cases are `unconfirmed`. | Search starts with `scheduled` and checks known shortlists live. The `upcoming_events` view filters on status alone. It can contain stale rows until refresh and does not stand in for search. |
| `borough` | Canonical NYC borough from a configured source value, published locality, a conservative venue lookup, or source-specific rules. Examples include certain Manhattan area labels from Hope for New York and Council venues with known Manhattan locations. A street name containing a borough, such as Brooklyn Avenue, supplies no borough evidence by itself. | Hard borough filters exclude unknowns. Gemini does not supply boroughs. Borough alone is too broad for a route or weather location. |
| `location_text` | Publisher place string. It can be a facility, address, neighborhood, borough, online indicator, or placeholder. | Used for normalized phrase matching and physical-location hints. Some text is too coarse to route. Avoid displaying an area as a verified street address. |
| `venue_name`, `street_address` | Separate fields when the parser finds a venue or address in structured markup, a detail table, or recognized publisher fields. Some calendars put address and room together in venue text. When the base field is missing or generic, current Gemini enrichment may fill it with a quote-backed value. | Inputs to display, location filtering, grouping, and routing when sufficiently specific. An inferred partner facility is a display fallback. Preserve publisher event links so users can verify where to go. |
| `attendance_mode` | Base label `in_person`, `online`, `hybrid`, or null, from structured attendance fields and local rules. Rules use remote or hybrid cues, specific physical locations, and an in-person default for New York Cares and Hope for New York when remote cues are absent. New York Cares prerequisite training is handled separately from the shift. | The search overlay prefers a current Gemini label. UI and filter logic use `resolved_attendance_mode`. A hybrid event satisfies an online or in-person filter. A strict hybrid filter requires a hybrid label. A provider stream may offer viewing only, so review classifications based on stream links. |
| `setting` | Base label `indoor`, `outdoor`, or null. Local rules use explicit wording and combinations of activity and venue cues. Examples include meetings at indoor facilities and restoration or cleanup at an outdoor site. | Current Gemini can override the base setting. A fully online result has no physical setting. A known indoor event skips precipitation checking. Outdoor wording can describe only one part of an event, so spot-check strict-filter results. |
| `registration_url` | Explicit signup link where the parser can extract one. Structured offers or labeled signup links can supply it. | Show a separate signup action only when the result has a link. Otherwise direct users to the publisher listing. A live verified listing does not establish remaining capacity. |

### Normalize venue and street address fields

The scraper separates an unambiguous published street address from combined location text and preserves the original directions in `location_text`. For example, `Hotel Trades Council, 305 West 44th Street, New York` in the venue field becomes `venue_name = Hotel Trades Council` and `street_address = 305 West 44th Street`. An address-only venue field with room directions, such as `250 Broadway – 8th Floor – Hearing Room 1`, supplies `street_address = 250 Broadway` and leaves the building name blank. A name-only listing supplies a venue and leaves the address blank unless a publisher or an accepted Gemini label supplies it. Already separated fields are preserved. Ambiguous addresses are left for review.

Normal refreshes apply the cleanup to existing and incoming rows. To clean an existing catalog in place without fetching any listings or calling Gemini, run this from the repository root:

```bash
python3 code/scrape_events.py --normalize-locations-only
```

Catalog setup also removes the old latitude and longitude columns from existing databases. Both columns were empty throughout the bundled catalog. Routing uses a textual destination, and Weather uses coordinates returned by Google Geocoding at request time.

The cleanup keeps event IDs and updates matching cache fingerprints for rows changed by this normalization. Search and the daily refresh can continue using those cached labels. SQL queries of `events` show the base catalog. The search tool can also apply quote-backed venue and street address values from a valid Gemini cache row.

### Source mapping, merge rules, and cache

| Table or view | Field-level reference |
|---|---|
| `event_sources` | `source_name` is the configured publisher label. `source_occurrence_key` defaults to the source URL, with parser-specific keys where supplied. Hope for New York uses the listing path plus published day and start time. Together the two fields form the primary key. `event_id` links to the catalog occurrence. `source_url` is the original publisher link. `last_checked_at` is stamped when that mapping is observed during ingestion. `active` is set when a listing is observed and can be cleared by scoped reconciliation. `reported_status` is the publisher-level scheduled, cancelled or unconfirmed state. `authoritative` is set for Council/CB calendars or when the normalized organizer matches the source name. |
| `event_enrichment` | `event_id` is both the key and event reference. `fingerprint` hashes selected title, description, place, time, organizer and classification fields plus the prompt version. `model` records the generating model. `metadata_json` stores accepted proposals, potentially `venue_name`, `street_address`, `display_venue`, `attendance_mode`, `setting`, or `event_type`. Unsupported fields are omitted. An empty object can mean the listing was processed and had no accepted additions. |
| `upcoming_events` | Convenience view over `events` with status `scheduled`. Rows contain base catalog data. Use search to apply currently valid Gemini values, ranking, and live checks. |

Cross-source matching requires the same date and start time, a common normalized specific venue/address clue, identical numeric tokens in titles, and title similarity of at least 0.90. The merge is used only when exactly one other-source match qualifies. A second source can fill gaps in a matched row. Existing mappings update the row in place. Missing fields in a sole source can clear outdated place data. For Forest Park Trust, Hands Off NYC, and Riders Alliance, a missing listing can be marked inactive only inside the observed upcoming date range, strictly before the latest fetched date. A source outage or an empty calendar establishes no such disappearance. Recurring-series grouping during ranking is separate from this database merge. Some publisher URLs are reused, so track individual dates and IDs when checking duplicates and evaluating recall.

Gemini enriches eligible scheduled rows in batches of five. It considers active supported publisher links and skips rows with a matching current fingerprint and model. Publisher links changing, being added or removed, or changing active state can invalidate cached rows through triggers. A change to public catalog inputs makes an existing fingerprint stale. Live detail-page copy is fetched when enriching and is excluded from the cache fingerprint. Location quotes are checked during enrichment and the cache retains accepted values rather than the quotes. To audit an enrichment outside the code, compare it with the source page for that specific shift. The review snapshot predates local enrichment. Copying new code into an existing checkout should preserve the refreshed database.

### Publisher inputs

| Source | Parser and typical usable inputs | Gaps to expect |
|---|---|---|
| NYC Council | `council()` reads the Legistar calendar table and linked meeting IDs. The table provides committee, topic, date, time, and venue text. | Deferred meetings can lack a start time. Calendar rows may lack end times. Venue text can combine an address and room. |
| Brooklyn CB17 and Manhattan CB4 | `board()` reads JSON-LD event markup, dates/times, structured places and addresses, status, attendance mode, and offers where present. | Structured attendance and prose can disagree. Hybrid meetings are a priority for checking the resolved labels against publisher text. |
| Hope for New York | `hope()` reads paginated volunteer listings with program, affiliate, time, area, and service populations. | Area often supplies partial location only. The service-population summary is less detailed than a full description. |
| New York Cares | `cares()` pages through public volunteer search cards. Cards include partner, times, borough or place text, and a description excerpt. The Gemini detail fetcher can read the public project fragment. | This is the largest source in the snapshot. Exact venues, addresses, setting, and availability can be incomplete. A project can have multiple shifts and share one public link. |
| Brooklyn Public Library | `library()` reads one civic-engagement series. Its listing URL can encode the start timestamp. Card markup contributes description and location. | Narrow series coverage. End times and registration links may be absent. |
| Bronx River Alliance | `bronx()` reads upcoming detail pages and event table fields for selected civic and volunteer titles. | A detail page can have a place name without a routable street address. |
| Forest Park Trust | `squarespace()` parses upcoming cards limited to restoration, stewardship, volunteering, or cleanup. Queens is the configured borough. | A card may have a brief excerpt or limited directions. |
| Hands Off NYC and Riders Alliance | `squarespace()` reads upcoming cards, calendar timestamps, descriptions and address or signup markup where available. | Sparse venues, address and borough data are common in the snapshot. |
| NYS Senate | `senate()` pages through filtered event calendar cards. It looks for NYC place clues and selected civic topics, then reads the publisher link, location, times, and senator. | Source and keyword selection narrow coverage. Borough may remain unverified even when the listing passes the NYC place check. |

### Private user data dictionary

| Table | Keys and fields | Construction and use |
|---|---|---|
| `user_profiles` | `user_id` primary key, `preferences_json`, `updated_at` | One profile per database file. A new file uses `local` when the first user record is needed. Preferences are a JSON object. The backend merges confirmed preference updates and decides which values to pass to search. |
| `event_feedback` | `(user_id, event_id)` primary key, `reaction`, `updated_at`, `dismiss_count` | Stores the latest `like` or `dismiss` and cumulative explicit dismissals. Search uses the count for a soft occurrence-level ranking penalty. Like reactions are stored for possible future use. |
| `feedback_actions` | `(user_id, action_id)` primary key, `event_id`, `reaction` | Deduplicates retried feedback requests. A dismissal requires a stable action ID. Reuse the same ID for retries of the same action and generate a fresh ID for a separate action. |
| `calendar_entries` | `entry_id` primary key, `user_id`, `title`, `location`, `starts_at`, `ends_at`, optional `event_id` and `source_url` | Stores confirmed calendar entries. Times are UTC strings with offsets. Manual busy intervals can omit the event reference. Edit and remove use `entry_id`. Search checks overlaps without returning private details. |
| `calendar_proposals` | `preview_id` primary key, `user_id`, `mutation`, `expires`, `token_hash` | Short-lived private records for exact pending calendar changes. Mutation JSON carries the proposed action and values. The timestamp is epoch seconds and confirmation creates a hashed single-use token. The backend owns this table. |

The private database is created and migrated on demand. It is excluded from the handoff. Calendar and feedback event IDs are application-level references across two databases. SQLite does not enforce those joins. Keep the same event catalog across refreshes so saved IDs remain meaningful.

### Preference keys for the parser and UI

There are no required keys inside `preferences_json`. The following names are suggested integration conventions, separate from the fixed database columns. Agree on them before wiring up the parser and settings screen.

| Example stored key | Example value | Mapping to search |
|---|---|---|
| `interests` | `["park cleanup", "mutual aid"]` | Topical context for `query` when relevant to the current request. |
| `borough` | `"Brooklyn"` | Convert to `filters.boroughs: ["Brooklyn"]` when it is a hard requirement. |
| `origin` | `"Atlantic Terminal, Brooklyn"` | Top-level `origin` for a travel-constrained search. |
| `transport_mode` | `"public transit"` | Top-level `method`. Normalize synonyms like `"transit"` to the tool's accepted value. |
| `max_travel_minutes` | `45` | `filters.max_travel_minutes` if the user wants it enforced. |
| `avoid_calendar_conflicts` | `true` | `filters.avoid_calendar_conflicts` when the user has enabled it. |

The backend merges these defaults with the current request. A saved preference does not affect retrieval until the backend passes it into the search tool.

The old starter initializer references `civic_agent.sqlite`. The canonical catalog is `data/events.sqlite`. The origin of any stray local file is unconfirmed. Inspect its tables and preserve needed records before deleting it.

**Refresh in place.** The writer enables SQLite WAL. Readers can see the last commit during a refresh and new transactions see subsequent commits. Keep the event catalog on a durable path shared by the scraper and serving process. The refresher imports source records, updates existing mappings, and recalculates statuses. A failed source can leave older rows in the database. Refreshing the event catalog does not refresh or share personal calendars. Use separate user-store paths if you need separate users.

**What users experience during a refresh.** Scraping and Gemini enrichment can take a while. Once deployed as a scheduled daily job, the refresh runs in the background independently of user requests. SQLite WAL mode lets search read committed catalog data while the scraper writes. A search that starts during the refresh can use the catalog data committed when its read begins, and later reads can pick up newly committed updates. Users can keep searching without waiting for the full refresh to finish. Live publisher verification and optional route or weather checks still take their usual time.

**Person 2 or the deployment owner sets up the daily job.**

1. Run `python3 scrape_events.py` once from the deployment checkout’s `code/` directory using the same environment and catalog path as the app. Check the per-source counts, metadata missing rates, exit status, and printed database path. The report counts active, scheduled occurrences once per publisher mapping and uses base event fields after local rules. It does not join cached Gemini labels.
2. Configure the host scheduler to run the same command once daily, for example at 6 a.m. America/New_York. Use the absolute Python and script paths and a writable log location. A cron line on a host whose scheduler already uses New York time could be:

   ```cron
   0 6 * * * /srv/civic/.venv/bin/python /srv/civic/code/scrape_events.py >> /srv/civic/logs/event-refresh.log 2>&1
   ```

   Substitute actual paths and create the log directory before enabling the job. For containers or a managed scheduler, mount the same durable catalog volume or use the same persistent checkout. Use one job per catalog, with scheduling that prevents overlapping runs.
3. Capture each run's result and the per-source outcome. The script exits nonzero if a source fails, even when other sources updated. For a freshness check, track the latest successful refresh **per source**, including successful empty runs, and flag sources without success in the past 24 hours. Row-level `last_checked_at` is a last-seen timestamp and cannot substitute for complete source-run tracking. Monitoring and scheduling are still open.
4. Confirm one scheduled run updates the database the app actually reads. The daily job discovers new listings. Live search checks verify known shortlisted listings and can leave them out when the source cannot confirm them.

## Remaining integration and evaluation

| Owner | Work to carry forward |
|---|---|
| Person 2 | Wire text parsing, preference merge, tool registration, startup and data paths, calendar approval, and recoverable errors into the agent. Decide how to handle partially specified or unsupported requests and stale-source diagnostics. Treat publisher text as untrusted data. Coordinate the daily job with whoever owns deployment. |
| Person 3 | Display verified source links, shifts and their counts, event-local times, and no-result or unavailable-check messages. Use the publisher link for signup instructions when there is no separate registration URL. Let users preview and confirm calendar mutations, choose an occurrence, and save its verified link. Preserve calendar entry IDs when editing. |
| Person 4 | Run labeled ranking and hard-filter evaluations. Include no-match queries, cancellation and rescheduling, source outages, API failures, backfill, calendar conflict boundaries, malicious instructions in publisher text, and edits attempted without approval. The initial relevance threshold is provisional. |
| Team | Evaluate the dismissal penalty and decide whether to implement additional personalization. Review Google usage during demos and agree who watches refresh failures. |

A suggested end-to-end acceptance case is to save a preference and a calendar commitment, restart the app, then ask for a recurring event with a travel or weather limit. Check that the preference is read, the conflicting shift is excluded, matching shifts keep their verified links, and a calendar change only happens after approval.

## Known limitations

- **Metadata coverage.** A refresh reads available structured locations, addresses, registration links and attendance information. Coverage varies by publisher and page layout. A clear physical venue or address can establish in-person attendance. Venue clues include borough halls, churches, schools, auditoriums, museums, plazas, and named community, recreation or senior centers. Town hall wording alone is insufficient. Remote and hybrid evidence is checked first. A standalone meeting link with no physical venue evidence can correct an in-person label from a publisher calendar. Cleanup, planting, restoration, and stewardship at a compatible outdoor site can establish outdoor setting. A small venue-to-borough lookup fills common gaps. Remote or ambiguous wording limits inference. Hearings, meetings and workshops at libraries, city or borough halls, and community centers can be inferred to be indoors when attendance is in person and there is no outdoor cue. Missing evidence can exclude legitimate matches under strict filters. See the November 26 coverage audit below. Location text preserves publisher place names. Run the scraper on older catalogs to populate new fields.
- **Latency.** Cold model startup loads two ONNX sessions. Changing filters can change the whole document batch and trigger re-embedding. Live publisher verification may paginate entire feeds. Geocoding, routing and hourly forecasts add network round trips per distinct lookup. Measure model startup separately from ranking, publisher verification, and live provider calls.
- **Possible latency improvements.** Reuse a loaded ranker across requests, cache each event embedding by text and model version, and verify individual publisher pages when they confirm the specific shift. A short publisher cache trades freshness for speed. These are deployment or future implementation options.
- **Personalization.** Explicit dismissals affect occurrence scores. Broader reranking by user history, distance and recency remains unimplemented. Travel duration can be a hard constraint. Likes currently record feedback only.

### Snapshot and coverage reference

The shipped review database has **926 event rows** and **926 source mappings** across 11 publishers. The stored statuses are 871 scheduled, 48 past, and 7 unconfirmed. Scheduled start dates span November 26, 2026 through May 27, 2027. These are snapshot counts. Search applies the current date and can also exclude results during live verification.

Among the 871 scheduled snapshot rows, 871 have a start time, 806 have an end time, 29 have a venue name, and 49 have a street address after location normalization. All 871 lack a separate registration URL. The original source coverage table below is measured on the bundled snapshot before newer local rules or Gemini enrichment. A source occurrence is a publisher mapping to an event. A deduplicated event may have multiple mappings, so occurrence and event counts can differ.

For comparison, the later local November 26 refresh reported borough for **832 of 870** scheduled source occurrences, attendance for **865 of 870**, and base setting for **119 of 870**. The separate audit of that refreshed catalog reported 750 enrichment rows and 181 added settings, for about 300 of 870 with an effective setting. Those are historical local measurements, and the refreshed database is separate from the archive. An enrichment row can be empty or stale, so the row count alone says little about effective coverage.

For a fresh coverage report, run the scraper and retain its timestamp and per-source output. To measure effective coverage, apply the same fingerprint and label precedence as search before counting. Label the denominator as event rows, source occurrences, or query-eligible shifts. A populated field is a coverage observation. Its accuracy requires a publisher spot-check.

#### Original bundled snapshot by publisher

| Publisher | Occurrences | Borough known | Attendance mode known | Setting known |
|---|---:|---:|---:|---:|
| Bronx River Alliance | 11 | 11/11 (100.0%) | 11/11 (100.0%) | 2/11 (18.2%) |
| Brooklyn CB17 | 10 | 10/10 (100.0%) | 10/10 (100.0%) | 0/10 (0.0%) |
| Brooklyn Public Library | 10 | 10/10 (100.0%) | 10/10 (100.0%) | 0/10 (0.0%) |
| Forest Park Trust | 8 | 8/8 (100.0%) | 0/8 (0.0%) | 0/8 (0.0%) |
| Hands Off NYC | 3 | 0/3 (0.0%) | 0/3 (0.0%) | 0/3 (0.0%) |
| Hope for New York | 57 | 33/57 (57.9%) | 0/57 (0.0%) | 0/57 (0.0%) |
| Manhattan CB4 | 9 | 9/9 (100.0%) | 9/9 (100.0%) | 0/9 (0.0%) |
| NYC Council | 55 | 0/55 (0.0%) | 55/55 (100.0%) | 10/55 (18.2%) |
| NYS Senate | 1 | 0/1 (0.0%) | 1/1 (100.0%) | 0/1 (0.0%) |
| New York Cares | 706 | 674/706 (95.5%) | 29/706 (4.1%) | 0/706 (0.0%) |
| Riders Alliance | 1 | 0/1 (0.0%) | 0/1 (0.0%) | 0/1 (0.0%) |
| Total | 871 | 755/871 (86.7%) | 125/871 (14.4%) | 12/871 (1.4%) |

### Evaluation handoff

Run a publisher refresh and an end-to-end search to evaluate live behavior. Record the catalog date, model IDs, query, filters, and elapsed time. For offline evaluation, use a temporary catalog copy or a read-only SQLite connection.

| Evaluation slice | Cases and what to record |
|---|---|
| Search quality | Label relevant occurrences for an assortment of topical queries. Include hard negatives and no-match cases. Record group and shift metrics separately, with numerator and denominator, and check misses at local eligibility, shortlist/rerank, and external verification. Avoid presenting model scores as probabilities. |
| Metadata quality | Sample by source, field, and disagreement direction. Separate base labels, valid Gemini overrides, and unknowns. Match the publisher date and time before adjudicating. Include hybrid Council/community-board listings, vague volunteer venues, title-only destination cues, online-only false positives, and shifts at mixed-setting events. Treat availability, venue accuracy, and metadata completeness as distinct outcomes. |
| Hard filters and explanations | Test each filter with a verified match, a verified mismatch, and a missing-detail case. Test setting relaxation with an explicit user confirmation, a hybrid shift with and without physical constraints, a route-provider failure, and an out-of-window forecast. Report false inclusions, exclusions, and whether the user explanation follows the actual diagnostic. |
| State and security | Check that refreshing preserves linked occurrence IDs, cached labels go stale after input changes, and quota failures preserve completed batches. Test expired or reused approval tokens, cross-user actions, malicious publisher text, and an invalid provider call. Keep evaluation outputs free of secrets and private user records. |
| Latency and source coverage | Time a publisher-only refresh with `--gemini-max-requests 0`, a capped or full Gemini refresh, cold and warm model startup, and user searches with and without provider calls. Record which publishers completed, how many source occurrences were checked, and whether live verification or quota limits reduced output. |

The bundled snapshot has no Gemini labels. Use the refreshed local catalog for real cached-label checks. If you construct synthetic labels for controlled tests, distinguish those results from a publisher or Gemini accuracy audit.
