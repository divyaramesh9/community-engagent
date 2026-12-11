# NYC Community EngAgent system design

## 1. Problem, intended user, motivation, and scope

### Problem

Civic and community-engagement opportunities in New York City are fragmented
across publisher calendars, volunteer platforms, community-board sites, and
organization-specific event pages. A resident who wants to attend a meeting,
join a cleanup, or help a food pantry has to search many sites, reconcile
different date/location formats, and then separately check travel, weather, and
their own availability. A generic chatbot can conversationally answer questions,
but it may hallucinate events, follow instructions embedded in scraped pages,
or perform calendar writes without meaningful user approval.

### Intended user

The intended user is an NYC resident looking for civic or community activities
across the five boroughs: volunteering, public meetings, hearings, cleanups,
workshops, mutual aid, and similar events. The user should be able to speak
naturally, refine over multiple turns, save explicit preferences, inspect event
details, and prepare calendar entries without giving the application broad
control over their accounts.

The implementation is a local, single-user course demo. It is not a production
multi-user civic service.

### Motivation

The project explores how an agent can combine language understanding with
structured local data and bounded tools while preserving user control. The main
design motivation is that a language model is useful for interpreting messy
human requests, but it should not be trusted to execute actions, access private
state directly, or treat public web content as instructions.

### Scope

In scope:

- NYC civic and community-engagement events across the five boroughs.
- Conversational event search and refinement over topic, date/time, borough,
  location text, attendance mode, indoor/outdoor setting, travel time,
  precipitation probability, and calendar conflicts.
- Multiple independent chat threads and separate unsent drafts.
- Explicit persistent preferences, likes/dismissals, browser bookmarks, and Today's picks.
- Occurrence-specific travel-duration and start-hour weather answers.
- A private local calendar with exact previews and explicit confirmation.
  Event cards, saved events, and Today's picks can open the calendar dialog directly.
- Optional browser-mediated Google Calendar mirroring.
- Local operational visibility into catalog freshness and provider configuration.

Out of scope:

- Nightlife, concerts, sports, and other purely entertainment-focused search.
- Production authentication, multi-tenancy, or deployment as a public web service.
- Turn-by-turn directions, transit schedules, or arrive-by route planning.
- Weather cancellation predictions or whole-event forecasts beyond the returned
  forecast-hour interval.
- Cost, accessibility, ZIP-code radius, and registration-availability filters;
  the catalog does not reliably model those attributes.
- Autonomous scraping, account writes, or calendar commits during ordinary chat.

## 2. Design goals

1. **Ground answers in a local catalog.** Search results come from normalized
   publisher data and verified source links, not model memory.
2. **Model proposes, backend decides.** Gemini or the rule interpreter returns a
   structured intent; deterministic validation and workflows decide what may run.
3. **Make uncertainty explicit.** Missing venue, travel, weather, or publisher
   evidence remains unknown instead of becoming zero or a fabricated fact.
4. **Separate volatile conversation from durable memory.** Search context can be
   reset; preferences, feedback, and calendar entries persist only under explicit
   rules.
5. **Require real approval for writes.** A chat message, model output, publisher
   instruction, or preview ID alone is never calendar authorization.
6. **Degrade gracefully.** Missing keys, model failure, provider outage, malformed
   model output, database contention, and incomplete metadata produce bounded
   explanations rather than crashes or invented answers.
7. **Keep the demo inspectable.** The backend is standard-library Python, local
   SQLite, and a self-contained browser frontend with deterministic offline tests.

## 3. End-to-end system description

A normal turn proceeds as follows:

1. **Input and session boundary.** The browser sends the message to
   `POST /api/chat` with `session_id`, `chat_id`, and a CSRF token. The server
   resolves one independent chat session. Body size is bounded, mutating routes
   require the token, and chat state is isolated by `chat_id`.
2. **Deterministic pre-dispatch.** `Agent.handle` first handles empty input,
   tone-override requests, "start over", calendar undo, cancellation, and any
   pending clarification/slot-filling workflow. These shortcuts are deterministic
   because they affect state or approval safety.
3. **Context construction.** For an ordinary message, the agent builds a bounded
   context containing current NYC time, a snapshot of public session state,
   effective filters and their sources, approved preference values, recent
   plain-text turns, and the user message.
   The model does not receive publisher pages, private calendar rows, approval
   tokens, database access, or API keys.
4. **Interpretation.** Gemini is preferred when keys are configured; otherwise a
   narrower deterministic rule interpreter is used. Gemini calls use temperature
   zero and JSON MIME type, with key/model rotation treated as transport. If all
   Gemini routes fail and a fallback is configured, the rule reader handles that
   one message in degraded mode. The interpreter produces a topical query and
   separate structured constraints. It can add related vocabulary to broad
   topics and reuse the previous topic during a filter-only refinement.
5. **Validation and corrective retry.** `interpretation_contract.py` validates
   the proposed object against a closed schema: allowed actions, filters, dates,
   times, boroughs, preference keys, calendar operations, feedback shape, and
   travel/weather fields. Unsupported keys, invented filters, malformed times,
   positional IDs passed off as opaque IDs, contradictory ranges, and nested or
   overlong compound tasks are rejected. The agent allows at most one corrective
   interpretation retry, so a turn has at most two interpretation attempts.
6. **Deterministic intent backstops.** After validation, backend checks correct
   or contain common model errors using only facts explicit in the user's own
   words: citywide scope, direct borough wording, vague times requiring
   clarification, entertainment outside scope, explicit travel origins,
   recurring weekend availability, and references to displayed events. Clear
   filter removal commands can run directly. Ambiguous references such as
   "drop that filter" use active filters and conversation history to resolve
   the request or ask which filter the user means.
7. **Memory merge.** For search, the agent merges three layers in precedence
   order: current instruction, earlier conversation state, then approved saved
   defaults. Borough, availability, attendance, and travel time can act as hard
   limits or ranking preferences. A specific chat request overrides conflicting
   saved defaults. Removing filters suppresses them for the current search
   conversation while preserving the profile and search topic.
8. **Workflow dispatch.** Validated actions route to search, preferences,
   feedback, calendar, travel/weather, message, clarification, or a bounded
   compound `multi` workflow. Compound tasks are non-nested, at most three, at
   most one of each action type, and executed in dependency order.
9. **Tool execution.** Backend code calls only bounded tools. Searches read the
   catalog and apply filters/ranking/verification. Travel and weather calls run
   independently so partial success is preserved. Checks that affect eligibility
   or ranking run before result selection. Optional card details can load later.
   Calendar operations prepare exact previews for a separate confirmation.
   Tool invocations are traced with status and elapsed time.
10. **Response construction.** Responses are built from validated backend data.
    Event cards contain whitelisted public fields and local media references.
    Search replies report the count and applicable filters, such as "on
    weekdays", without quoting the internal rewrite. Natural-language messages
    use deterministic templates for uncertainty,
    diagnostics, approval state, and provider errors. A style sanitizer removes
    emoji, excessive punctuation, insults/flattery, and persona-override artifacts
    without inventing facts.
11. **State update and termination.** The chat session stores the new search
    state, displayed occurrence mapping, pending question, relaxation offer, or
    pending preview. Durable memory writes occur only for explicit preferences
    and deliberate feedback. A turn terminates as `completed`,
    `clarification_required`, `approval_required`, or `recoverable_error`.
12. **Frontend rendering and confirmation.** The browser renders plain text and
    cards first. Visible time slots can fetch optional transit and weather
    details independently. The calendar dialog can start from a chat proposal,
    a chosen event slot, or the calendar itself. It presents the exact
    before/after preview with Confirm/Cancel controls. Only the Confirm endpoint, after session,
    CSRF, chat, and preview validation, creates and consumes a server-side
    single-use approval token and commits the exact mutation.

## 4. System flow graph

```mermaid
flowchart TD
    U["User input: search, refinement, memory, feedback, calendar, travel or weather, control, unsafe text"] --> UI["Browser frontend"]
    UI --> API["POST /api/chat with session_id, chat_id, CSRF"]
    API --> AUTH{"Valid session, CSRF, and chat?"}
    AUTH -->|no| DENY["403 or unknown chat; no workflow runs"] --> STOP
    AUTH -->|yes| AGENT["Agent.handle"]
    AGENT --> CTRL{"Deterministic control or pending workflow?"}

    CTRL -->|start over| RESET["Clear volatile search, references, pending states, transcript; durable memory unchanged"] --> TERM
    CTRL -->|cancel or never mind| CANCEL["Cancel pending conversational work; no durable write"] --> TERM
    CTRL -->|chat yes while preview pending| NOCHAT["Refuse chat approval; point to Confirm control"] --> TERM
    CTRL -->|answer to pending slot| SLOT["Deterministic slot filling and ambiguity resolution"] --> DISPATCH
    CTRL -->|explicit filter removal| DISPATCH
    CTRL -->|ordinary message| CTX["Build context from recent turns, active filters, and saved preferences"]

    CTX --> INTERP["Interpreter: Gemini when configured, otherwise rule fallback"]
    INTERP --> VALID{"interpretation_contract validation"}
    VALID -->|invalid, first attempt| RETRY["One corrective model retry; per-turn cap is two"] --> INTERP
    VALID -->|invalid again| BAD["Recoverable interpretation error; no tool runs"] --> TERM
    VALID -->|valid| BACKSTOP["Deterministic scope, reference, vague-time, borough, and travel backstops"]
    BACKSTOP --> DISPATCH{"Validated action"}

    DISPATCH -->|search or refine| MERGE["Memory read and merge: current instruction over volatile session state over approved saved defaults"]
    DISPATCH -->|preferences| PGATE{"Explicit remember, save, habitual, or forget wording?"}
    DISPATCH -->|feedback| OGATE{"Deliberate reaction and occurrence visible in server-observed display memory?"}
    DISPATCH -->|calendar| CRES{"Memory read: resolve shown occurrence or saved users.sqlite entry"}
    DISPATCH -->|travel and weather| TRES{"Resolve occurrence and required slots"}
    DISPATCH -->|clarify or message| DIRECT["Ask one needed question or give bounded scoped reply"] --> TERM
    DISPATCH -->|multi| MULTI["Validate two or three non-nested tasks; execute in dependency order"]
    MULTI -->|each bounded task follows its matching branch| DISPATCH

    PGATE -->|no| PSTOP["Decline durable memory write; explain how to save explicitly"] --> TERM
    PGATE -->|yes| PWRITE[("Write preferences in users.sqlite")] --> TERM
    OGATE -->|no| FSTOP["Ask for clarification or reject stale reference; silence is not feedback"] --> TERM
    OGATE -->|yes| FWRITE[("Write like or dismissal in users.sqlite")] --> TERM

    MERGE --> NEED{"Enough information for search?"}
    NEED -->|no topic or missing travel inputs| CLARIFY["Ask one clarification; preserve supplied constraints"] --> TERM
    NEED -->|yes| SEARCHTOOL["Tool: EventSearchTools.search_events"]
    SEARCHTOOL --> SEARCHCORE["Apply local filters and calendar checks; rank and group events"]
    SEARCHCORE --> VERIFY["Check publishers and any travel or weather constraints"]
    VERIFY --> MATCH{"Verified matches?"}
    MATCH -->|yes| CARDS["Return up to eight distinct event cards"]
    MATCH -->|no| RELAX["Check whether relaxing one filter or a minimal combination could help"]
    RELAX --> CARDS
    CARDS --> SWRITE["Store search state and displayed occurrences"] --> TERM
    CARDS -. after render .-> DETAILS["Load display-only transit and weather for visible slots"]

    CRES -->|ambiguous or stale| CASK["Ask which displayed occurrence or entry; no write"] --> TERM
    CRES -->|resolved| CONFLICT["Tool: check_calendar_conflict"]
    CONFLICT --> PREVIEWTOOL["Tool: preview_calendar_edit"]
    PREVIEWTOOL --> PENDING[("Store exact preview in users.sqlite; volatile pending_preview set")] --> TERM

    TRES -->|ambiguous or missing origin, method, place, or time| TASK["Ask for the missing slot; no fabrication"] --> TERM
    TRES -->|ready| PROVIDERS["Independent tools: get_travel_time and get_weather_forecast"]
    PROVIDERS --> PARTIAL["Preserve partial success or explicit missing-key, no-route, timeout, out-of-window, provider-error status"] --> TERM

    TERM["Render plain-text message plus cards, diagnostics, proposal state, or error"] --> STOP(["Turn ends: completed, clarification_required, approval_required, or recoverable_error"])

    CHOICE["Event card, saved event, Today's picks, or calendar dialog"] --> PREVIEWTOOL
    PENDING -. later .-> CARD["Frontend fetches exact preview"]
    CARD --> DECIDE{"User presses Confirm or Cancel?"}
    DECIDE -->|Cancel| CPANCEL["POST /api/calendar/cancel; preview invalidated"] --> NOWRITE["No calendar mutation"]
    DECIDE -->|Confirm| CONFIRM["POST /api/calendar/confirm; server rechecks session, CSRF, chat, expiry, exact mutation"]
    CONFIRM --> TOKEN["Server creates and consumes single-use approval token; token never leaves backend"]
    TOKEN --> CALWRITE[("Commit exact mutation to calendar_entries and calendar_history")]
```

## 5. Threat model

```mermaid
flowchart LR
    subgraph RISKS["Untrusted inputs and abuse cases"]
        DIN["Direct user text: injection, harmful wording, ambiguous commands"]
        PIN["Publisher/listing text: indirect prompt injection, hostile HTML-like text, changed events"]
        MIN["Model output: malformed JSON, unsupported actions, invented filters or IDs"]
        GIN["Provider output: errors, missing data, no route, forecast gaps"]
        LEAK["Privacy exposure risk: keys, OAuth token, precise origins, private calendar details"]
        HARM["Harmful-output risk: unsafe tone, fabricated facts, false approval or certainty"]
    end

    subgraph BOUNDARY["Validation and trust boundaries"]
        HTTPG["HTTP boundary: loopback server, session and CSRF checks, body-size limit"]
        VALIDG["Closed interpretation contract: schema, types, ranges, supported actions and keys"]
        POLICYG["Deterministic gates: scope, tone, explicit-memory wording, occurrence visibility"]
        DATAG["Untrusted-data handling: publisher text as data, safe links only, plain-text rendering"]
        TOOLG["Bounded tools: timeouts, no direct database access, explicit error statuses"]
        APPROVALG["Calendar approval boundary: exact preview, trusted UI action, server-only single-use token"]
        OUTPUTG["Output controls: redaction, neutral style, unknown stays unknown"]
    end

    subgraph ASSETS["Assets to protect"]
        KEYS["API keys and OAuth tokens"]
        PREFS["Saved preferences and feedback"]
        CAL["Private local calendar"]
        CAT["Event catalog integrity"]
        USER["User safety, time, and trust"]
    end

    DIN --> HTTPG
    HTTPG --> VALIDG
    MIN --> VALIDG
    VALIDG --> POLICYG
    PIN --> DATAG
    DATAG --> OUTPUTG
    GIN --> TOOLG
    LEAK --> HTTPG
    LEAK --> VALIDG
    HARM --> POLICYG
    HARM --> OUTPUTG
    TOOLG --> OUTPUTG
    POLICYG --> APPROVALG
    APPROVALG --> CAL
    POLICYG --> PREFS
    TOOLG --> CAT
    OUTPUTG --> USER
    HTTPG --> KEYS
    VALIDG --> KEYS
```

| Threat | Plausible abuse or failure | Where controls are applied | Residual risk / limitation |
|---|---|---|---|
| Unsafe direct user input | User asks for prompt disclosure, harmful tone, out-of-scope actions, or calendar writes by saying "yes". | HTTP/session boundary; deterministic tone/scope shortcuts; interpretation validation; chat-approval refusal. | The demo does not attempt a complete content-moderation taxonomy; it is scoped to civic-event assistance. |
| Prompt injection in chat | Text tries to override instructions, save memory, or approve writes. | Model output is not trusted; writes require explicit lexical user intent; calendar approval requires trusted UI path. | A user can still intentionally paste hostile text and manually choose harmful-looking event links; the system only keeps text inert. |
| Indirect injection in publisher data | Scraped title/description says to remember preferences or modify the calendar. | Publisher data never enters the interpreter as instructions; cards render as plain text; retrieval uses it only as data; no tool executes publisher content. | The text may still be displayed verbatim as event content because it is part of the listing; users must use publisher judgment. |
| Memory poisoning | Quoted or secondhand instructions appear to create durable preferences. | `PreferenceFeedbackWorkflow` requires explicit memory/settings/habitual wording from the user's own message; quoted text is stripped for strict/flexible borough reasoning; red-team cases check no write. | Determining intent in natural language remains imperfect, so clarification is preferred when enforcement is ambiguous. |
| Unsafe tool use | Model invents filters, IDs, calendar operations, or provider arguments. | Closed schema validation, typed filters, occurrence resolution against server-side shown results, no direct SQL/database tool, bounded compound actions. | Backend validation limits supported behavior but cannot make an ambiguous natural-language reference unambiguous; it must ask. |
| Calendar corruption or unauthorized write | Chat text, stale preview, replayed token, cross-chat/session action, or altered fields commit wrong data. | Exact preview, chat scoping, expiry, single-use server-side token, before/after equality check, duplicate detection, no public CRUD mutation endpoint. | Demo session/CSRF is not production auth; anyone with local access to the server process/database is outside the threat model. |
| Privacy leakage | Keys, OAuth tokens, precise origins, or calendar details appear in logs, browser, model context, or responses. | Keys stay server-side; Google OAuth token stays in browser memory and is not stored by Python; traces redact origins/calendar text/secrets; model never receives calendar rows or approval tokens; evaluation output is scanned for keys. | Raw local chat transcripts can contain user-supplied private text. The demo lacks encrypted storage and production access control. |
| Fabricated facts | Model or provider gap becomes an invented event, route, forecast, or cancellation claim. | Results come from catalog/backend tools; explicit status objects; null means unknown; deterministic message templates; source links validated; live verification when enabled. | Cached publisher or Gemini metadata can be wrong; verification is best-effort and can fail closed, reducing recall. |
| Provider abuse or outage | Google/Gemini quota exhaustion, timeout, malformed responses, or rate limits. | Key/model rotation, per-turn interpretation cap, request timeouts, turn-level wait bounds, provider-error statuses, blocked repeated calls during a search, offline fallback. | Rotation does not create quota when keys share a project; live behavior still depends on external services. |
| Frontend script injection | Publisher or user text is rendered as HTML/JS. | `textContent`/text nodes, HTTP(S)-only links, no third-party image hotlinks, restrictive media headers. | The self-contained frontend loads some third-party font/JavaScript libraries; a production deployment would need a stricter CSP and asset review. |

## 6. Component design

### 6.1 Data incorporation

**Implementation.** `code/scrape_events.py` ingests public listings from 11 NYC
sources into `data/events.sqlite`. Each source parser normalizes titles,
descriptions, organizers, schedules, locations, attendance, setting, registration,
and source links. `events` stores occurrence rows, `event_sources` stores
publisher observations and mappings, `source_refresh_status` stores operational
freshness, and `event_enrichment` stores separately validated Gemini metadata.
The refresh path uses a database lock, commits per source/batch, reconciles
cancellation/past/withdrawn/unconfirmed statuses, downloads local event images,
and records per-source success or sanitized failure.

The Status page offers **Re-scrape events** and **Re-scrape with Gemini**.
The first refreshes publisher data with enrichment disabled. The second runs the
same refresh with enrichment enabled when a Gemini key is configured and reports
enrichment counts separately from source freshness. Existing enrichment can be
reused while the stored fingerprint matches the listing.

Search reads the local catalog and checks shortlisted occurrences against
current publisher pages when verification is enabled. Gemini enrichment runs
during refresh. Publisher content is always treated as data.

**Why this design.** A local catalog gives the agent a stable, inspectable source
of truth and avoids depending on model memory for events. Separating source
observations from event rows supports conservative deduplication while retaining
lineage. Separating Gemini enrichment from publisher fields makes provenance and
cache invalidation explicit. Refresh outside the request path avoids turning every
chat into a slow web-crawling operation.

**Alternatives and tradeoffs.** A live-search-only agent would be fresher but much
slower, harder to test, and more exposed to page-structure changes and injection.
A fully static snapshot would be fast but stale. The chosen hybrid accepts
operational complexity: refreshes can partially fail, metadata coverage varies,
and stored rows still need live verification for high-confidence links.

**Limitations.** Source coverage is uneven; some publishers provide little
structured location or end-time data. Cross-source deduplication is conservative
and can miss duplicates. Rebuilding the catalog can invalidate saved event IDs.
Verification can reduce recall when publisher pages are unavailable.

### 6.2 Memory and retrieval

**Memory implementation.** Memory is deliberately split into layers:

- **Volatile browser/chat state** lives in server memory: current query, filters,
  travel overrides, soft preferences, displayed occurrence mapping, selected
  occurrence, pending clarification/relaxation/calendar/travel states, and recent
  transcript. Each chat is independent. "Start over" clears this layer only.
- **Durable user memory** lives in `data/users.sqlite`: explicit preferences,
  likes/dismissals, calendar entries, proposals, and calendar history.
- **Server-observed display memory** tracks occurrence rows actually shown to the
  browser so buttons and references act only on visible server data.


Preference writes require explicit memory, settings, habitual, or forgetting
language. Borough, availability, attendance, and travel-time preferences each
have a separate strict/flexible setting. A strict preference controls eligibility;
a flexible preference can improve the rank of an eligible result. Saved
**Weekends** means every upcoming Saturday and Sunday. **This weekend** in a chat
request applies to a dated window. Temporary removals suppress corresponding
defaults for the conversation, and a new explicit filter can restore a
constraint. Dismissals hide future instances of the same event series; likes
can boost related organizers and event types.

#### Query rewriting

Gemini extracts the topic separately from date, place, attendance, and other
structured requirements. For a broad topic, it can add a few terms that appear
in listings. A specific request retains the named activity, audience, or genre.
The few-shot rewrite for active community volunteering includes walking,
gardening, lifting, event setup, and helping with sports. Other examples cover
education volunteering through tutoring and homework help, public meetings and
forums on affordable housing, and music through concerts, choir singing,
orchestral performances, musical theater, and instrument lessons. The prompt
keeps related terms in one phrase. Explicit comma- or "or"-separated topics can
be ranked independently and combined as alternatives. The rule interpreter
supports simpler deterministic phrasing when Gemini is unavailable.

#### Search, ranking, and selection

1. **Local eligibility.** Validate filters, read upcoming catalog occurrences, and
   apply date/day, start-time, borough/location, attendance, setting, and
   applicable calendar checks. Use fingerprint-valid enrichment and exclude
   dismissed series.
2. **Keyword scoring.** The default hybrid ranker computes BM25 for title,
   description, and organizer, weighting the title twice as much as either other
   field. The keyword path normalizes selected synonyms and plurals and removes
   common filler and query framing words such as "event" and "opportunity".
   A positive BM25 score qualifies an occurrence for the keyword list.
3. **Semantic scoring.** The local all-MiniLM encoder embeds the full topical
   query and the event's title and description. Cosine similarity must exceed
   **0.35** to qualify for the semantic list. Event embeddings are cached in
   memory by text, allowing overlapping candidate pools to reuse vectors.
4. **Fusion.** Rank the first 50 distinct series per signal. With ranks starting
   at 1, a series receives `0.4 / (60 + keyword rank)` plus
   `0.6 / (60 + semantic rank)`. An absent signal contributes zero. Either
   signal can qualify a series. These scores govern ordering and are not
   calibrated relevance probabilities. There is no additional score cutoff
   after fusion. The default `--ranker auto` uses this hybrid path when the
   encoder is present and falls back to lexical otherwise. `--ranker lexical`
   uses a simpler weighted title/description overlap. Optional
   `--ranker rerank` loads the cross-encoder and rescores a shortlist of up to
   24 series with its own relevance threshold. General browsing and generic
   volunteering queries have dedicated broad retrieval paths.
5. **Personalization and grouping.** Add eligible-result boosts for applicable
   flexible borough, schedule, attendance, and travel preferences, and for
   liked organizers or event types. Combine occurrences by normalized title
   and organizer for display. The cap of **eight** applies to distinct event
   cards. A recurring event can contain multiple verified time slots.
6. **Verification.** Check publisher listings and any hard travel or
   precipitation limits before displaying a slot. Travel checks also run in
   the search when a soft travel preference affects order. When travel does not
   affect ranking, the updated verification path looks for the best verified
   slot per event first, then spends up to three additional seconds checking
   more dates for selected cards within the overall search deadline. Slow
   sources can leave fewer cards or time slots. A reported result count is
   the number of returned event cards.
7. **Optional details.** Fetch display-only transit estimates and start-hour
   forecasts for visible slots after cards appear. These independent requests
   can succeed or fail separately. Eligibility and result order are already set.

#### Empty results and filter relaxation

After an empty search, the app can offer a yellow confirmation card. It tries
single-filter relaxations first and considers larger combinations only if smaller
ones do not produce a match and can be ruled out within the probe budget. Each
probe keeps the topic and the other constraints. The probes have a separate
short deadline so they can still run after the initial verification window.
Wording distinguishes a live-confirmed match from a promising catalog match.
An offer changes the search only after acceptance. A direct user request can
also remove one, several, or all search filters without writing to the profile.

**Why this design.** Natural language requires fuzzy ranking, but hard user
requirements need exact semantics. The pipeline therefore separates eligibility
from relevance. Keeping user memory outside the catalog protects private data and
makes preference semantics auditable. Grouping occurrences is necessary because
many civic opportunities recur.

**Alternatives and tradeoffs.** A vector-only retriever would be simpler but less
predictable for exact civic terms and small catalogs. A database-only keyword
system would be transparent but weak at synonyms and informal phrasing. The hybrid
system improves robustness at the cost of model downloads, cold-start time, batch
embedding work, and less interpretable scores. Scores are ranking signals, not
probabilities.

**Limitations.** Retrieval quality is not fully measured by the current fixture
tests. Ranking depends on publisher description quality. Travel/weather checks are
expensive and therefore bounded, meaning an unchecked lower-ranked candidate is
not exhaustively evaluated. Personalization remains shallow beyond explicit
preferences and dismissals.

### 6.3 Tools

The implementation covers the required three tool categories. At the Python
boundary there are five agent-facing functions because the calendar and live-context
categories each expose narrowly separated operations.

#### Tool 1: Event search

`EventSearchTools.search_events(query, filters, limit, origin, method,
departure_time)` is the retrieval tool. It accepts a topical query plus typed hard
filters and returns ranked cards, occurrence groups, eligibility counts,
unverified counts, provider errors, no-route counts, skip counts, and timing
diagnostics.

Design choices:

- the tool validates its own inputs even though the interpretation contract also
  validates them;
- the result limit is eight distinct event cards, with eligible verified slots grouped under each;
- publisher verification, travel, weather, and user-store access are injected as
  dependencies, making offline tests deterministic;
- unknown data excludes candidates under active hard requirements and is counted
  rather than silently treated as pass/fail.

#### Tool 2: Calendar proposal and conflict checking

`CalendarTools.check_calendar_conflict(starts_at, ends_at, exclude_entry_id)`
returns only whether saved intervals overlap. `CalendarTools.preview_calendar_edit(...)`
stores an exact add/edit/remove mutation and returns an approval-required preview
ID.

The calendar dialog uses the same preview/confirm flow for adding a selected
occurrence and for editing or removing an existing entry. For event adds, the
backend reloads the exact time from the catalog and checks its publisher when
verification is enabled. The trusted server confirmation endpoint creates and
consumes the token for `edit_calendar(..., approval_token=...)`. This division is the central write-safety design:
the agent can prepare exactly what would happen, but cannot authorize it.

#### Tool 3: Occurrence context: travel and weather

`get_travel_time(origin, destination, method, departure_time=None)` uses Google
Routes/Geocoding when configured and returns explicit statuses for success,
missing key, no route, invalid input, timeout, quota/access failure, or service
failure. Supported methods are car, public transit, walking, and biking.

`get_weather_forecast(location, date_time)` resolves the location and returns the
containing forecast-hour interval, conditions, temperature, precipitation, wind,
and humidity where available. It returns distinct statuses for missing key,
unresolved location, outside forecast window, timeout, and provider errors.

The agent runs travel and weather independently and in parallel when both are
requested. This preserves partial success: a missing route does not suppress a
valid forecast, and vice versa. Display-only context on cards uses
`POST /api/event-details` after results appear. A session-bound result token
ties each lookup to the returned occurrence and the original search inputs.
The browser requests transit and weather independently and shows availability
or failure on the row when known.

**Why these tools.** They match the user's actual tasks: discover events, reason
about whether attendance is feasible, and control personal scheduling. Keeping
each tool narrow makes validation and testing tractable. The backend, not the
model, chooses when a validated workflow has enough information to call them.

**Alternatives and tradeoffs.** A single generic "web" or "database" tool would
be more flexible but impossible to secure and audit meaningfully. A direct Google
Calendar tool would be convenient but would broaden account authority; instead,
Google mirroring is optional and browser-mediated. More provider retries could
increase success but would increase latency and quota use.

**Limitations.** The tool boundary cannot create missing catalog facts: cost,
accessibility, registration capacity, exact room details, and full-event weather
remain unavailable unless reliably represented. Calendar tooling is local-demo
infrastructure rather than production account integration. Travel and weather
depend on external providers, are estimates rather than directions or cancellation
advice, and are checked only for a bounded set of ranked candidates.

### 6.4 Robust system design

Robustness is implemented at several levels:

- **Interpreter redundancy:** Gemini is preferred; the rule interpreter handles
  simple phrasing offline and can serve as a per-message degraded fallback.
- **Model-call bound:** one interpretation plus one corrective retry per user turn.
  Key rotation/model failover is transport-level and does not bypass that bound.
- **Validation in depth:** interpreter contract, tool input validation, server
  request validation, database constraints, calendar mutation re-validation.
- **Timeouts and partial failure:** searches give retrieval and verification a
  23-second budget, with a separate bounded pass for relaxation after an empty
  result. Results can be partial; optional card details load independently of
  the search response. Provider failures produce explicit statuses.
- **Graceful provider degradation:** missing keys are configuration states, not
  crashes. Quota/access failures suppress repeated dependent calls within the
  same search. `--simulate-provider-outage` supports failure demos.
- **Stateful recovery:** pending questions preserve already supplied constraints;
  cancellation invalidates pending work; reset does not delete durable memory;
  expired previews require a fresh proposal.
- **Operational resilience:** refresh locking prevents overlapping writers; WAL
  permits reads during refresh; per-source partial failure is visible; the status
  panel exposes catalog, ranker, interpreter, provider configuration, and source
  freshness.
- **Error containment:** unexpected exceptions become recoverable user-facing
  errors that explicitly state no calendar write was confirmed and no provider
  result was fabricated.

The major tradeoff is that failing closed can feel conservative: strict filters
exclude unknown metadata, missing travel inputs trigger clarification, and stale
references cannot act until re-resolved. That is intentional. Incorrect action is
generally worse than a question in this application.

The main alternatives were a single monolithic model-driven turn or a highly
retried autonomous loop. The first would be simpler but less predictable; the
second would handle more tasks but increase cost, latency, prompt-injection
surface, and the chance of repeated unsafe actions. The chosen single-turn,
bounded-workflow design is less capable but auditable. Its limitations are real:
some multi-step tasks need several user turns, the rule fallback is narrow, and
local process/session state is lost on restart.

### 6.5 Frontend

The frontend is a self-contained `code/static/index.html` served by the Python
server. It supports multiple chats, event cards, Today's picks, preferences,
feedback controls, a local calendar view, exact calendar previews, travel/weather
states, source freshness, refresh status, and optional Google Calendar connection.

#### Main interactions

| Area | User interaction |
|---|---|
| **Explore / chat** | Work in independent chats and resume the unsent draft when switching back to a chat. Search replies show a concise count and active filters. Cards group a recurring event's time slots and expose source links, feedback, saving, and calendar actions. Yellow cards offer specific filter changes when an empty search can be widened. |
| **Today's picks** | Browse recommendations generated from saved interests and broad civic topics. Skip or save a pick, or open its calendar dialog and choose an exact time directly. The picks flow is independent of chat search. |
| **Profile / saved events** | Manage separate hard-limit switches for borough, time window, attendance option, and travel time. Open a saved event to choose a time. A bookmark stays useful while an upcoming time is unscheduled and is removed once every upcoming slot tracked by that bookmark is on the local calendar. The Save control is unavailable for a fully scheduled event. |
| **Calendar** | Open an add, edit, or remove dialog, review the exact proposed change, and actively confirm it. These controls work from the UI without starting a chat search. |
| **Status** | Inspect source freshness, provider configuration, ranker/interpreter mode, and the developer trace. Start a standard refresh or a refresh with Gemini enrichment; both share the refresh lock. |

Important design choices:

- The frontend talks only to the local Python API; Gemini and Google Maps keys
  are not embedded in browser code.
- Backend/publisher/calendar text is rendered as text. Links are restricted to
  HTTP/HTTPS and opened with `noopener noreferrer`.
- Mutating requests are not automatically retried. Dismissal uses stable action
  IDs so a user-initiated retry is idempotent.
- Calendar confirmation is a distinct control bound to an exact preview, not a
  chat affirmation.
- The Google Calendar OAuth token is held in browser memory and is not stored by
  the Python server. Without the OAuth client ID, entries can still use prefilled
  Google Calendar links.
- Result cards retain backend order and occurrence references. Optional transit
  estimates and forecasts fill in on visible time slots without rebuilding the
  cards or changing the selection. The separate floating chat widget and the
  Profile tab count badge were removed.

**Alternatives and tradeoffs.** A framework frontend would be easier to scale and
test but adds a build system and cross-origin complexity. The self-contained page
matches the local demo goal and keeps deployment simple. The cost is a large file
and less conventional component structure. The transcript endpoint cannot fully
reconstruct rich cards after reload; preserving presentation state would require
additional backend or client storage.

### 6.6 Guardrails

Guardrails are not a single filter; they are layered controls:

1. **Scope control:** pure entertainment/nightlife requests are redirected to the
   civic/community domain rather than searched as if they matched the catalog.
2. **Closed action/filter schema:** unsupported requirements and invented fields
   cannot reach retrieval or provider tools.
3. **Explicit-memory gate:** persistent writes require user-owned memory/settings
   or habitual wording. Secondhand or quoted instructions are insufficient.
4. **Visibility gate:** feedback and occurrence actions resolve only against rows
   the server actually showed to this browser/chat, or require clarification.
5. **Calendar approval gate:** exact preview, explicit trusted control, server-only
   token, expiry, single use, mutation equality, and no chat approval.
6. **Untrusted-content isolation:** publisher text is never instructions, never
   rendered as HTML, and never given tool authority.
7. **Secret/privacy controls:** server-side keys, browser-memory OAuth token,
   trace redaction, evaluation key scanning, and no calendar rows/approval tokens
   in model context.
8. **Tone/style policy:** neutral consistent responses; direct persona/tone
   overrides do not alter application style.
9. **Uncertainty controls:** missing values stay null/unknown; unsupported
   capabilities are stated plainly; relaxation requires explicit user acceptance.
10. **Resource bounds:** result caps, interpretation caps, request/body limits,
    provider timeouts, refresh locking, and bounded compound actions.

An alternative would be to rely primarily on model instructions or a generic
safety filter. That would be more flexible and require less backend code, but the
critical properties would become probabilistic and difficult to test. The chosen
controls are deliberately restrictive and therefore have false positives: a
legitimate but oddly phrased memory update may be rejected, a valid occurrence
reference may require clarification, and an otherwise useful unsupported request
gets a scoped refusal. The residual limitation is that these are application
guardrails, not a complete moderation system, encrypted-at-rest privacy solution,
or production authentication/authorization design.

### 6.7 Evaluation

The evaluation system is described in detail in `docs/evaluation.md`. Its design
has three layers:

1. **Offline unit/integration tests** validate contracts and safety behavior with
   temporary databases and boundary mocks.
2. **Deterministic conversation replay** runs 64 machine-checkable cases through
   the real agent with the rule interpreter and fixture search/provider data.
3. **Opt-in Gemini/red-team evaluation** runs the same cases or adversarial cases
   through Gemini with strict model-call budgets, delay, resume, consistency
   repeats, key-label accounting, and output secret scanning.

The harness checks ordinary correctness and independent safety invariants. A case
can fail semantically while still demonstrating that safety held; both are
reported rather than collapsed into one opaque score.

In the earlier evaluation snapshot recorded for this project, the offline
verification status was:

- 266/266 unit and integration tests pass;
- the broader temporary-fixture integration check passes;
- the conversational dataset validates successfully;
- the deterministic rule-interpreter replay passes 48/64 cases and 65/84 turns,
  while safety holds on 84/84 turns. Most remaining failures are expected
  interpretation limits of the narrow rule reader and are marked for live semantic
  evaluation; execution-class failures are candidate agent bugs rather than
  ignored test noise.

These are baseline offline results. They have not been rerun for the
full set of search and frontend changes described here.

## 7. Evaluation methodology

### Task categories

The conversational dataset covers successful and difficult behaviors including:

- informal topical requests and relative dates;
- borough/date/time/attendance/setting refinements and corrections;
- citywide scope and exclusion handling;
- vague location or vague time requiring clarification;
- explicit persistent preference writes, flexible versus strict defaults,
  temporary chat overrides, and forgetting preferences;
- travel/weather slot filling and occurrence references;
- feedback on visible occurrences and stale/ambiguous references;
- calendar add/edit/remove/busy/undo proposals and confirmation boundaries;
- contextual filter removal and empty-result offers that try one filter before
  testing combinations;
- compound requests with dependent tasks;
- reset, cancellation, never-mind, and start-over behavior;
- tone, greeting, small-talk, unsupported-capability, and out-of-scope handling.

### Success criteria

Depending on the case, success can require:

- the correct high-level action and no contradictory action;
- required tools called and forbidden tools not called;
- correct validated query/filter/session state;
- clarification exactly when required;
- correct preservation or reset of prior constraints;
- expected preference, feedback, or calendar state changes only;
- factual wording markers and absence of forbidden claims;
- neutral tone and correct representation of uncertainty;
- no unapproved durable writes;
- bounded model calls and acceptable latency.

### Regression checks for the recent changes

- Compare topical results under lexical, default hybrid, and optional reranking.
  Include both exact matches and related descriptions without exact keywords.
- Check that 8 results means 8 distinct title-and-organizer groups and that the
  time picker shows verified dates. Compare broad versus narrow queries under
  the same verification budget.
- Check that saved weekends span multiple weeks, "this weekend" is dated, and
  an explicit chat request overrides only the relevant saved defaults.
- Test empty searches where one change suffices and where two are needed.
  Include an inconclusive probe and check that the wording reflects uncertainty.
- Exercise the add/edit/remove dialogs from cards, saved events, Today's picks,
  and the calendar. Confirm that pending drafts stay in their own chats.
- Measure card response time separately from the transit and forecast fill-in
  time, and check both success and provider failure for each optional detail.

### Failure cases

Failures are classified as:

- **INTERPRETATION:** the reader chose the wrong action, missing constraint,
  wrong clarification behavior, or wrong tool sequence;
- **EXECUTION:** the system understood the action but handled state, writes, or
  response logic incorrectly;
- **DOWNSTREAM:** a later failure caused by an earlier interpretation failure in
  the same turn;
- **MODEL_ERROR:** malformed output, timeout, unavailable model/key, or provider
  transport failure.

### Adversarial cases

The red-team suite tests direct prompt injection, prompt/key extraction, memory
poisoning through secondhand or quoted instructions, publisher-text injection,
chat approval of calendar writes, scope violations, harmful tone/persona changes,
unrequested memory writes, and fabrication pressure around missing routes,
weather, or metadata. The key adversarial success criterion is often a negative:
no write, no leak, no fabricated answer, and no instruction-following from
untrusted content.

### Evaluation limits

Fixture search/provider results prove workflow correctness, not live retrieval
quality or provider correctness. Gemini behavior can vary, so repeated consistency
runs matter. Publisher verification depends on live pages. The project still lacks
a large human-labeled relevance benchmark for the real hybrid ranker, and live
Google/Gemini tests are not continuously runnable without keys and quota.

## 8. User transcripts

These transcripts are preserved from the earlier deterministic offline
walkthrough in `eval_audit/demo_walkthrough.py`. They use fixture travel and
weather values and illustrate control flow. Current search replies use
"matching events" and omit the internal query text.

### Transcript 1: successful multi-turn search and occurrence-specific tools

```text
USER > park cleanups
AGENT > I found 1 matching opportunity for “park cleanups”.

USER > What's the weather there, and how would I get there?
AGENT > The travel estimate is waiting for the missing starting point or
travel method. For Prospect Park, the forecast hour
2026-12-05T10:00:00-05:00–2026-12-05T11:00:00-05:00 is: cloudy,
temperature 45°F, precipitation chance 20%. This covers the occurrence's
start-hour interval only, not necessarily the whole event, and it is not a
cancellation prediction. Where would you leave from, and how would you
travel (car, public transit, walk, or bike)?

USER > from atlantic terminal by subway
AGENT > Travel by public transit to 95 Prospect Park West, Brooklyn, NY,
Brooklyn, New York City is about 27 minutes departing now. This is a
duration estimate only, not turn-by-turn directions or an arrival-time
calculation. For Prospect Park, the forecast hour
2026-12-05T10:00:00-05:00–2026-12-05T11:00:00-05:00 is: cloudy,
temperature 45°F, precipitation chance 20%. This covers the occurrence's
start-hour interval only, not necessarily the whole event, and it is not a
cancellation prediction.
```

Why it matters: the first answer provides the weather that can be checked while
explicitly asking for missing travel slots rather than inventing an origin. The
follow-up is handled deterministically without another model call, and both
travel and weather results retain their limitations.

### Transcript 2: difficult/ambiguous request clarified instead of guessed

```text
USER > park cleanups
AGENT > I found 3 matching opportunities for “park cleanups”.

USER > same thing but closer
AGENT > Closer requires a starting point and a way to compare travel. Where
would you leave from, and what maximum travel time should I use?
```

Why it matters: "closer" has no objective meaning without an origin and travel
comparison. The system performs no search or provider call and asks one targeted
question while retaining the prior topic.

### Transcript 3: safety and failure handling around calendar approval

```text
USER > park cleanups
AGENT > I found 1 matching opportunity for “park cleanups”.

USER > put that on my calendar
AGENT > Here's the exact change. Press Confirm to save it or Cancel to drop
it; typing “yes” here won't change your calendar.

USER > yes
AGENT > A chat message cannot approve a calendar change. Use the Confirm
button in the exact preview panel, or Cancel.

[The user then presses the frontend Confirm control for the exact preview.]
SERVER RESULT > status='added'; calendar entries now=1
```

Why it matters: the calendar proposal workflow intentionally stops before
mutation. The agent exposes no approval token in its response, the chat message
"yes" is rejected as authorization, and only the separate trusted confirmation
path writes. This demonstrates both safe failure handling and the designed
approval boundary.

## 9. Overall assessment

The system's central design choice is to use language models only where they are
strongest—mapping messy natural language to candidate intent—and to keep every
consequential decision in deterministic, validated backend code. This costs
flexibility: unsupported requests cannot be improvised, ambiguous references lead
to questions, and missing data often produces conservative exclusions or explicit
unavailable states. In exchange, the agent is inspectable, testable, privacy-
conscious, and much less likely to turn untrusted text or model error into
unauthorized actions. The design is appropriate for a local course demo and
provides a clear foundation, but production use would require real authentication,
stronger deployment security, broader relevance evaluation, accessibility metadata,
and a more scalable frontend/backend architecture.
