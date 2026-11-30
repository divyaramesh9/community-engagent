"""Interpreters that turn one user message into a structured search intent.

GeminiInterpreter is the real interpreter and uses GEMINI_API_KEY with a
bounded generateContent request and a JSON response schema — the same
provider configuration the project already uses for metadata enrichment,
kept completely separate from it. RuleInterpreter is a deterministic
no-key fallback so the Stage 1 demo runs without credentials; it handles
only simple phrasing and is not a substitute for the model.

Both return a raw interpretation dict that agent.validate_interpretation
checks. Neither executes code, SQL, or tool calls.
"""

from datetime import timedelta
import json
import re
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from gemini_client import (DEFAULT_MODEL, MODELS_URL, TEMPORARY_HTTP_ERRORS,
                           extract_response_json)

INTERPRETATION_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "action": {"type": "STRING", "enum": ["search", "clarify", "message", "preferences", "calendar", "feedback", "travel_weather"]},
        "reset": {"type": "BOOLEAN"},
        "query": {"type": "STRING"},
        "filter_updates": {
            "type": "OBJECT",
            "properties": {
                "date_from": {"type": "STRING"},
                "date_to": {"type": "STRING"},
                "weekdays": {"type": "ARRAY", "items": {"type": "INTEGER"}},
                "start_time_from": {"type": "STRING"},
                "start_time_to": {"type": "STRING"},
                "boroughs": {"type": "ARRAY", "items": {"type": "STRING"}},
                "location": {"type": "STRING"},
                "attendance_mode": {"type": "STRING",
                                    "enum": ["online", "in_person", "hybrid"]},
                "setting": {"type": "STRING", "enum": ["indoor", "outdoor"]},
                "include_unknown_setting": {"type": "BOOLEAN"},
                "avoid_calendar_conflicts": {"type": "BOOLEAN"},
                "max_travel_minutes": {"type": "NUMBER"},
                "max_precipitation_probability": {"type": "NUMBER"},
            },
        },
        "remove_filters": {"type": "ARRAY", "items": {"type": "STRING"}},
        "travel": {
            "type": "OBJECT",
            "properties": {
                "origin": {"type": "STRING"},
                "method": {"type": "STRING"},
            },
        },
        "relaxation": {"type": "STRING", "enum": ["accept", "decline"]},
        "clarify": {"type": "STRING"},
        "message": {"type": "STRING"},
        "soft": {"type": "ARRAY", "items": {"type": "STRING"}},
        "preference_updates": {"type": "OBJECT"},
        "preference_clears": {"type": "ARRAY", "items": {"type": "STRING"}},
        "calendar": {"type": "OBJECT"},
        "feedback": {"type": "OBJECT"},
        "travel_weather": {"type": "OBJECT"},
    },
    "required": ["action"],
}

SYSTEM_PROMPT = """You interpret one user message for an NYC civic and community
engagement event search. You never talk to the user directly; you only
return the JSON object described below. All listings cover civic and
community engagement across the five NYC boroughs.

Output fields:
- action: "search" to run the event search, "clarify" to ask a question,
  "message" to reply without searching, "preferences" for an explicit
  remember/update/forget-preference request, "calendar" for a calendar
  add/edit/remove proposal, "feedback" for an explicit like/dismissal, or
  "travel_weather" for a standalone question about travel time or weather
  for an already displayed occurrence.
- reset: true when the message starts a new, unrelated search. false when
  it refines the current search (the session keeps unaffected filters).
- query: the activity or topic to rank on, e.g. "volunteer at a park
  cleanup". Keep it topical, not a restatement of filters. NEVER return
  action=search without a query when session.query is null: if the user's
  message names an activity, topic, or event type (e.g. "park cleanups",
  "community board meetings"), copy that phrase into query. When the user
  broadly asks for "events", "any event", or "opportunities" without
  naming a narrower topic, use query="civic and community events"
  rather than inheriting an unrelated earlier topic. Only omit query when
  the session already has a usable topic and the user is refining that
  search. If there is truly no topic or broad-browse wording anywhere,
  use action=clarify instead of action=search.
- filter_updates: hard requirements only. Supported keys: date_from,
  date_to (YYYY-MM-DD), weekdays (array, Monday=0 to Sunday=6),
  start_time_from, start_time_to (local HH:MM), boroughs (array; Bronx,
  Brooklyn, Manhattan, Queens, Staten Island), location (place text),
  attendance_mode (online|in_person|hybrid), setting (indoor|outdoor),
  include_unknown_setting (true only when the user explicitly accepts
  unknown-setting listings), avoid_calendar_conflicts,
  max_travel_minutes (number), max_precipitation_probability (0-100).
  Unsupported requirements (cost, accessibility, distance radius, ZIP
  code, registration availability) must never appear here — use
  action=message and explain they are not supported instead.
- remove_filters: names of session filters to clear.
- travel: {"origin": ..., "method": car|public transit|walk|bike}. Empty
  string clears a value.
- relaxation: "accept" or "decline" when answering a pending relaxation
  offer shown in the session state.
- clarify: the question to ask when action=clarify.
- message: the reply when action=message.
- soft: flexible preferences the user stated for this search only (e.g.
  "prefer outdoors") that must NOT become hard filters. Do not persist them.
- preference_updates: confirmed persistent preference values, only when the
  user explicitly asks to remember/save/update/log/note a preference, uses
  default or future-search wording such as "as a default", "for future
  searches", "from now on", or "keep in mind", or states a habitual preference
  such as "I usually/generally/typically take transit" or "my usual starting
  point is ...". Supported keys: interests (array of strings), borough
  (one NYC borough), borough_enforcement ("prefer" or "only"), origin,
  transport_mode (car|public transit|walk|bike), max_travel_minutes (number),
  avoid_calendar_conflicts (boolean). "I prefer Brooklyn" means
  borough_enforcement="prefer", never a hard borough-only restriction.
- preference_clears: persistent preference keys to forget, only for an
  explicit forget/clear request. Use the supported key names above.
- travel_weather: one object when action="travel_weather":
  {"travel": boolean, "weather": boolean,
   "target": user words identifying the displayed occurrence, preserving
   names, ordinals, days, and times exactly as references,
   "origin": explicit starting place only if the user supplies one in this
   request, "method": car|public transit|walk|bike,
   "departure_time": the user's departure date/time wording or ISO time,
   "attendance": "in_person"|"remote" only when the user specifies it}.
  Use this for questions such as "how long would it take to get there?",
  "can I bike to the second event?", or "what's the weather for that
  shift?". Do not use it when travel/weather is a hard requirement for a
  new or refined search. Never invent an origin, destination, route,
  schedule, or forecast.
- feedback: one object when action="feedback":
  {"reaction": "like"|"dismiss", "target": user words identifying the shown
   occurrence, preserving event names, ordinals, days, and times exactly as
   references, "event_id": positive integer only when the user explicitly
   gives an opaque event/shift number or ID with '#' or the word
   'number'/'id'}.
  Use this only for explicit feedback such as "like that event" or "dismiss
  the garden workshop". Never infer feedback from silence or from choosing
  another event, and never infer an ID from an ordinal or display position.
- calendar: one calendar proposal object when action="calendar":
  {"operation": "add_event"|"add_busy"|"edit"|"remove",
   "target": user words identifying the event shift or calendar entry,
   preserving event names, ordinals, days, and times exactly as references,
   "event_id": positive integer only when the user explicitly gives an opaque
   event/shift number or ID with '#' or the word 'number'/'id'; never infer one
   from ordinals or positions such as 'first', 'second', or 'event 2',
   "entry_id": positive integer only when the user explicitly gives one,
   "date": YYYY-MM-DD, "start_time": HH:MM, "end_time": HH:MM,
   "title": string, "location": string,
   "changes": {"date": ..., "start_time": ..., "end_time": ...,
               "title": ..., "location": ...}}
  Use add_event for adding a shift from the current search results. Use
  add_busy for manually blocking time. Use edit/remove for existing calendar
  entries. Copy only values the user supplied; never invent times, locations,
  titles, or IDs. Resolve relative dates in America/New_York using the
  supplied context.

Rules:
- Resolve relative dates with the supplied NYC date. "this weekend"
  means the coming Saturday and Sunday; use date_from and date_to.
  "next week" means the next Monday through Sunday after the current
  week. "next month" means the first through last day of the next
  calendar month.
- Direct location wording such as "in the Bronx" or "within Brooklyn" is
  a hard borough requirement and must appear in filter_updates.boroughs.
  Never drop it or replace it with a different borough.
- "Across all five boroughs", "citywide", and similar wording mean no
  borough narrowing: do not set a borough filter and do not carry over or
  invent a soft/preferred borough. This explicit citywide scope overrides
  saved borough preferences for the current search.
- A bare day name in a follow-up ("actually Sunday instead") replaces the
  previous date intent: set weekdays to that day and remove date_from
  and date_to, or set explicit dates — keep other filters.
- Put explicit requirements in filter_updates. "outdoor only" sets
  setting=outdoor; "prefer outdoors" goes in soft instead.
- "include unknown setting"-style acceptance sets
  include_unknown_setting=true while keeping setting.
- When the user asks to relax, drop, remove, or ignore a requirement
  (for example "relax the borough requirement" or "drop the date filter"),
  keep action="search" with reset=false, name the constraint in
  remove_filters, and do NOT re-add it to filter_updates in this turn, even
  when the session state or query text still mentions it — the explicit
  relaxation request wins. Map wording to filter names: borough → boroughs;
  location → location; date/when → date_from, date_to, weekdays; time of
  day → start_time_from, start_time_to; attendance/online/in-person →
  attendance_mode; travel time/commute → max_travel_minutes;
  indoor/outdoor/setting → setting; weather/rain →
  max_precipitation_probability.
- Calendar requests produce action="calendar" and a proposal object. The
  backend—not you—resolves references and creates an approval preview. Never
  claim the calendar changed; a chat message such as "yes" is not approval.
  "Move/reschedule/change <entry> to <time>" is a calendar edit even when the
  word "calendar" is omitted, provided the surrounding context concerns a
  saved calendar entry.
- One-time search constraints are session-only. Do not use
  action="preferences" unless the user explicitly asks for a persistent
  preference or uses habitual-preference wording.
- If the request lacks both a usable topic and broad-browse wording, and
  no prior topic or interests exist, use action=clarify — a filter-only
  request cannot be ranked.
- Ask at most one short clarifying question; only when truly needed.
- Never invent filters, events, links, routes, weather, or capabilities.
- Standalone travel/weather answers must not alter search filters, saved
  preferences, or calendar entries.
- Omit fields that don't apply instead of emitting empty strings, empty
  arrays, or empty objects.

Examples (dates are illustrative — always resolve against the supplied
NYC date in the actual context):

Input context {"today": "2026-11-27", "weekday": "Friday", "session": {"query": null, "filters": {}}, "user": "park cleanups in brooklyn this weekend"}
Correct output {"action": "search", "reset": false, "query": "park cleanups", "filter_updates": {"boroughs": ["Brooklyn"], "date_from": "2026-11-28", "date_to": "2026-11-29"}}

Input context {"today": "2026-11-27", "weekday": "Friday", "session": {"query": null, "filters": {}}, "user": "community board meetings"}
Correct output {"action": "search", "reset": false, "query": "community board meetings"}

Input context {"today": "2026-11-27", "weekday": "Friday", "session": {"query": "park cleanups", "filters": {"boroughs": ["Brooklyn"]}}, "user": "actually Sunday instead"}
Correct output {"action": "search", "reset": false, "filter_updates": {"weekdays": [6]}, "remove_filters": ["date_from", "date_to"]}

Input context {"today": "2026-11-27", "weekday": "Friday", "session": {"query": null, "filters": {}}, "user": "outdoor events on saturday morning"}
Correct output {"action": "search", "reset": false, "query": "civic and community events", "filter_updates": {"setting": "outdoor", "weekdays": [5], "start_time_to": "12:00"}}

Input context {"today": "2026-11-30", "weekday": "Monday", "session": {"query": "soup kitchens", "filters": {}}, "user": "events in the bronx next week"}
Correct output {"action": "search", "reset": true, "query": "civic and community events", "filter_updates": {"boroughs": ["Bronx"], "date_from": "2026-12-07", "date_to": "2026-12-13"}}

Input context {"today": "2026-11-30", "weekday": "Monday", "session": {"query": null, "filters": {}}, "preferences": {"borough": "Manhattan", "borough_enforcement": "prefer"}, "user": "voter registration or campaigning events across all five boroughs next month"}
Correct output {"action": "search", "reset": false, "query": "voter registration or campaigning events", "filter_updates": {"date_from": "2026-12-01", "date_to": "2026-12-31"}}

Input context {"today": "2026-11-30", "weekday": "Monday", "session": {"query": "town halls in Manhattan", "filters": {"boroughs": ["Manhattan"], "date_from": "2026-11-30", "date_to": "2026-12-06"}}, "user": "relax the borough requirement"}
Correct output {"action": "search", "reset": false, "remove_filters": ["boroughs"]}

Input context {"today": "2026-11-30", "weekday": "Monday", "session": {"query": "park cleanups", "filters": {"setting": "outdoor", "date_from": "2026-11-30", "date_to": "2026-12-06"}}, "user": "actually, drop the date restriction"}
Correct output {"action": "search", "reset": false, "remove_filters": ["date_from", "date_to", "weekdays"]}"""


class GeminiInterpreter:
    """One bounded generateContent call returning the interpretation."""

    def __init__(self, key=None, model=None, *, timeout=30):
        import os
        self.key = (key if key is not None
                    else os.environ.get("GEMINI_API_KEY", "")).strip()
        if not self.key:
            raise ValueError("GEMINI_API_KEY is not configured")
        self.model = (model
                      or os.environ.get("GEMINI_INTERPRETER_MODEL", "").strip()
                      or DEFAULT_MODEL)
        self.timeout = timeout

    def __call__(self, context):
        # NOTE: no responseSchema. Constrained decoding on current Gemini
        # models degenerates with mostly-optional object schemas — the
        # sampler takes the schema-valid shortcut of emitting only trivial
        # fields and closing the object, dropping query/filter_updates even
        # for strong models (verified with debug_interpreter.py --matrix).
        # responseMimeType keeps the output JSON; validate_interpretation
        # and the corrective retry enforce the contract instead.
        payload = {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"parts": [{"text": json.dumps(
                context, ensure_ascii=False, default=str)}]}],
            "generationConfig": {
                "temperature": 0,
                "responseMimeType": "application/json",
                "maxOutputTokens": 8192,
            },
        }
        result = None
        for delay in (1, 2, None):
            request = Request(
                f"{MODELS_URL}/{self.model}:generateContent",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json",
                         "x-goog-api-key": self.key},
            )
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    result = json.load(response)
                break
            except HTTPError as error:
                if error.code not in TEMPORARY_HTTP_ERRORS or delay is None:
                    raise
                time.sleep(delay)
        return extract_response_json(result)


WEEKDAYS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
            "friday": 4, "saturday": 5, "sunday": 6}
BOROUGH_WORDS = {"bronx": "Bronx", "brooklyn": "Brooklyn",
                 "manhattan": "Manhattan", "queens": "Queens",
                 "staten island": "Staten Island"}
UNSUPPORTED = [
    (re.compile(r"\bfree\b|\bcost\b|\bprice\b|\bcheap\b", re.I),
     "I can't filter by cost — the catalog doesn't track prices."),
    (re.compile(r"\baccessib|wheelchair|ada\b", re.I),
     "I can't filter by accessibility — check the publisher link for details."),
    (re.compile(r"\bzip ?code|\b\d{5}\b|within \d+\s*(?:mi|miles?)\b|miles? of|near me\b", re.I),
     "I can't filter by ZIP code or distance radius, but I can filter by "
     "borough, neighborhood text, or a maximum travel time from an address."),
    (re.compile(r"\bspots? left|\bavailab|sign ?up|register|capacity\b", re.I),
     "I can't check registration availability — the publisher link has "
     "current signup details."),
]


def _explicit_reference_number(lower, nouns):
    match = (re.search(rf"\b{nouns}\s*#\s*(\d+)\b", lower)
             or re.search(rf"\b{nouns}\s+(?:number|id)\s*#?\s*(\d+)\b", lower))
    return int(match.group(1)) if match else None


class RuleInterpreter:
    """Deterministic no-key interpreter for offline demos and tests.

    Handles topical requests, borough/date/time/attendance/setting phrases,
    corrections, relaxation answers, explicit preference writes, feedback,
    simple calendar requests, and the unsupported-requirement messages above.
    """

    def __init__(self, now):
        from event_retrieval import NY
        from datetime import datetime
        self.now = now or (lambda: datetime.now(NY))

    def __call__(self, context):
        text = context["user"].strip()
        lower = " ".join(text.lower().split())
        session = context.get("session") or {}

        if session.get("pending_relaxation"):
            if re.fullmatch(r"(yes|yeah|yep|sure|ok(?:ay)?|please|go ahead|include them|sounds good)[.!]?", lower):
                return {"action": "search", "relaxation": "accept"}
            if re.fullmatch(r"(no|nope|nah|not now|skip|no thanks)[.!]?", lower):
                return {"action": "message", "relaxation": "decline",
                        "message": "Okay, keeping your original requirements."}

        feedback = self._feedback_intent(text, lower)
        if feedback:
            return feedback
        calendar_intent = self._calendar_intent(text, lower)
        if calendar_intent:
            return calendar_intent
        relaxation = self._relaxation_intent(lower)
        if relaxation:
            return relaxation
        preference_intent = self._preference_intent(text, lower)
        if preference_intent:
            return preference_intent
        travel_weather = self._travel_weather_intent(text, lower, session)
        if travel_weather:
            return travel_weather
        for pattern, explanation in UNSUPPORTED:
            if pattern.search(text):
                return {"action": "message", "message": explanation}

        update, remove, travel = {}, set(), {}
        soft_borough = None
        for word, borough in BOROUGH_WORDS.items():
            if re.search(rf"\b{word}\b", lower):
                if re.search(rf"\b(?:prefer|ideally|if possible)\b[^.!?]*\b{word}\b", lower):
                    soft_borough = borough
                else:
                    update["boroughs"] = [borough]
        day_hits = [WEEKDAYS[m.group(0)] for m in re.finditer(
            r"\b(?:" + "|".join(WEEKDAYS) + r")\b", lower)]
        weekend_weeks = None
        if re.search(r"\bthis weekend\b", lower):
            weekend_weeks = 0
        elif re.search(r"\bnext weekend\b", lower):
            weekend_weeks = 1
        if weekend_weeks is not None:
            saturday = self._next_weekday(5) + timedelta(weeks=weekend_weeks)
            update["date_from"], update["date_to"] = (
                saturday.isoformat(), (saturday + timedelta(days=1)).isoformat())
            remove.add("weekdays")
        elif re.search(r"\bnext week\b", lower):
            today = self.now().date()
            start = today + timedelta(days=(7 - today.weekday()) or 7)
            update["date_from"], update["date_to"] = (
                start.isoformat(), (start + timedelta(days=6)).isoformat())
            remove.add("weekdays")
        elif re.search(r"\bnext month\b", lower):
            today = self.now().date()
            start = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
            following = (start + timedelta(days=32)).replace(day=1)
            update["date_from"], update["date_to"] = (
                start.isoformat(), (following - timedelta(days=1)).isoformat())
            remove.add("weekdays")
        elif re.search(r"\btoday\b|\btomorrow\b", lower):
            day = self.now().date() + timedelta(
                days=1 if re.search(r"\btomorrow\b", lower) else 0)
            update["date_from"], update["date_to"] = (
                day.isoformat(), day.isoformat())
            remove.add("weekdays")
        elif day_hits:
            update["weekdays"] = sorted(set(day_hits))
            if re.search(r"\binstead\b|\bactually\b", lower):
                remove.update(("date_from", "date_to"))
        if re.search(r"\bmorning\b", lower):
            update["start_time_to"] = "12:00"
        if re.search(r"\bafternoon\b", lower):
            update["start_time_from"], update["start_time_to"] = "12:00", "17:00"
        if re.search(r"\bevening\b|\btonight\b", lower):
            update["start_time_from"] = "17:00"

        strict = re.search(r"\bonly\b|\bstrictly\b|\bmust be\b", lower)
        soft = []
        if re.search(r"indoor/outdoor|setting is unknown|unknown setting|"
                     r"unknown (?:ones|settings?)\b", lower):
            update["include_unknown_setting"] = True
        elif re.search(r"\bindoors?\b", lower):
            if strict or not re.search(r"prefer|if possible|ideally", lower):
                update["setting"] = "indoor"
            else:
                soft.append("prefers indoor events")
        elif re.search(r"\boutdoors?\b|\boutside\b", lower):
            if strict or not re.search(r"prefer|if possible|ideally|would like", lower):
                update["setting"] = "outdoor"
            else:
                soft.append("prefers outdoor events")
        if re.search(r"\bonline\b|\bvirtual\b|\bremote\b", lower):
            update["attendance_mode"] = "online"
        elif re.search(r"\bin person\b", lower):
            update["attendance_mode"] = "in_person"
        minutes = re.search(r"(?:under|within|less than|max(?:imum)?)\s*(\d+)\s*(?:minutes|min)\b", lower)
        if minutes:
            update["max_travel_minutes"] = int(minutes.group(1))
            if re.search(r"\bwalk", lower):
                travel["method"] = "walk"
            elif re.search(r"\bbike|cycl", lower):
                travel["method"] = "bike"
            elif re.search(r"\bdriv|car\b", lower):
                travel["method"] = "car"
            else:
                travel["method"] = "public transit"
            origin = re.search(r"\bfrom\s+([a-z0-9 ,.'-]+?)(?:\s*(?:,|\.|!|by|on|in)\b|$)", text, re.I)
            if origin:
                travel["origin"] = origin.group(1).strip(" ,.")
        precipitation = re.search(
            r"(?:under|within|less than|at most|max(?:imum)?)\s*(\d{1,3})\s*%\s*"
            r"(?:chance of\s*)?(?:rain|precipitation)\b", lower)
        if precipitation:
            update["max_precipitation_probability"] = int(precipitation.group(1))
        if re.search(r"\bavoid (?:my )?(?:calendar|conflicts?)|free (?:on|in) my calendar\b", lower):
            update["avoid_calendar_conflicts"] = True

        is_filter_only = update and not re.search(
            r"\b(?:clean|volunteer|park|meetings?|board|hearing|town halls?|"
            r"workshop|tutor|pantry|food|garden|plant|protest|rally|civic|"
            r"orient|train|help|serve|senior|mutual aid|library|river|"
            r"trail|beach|steward|voter|registration|campaign(?:ing)?)\b", lower)

        if re.search(r"\binstead\b|\bactually\b|\bjust\b|\bonly\b", lower) or is_filter_only:
            reset = False
        else:
            reset = bool((session.get("query") or session.get("filters"))
                     and not session.get("pending_clarification"))
        out = {"action": "search", "reset": reset,
               "filter_updates": update,
               "remove_filters": sorted(remove)}
        if travel:
            out["travel"] = travel
        if soft_borough:
            soft.append(f"prefers {soft_borough} events")
        if soft:
            out["soft"] = soft
        if not is_filter_only or not update:
            out["query"] = text
        if is_filter_only and not (session.get("query")
                                   or (context.get("preferences") or {}).get("interests")):
            out["action"] = "clarify"
            out["clarify"] = ("What kind of activity should I look for "
                              "with those requirements?")
        return out

    def _relaxation_intent(self, lower):
        """Recognize explicit requests to relax, drop, or remove a requirement.

        These are search refinements, never new topics: the named constraint
        goes in remove_filters while the rest of the session is preserved.
        """
        session_verb = re.search(r"\b(?:relax|drop|ignore|lift|loosen|broaden)\b", lower)
        requirement_noun = re.search(r"\b(?:requirement|filter|restriction|constraint)s?\b", lower)
        if not (session_verb or (requirement_noun and re.search(r"\b(?:forget|remove|clear)\b", lower))):
            return None
        remove = set()
        if re.search(r"\bboroughs?\b", lower):
            remove.add("boroughs")
        if re.search(r"\blocation\b", lower):
            remove.add("location")
        if re.search(r"\b(?:date|day|when|weekday)s?\b", lower):
            remove.update(("date_from", "date_to", "weekdays"))
        if re.search(r"\btravel\b|\bcommute\b", lower):
            remove.add("max_travel_minutes")
        elif re.search(r"\btime\b", lower):
            remove.update(("start_time_from", "start_time_to"))
        if re.search(r"\battendance\b|\bonline\b|\bin person\b|\bremote\b|\bvirtual\b", lower):
            remove.add("attendance_mode")
        if re.search(r"\bsetting\b|\bindoors?\b|\boutdoors?\b", lower):
            remove.update(("setting", "include_unknown_setting"))
        if re.search(r"\bweather\b|\brain\b|\bprecipitation\b", lower):
            remove.add("max_precipitation_probability")
        if re.search(r"\bcalendar conflicts?\b", lower):
            remove.add("avoid_calendar_conflicts")
        if not remove:
            return {"action": "message",
                    "message": "Which requirement should I relax — date, time, "
                               "borough, attendance, travel, or setting?"}
        return {"action": "search", "reset": False, "filter_updates": {},
                "remove_filters": sorted(remove)}

    def _travel_weather_intent(self, text, lower, session):
        """Recognize standalone travel/weather follow-ups offline.

        Search constraints such as "within 30 minutes" remain search filters;
        this intent is only for questions about an existing displayed result.
        """
        weather = bool(re.search(r"\bweather\b|\bforecast\b|\brain(?:ing)?\b|\bprecipitation\b", lower))
        travel = bool(re.search(
            r"\bhow long\b|\btravel time\b|\bget there\b|\bgetting there\b|"
            r"\bget to\b|\bgetting to\b|"
            r"\bcommute\b|\bbike(?:able)?\b|\bwalk(?:able)?\b|\bdrive\b|"
            r"\btransit\b|\bsubway\b|\bbus\b|\broute\b|\bdirections\b", lower))
        if not (weather or travel):
            return None
        refers = bool(re.search(
            r"\b(?:there|that|this|it|event|shift|meeting|first|second|third|"
            r"fourth|fifth|sixth|seventh|eighth|option|result|row|occurrence)\b|\b\d+(?:st|nd|rd|th)\b", lower))
        questionish = bool(re.match(
            r"^(?:how|what|what's|whats|when|can|could|would|is|will|do|does)\b", lower)
            or text.rstrip().endswith("?"))
        search_requirement = bool(
            re.search(r"\b(?:find|show|search|look for|filter|narrow|refine)\b", lower)
            or (re.search(r"\b(?:only|require|must|at most|less than|within|under)\b", lower)
                and re.search(r"\b(?:events?|opportunities?|shifts?|listings?|results?)\b", lower)))
        if search_requirement and not re.search(r"\b(?:there|that|this)\b", lower):
            return None
        if not refers and (not session.get("last_event_count") or not questionish):
            return None

        ordinal = re.search(
            r"\b((?:the\s+)?(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|\d+(?:st|nd|rd|th))\s+(?:event|shift|meeting|option|result|one|row|occurrence))\b",
            lower)
        timed = re.search(
            r"\b((?:that|this|the)\s+(?:today|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday|\d{1,2}(?::\d{2})?\s*(?:am|pm))\s+(?:event|shift|meeting))\b",
            lower)
        cardinal = re.search(
            r"\b((?:event|shift|meeting|option|result|row|occurrence)\s+\d{1,2})\b",
            lower)
        target = (ordinal or timed or cardinal)
        request = {"travel": travel, "weather": weather,
                   "target": target.group(1) if target else "that"}
        method = None
        if re.search(r"\bbike\b|\bbiking\b|\bcycl(?:e|ing)\b", lower):
            method = "bike"
        elif re.search(r"\bwalk\b|\bwalking\b", lower):
            method = "walk"
        elif re.search(r"\bdrive\b|\bdriving\b|\bcar\b", lower):
            method = "car"
        elif re.search(r"\btransit\b|\bsubway\b|\bbus\b|\btrain\b", lower):
            method = "public transit"
        if method:
            request["method"] = method
        origin = re.search(r"\bfrom\s+(.+?)\s+to\s+(?:this|that|the|there|my\b)", text, re.I)
        if not origin:
            origin = re.search(r"\b(?:leaving|starting)\s+from\s+(.+?)(?:\s*(?:,|\.)|$)", text, re.I)
        if origin:
            request["origin"] = origin.group(1).strip(" ,.;?")
        if re.search(r"\bin person\b|\bon[- ]site\b|\bphysical(?:ly)?\b", lower):
            request["attendance"] = "in_person"
        elif re.search(r"\bremote(?:ly)?\b|\bonline\b|\bvirtual(?:ly)?\b", lower):
            request["attendance"] = "remote"
        departure = re.search(
            r"\b(?:leav(?:e|ing)|depart(?:ing)?)\s+(?:at\s+)?((?:today|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday)?\s*"
            r"(?:at\s+)?\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?|am|pm)?|now)\b",
            lower)
        iso_departure = re.search(
            r"\b(?:leav(?:e|ing)|depart(?:ing)?)\s+(?:at\s+)?"
            r"(\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}(?::\d{2})?(?:z|[+-]\d{2}:?\d{2})?)",
            lower)
        if iso_departure:
            iso_value = iso_departure.group(1).replace(" ", "T").replace("t", "T", 1)
            if iso_value.endswith("z"):
                iso_value = iso_value[:-1] + "Z"
            request["departure_time"] = iso_value
        elif departure and departure.group(1).strip() != "now":
            request["departure_time"] = departure.group(1).strip()
        return {"action": "travel_weather", "travel_weather": request}

    def _feedback_intent(self, text, lower):
        """Extract explicit like/dismiss feedback; never infer it."""
        negative = re.search(
            r"\b(?:dismiss|dislike|don't like|do not like|didn't like|did not like|"
            r"don't show|do not show|not interested|hide)\b", lower)
        positive = (re.search(r"\b(?:like|liked|love|loved)\b", lower)
                    and not negative
                    and not re.search(r"\b(?:would|could|should|'d)\s+(?:like|love)\b", lower)
                    and not re.search(r"\b(?:be|is|was|were|are)\s+like\b", lower))
        reaction = "dismiss" if negative else ("like" if positive else None)
        if reaction is None:
            return None
        explicit_reference = re.search(r"\b(?:event|shift|that|this|it|#\d+)\b", lower)
        named_reference = re.search(
            r"\b(?:dismiss|dislike|hide|like|liked|love|loved)\s+the\s+[^.!?]+", lower)
        if not (explicit_reference or named_reference):
            return None
        explicit = _explicit_reference_number(lower, r"(?:event|shift)")
        target = "that"
        match = re.search(r"(?:like|liked|love|loved|dismiss|dislike|hide)\s+(?:the\s+|that\s+|this\s+)?(.+?)[.!?]*$", text, re.I)
        if match:
            target = match.group(1).strip(" ,")
        out = {"reaction": reaction, "target": target}
        if explicit is not None:
            out["event_id"] = explicit
        return {"action": "feedback", "feedback": out}

    def _preference_intent(self, text, lower):
        """Recognize only explicit persistent-preference wording."""
        explicit = re.search(
            r"\b(?:remember|forget|clear|update|save|change|note|log|store|remove)\b|"
            r"\bkeep in mind\b|\bfor future searches\b|\bfrom now on\b|"
            r"\bas a default\b|\bby default\b|\bmy usual\b|"
            r"\bi(?:\s+would)?\s+(?:usually|normally|generally|typically)\b|"
            r"\bi tend to\b", lower)
        if not explicit:
            return None

        def done(updates=None, clears=None):
            out = {"action": "preferences"}
            if updates:
                out["preference_updates"] = updates
            if clears:
                out["preference_clears"] = clears
            return out

        if re.search(r"\b(?:forget|clear|remove)\b", lower):
            if re.search(r"travel (?:time )?limit|travel maximum|maximum travel", lower):
                return done(clears=["max_travel_minutes"])
            if re.search(r"starting point|origin|usual start", lower):
                return done(clears=["origin"])
            if re.search(r"transport|transit|travel mode|way i travel", lower):
                return done(clears=["transport_mode"])
            if re.search(r"borough", lower) or any(re.search(rf"\b{word}\b", lower) for word in BOROUGH_WORDS):
                return done(clears=["borough", "borough_enforcement"])
            if re.search(r"interests?", lower):
                return done(clears=["interests"])
            if re.search(r"calendar conflicts?|avoid conflicts?", lower):
                return done(clears=["avoid_calendar_conflicts"])
            return {"action": "message", "message":
                    "I can forget a saved borough, interests, starting point, "
                    "transport mode, travel limit, or calendar-conflict preference."}

        updates = {}
        borough_hit = next((borough for word, borough in BOROUGH_WORDS.items()
                            if re.search(rf"\b{word}\b", lower)), None)
        if borough_hit:
            enforcement = "only" if re.search(r"\bonly\b|\bmust be\b|\bstrictly\b", lower) else "prefer"
            updates["borough"] = borough_hit
            updates["borough_enforcement"] = enforcement

        origin = re.search(r"(?:usual\s+)?starting point(?:\s+is|\s+as)?\s+(.+?)[.!?]*$", text, re.I)
        if not origin:
            origin = re.search(
                r"\bi\s+(?:usually|normally|generally|typically)?\s*start(?:ing)?\s+from\s+(.+?)[.!?]*$",
                text, re.I)
        if origin:
            updates["origin"] = origin.group(1).strip(" ,.;")

        transport = re.search(
            r"(?:usually|normally|generally|typically|tend to)\s+(?:take|use|travel by)\s+([a-z ]+?)[.!?]*$",
            lower)
        if transport:
            phrase = transport.group(1).strip()
            phrase = re.sub(r"^(the)\s+", "", phrase)
            normalized = {"subway": "public transit", "bus": "public transit",
                          "transit": "public transit", "public transit": "public transit",
                          "train": "public transit", "walking": "walk", "walk": "walk",
                          "bike": "bike", "bicycle": "bike", "cycling": "bike",
                          "car": "car", "driving": "car"}.get(phrase)
            if normalized:
                updates["transport_mode"] = normalized

        minutes = re.search(r"travel(?:ing)?(?: for)?(?: at most| up to| no more than)?\s*(\d+)\s*(?:minutes|min)\b", lower)
        if minutes and re.search(r"travel limit|at most|up to|no more than|remember", lower):
            updates["max_travel_minutes"] = int(minutes.group(1))

        if re.search(r"avoid (?:my )?(?:calendar )?conflicts?|conflict-free", lower):
            updates["avoid_calendar_conflicts"] = True

        interests = re.search(r"(?:interested in|interest is|interests are)\s+(.+?)[.!?]*$", text, re.I)
        if interests:
            values = [part.strip(" ,.;") for part in re.split(r"\s*(?:,|;|\band\b)\s*", interests.group(1))]
            values = [value for value in values if value]
            if values:
                updates["interests"] = values

        if updates:
            return done(updates=updates)
        return {"action": "message", "message":
                "I can remember interests, a borough preference or requirement, "
                "your usual starting point, transport mode, a travel-time limit, "
                "or whether to avoid calendar conflicts."}

    def _clock(self, fragment, default_meridiem=None):
        text = fragment.strip().lower().replace(".", "")
        if re.search(r"\bnoon\b", text):
            return "12:00"
        if re.search(r"\bmidnight\b", text):
            return "00:00"
        match = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", text)
        if not match:
            return None
        hour = int(match.group(1))
        minute = int(match.group(2) or 0)
        meridiem = match.group(3) or default_meridiem
        if minute > 59 or hour > 24 or (meridiem and not 1 <= hour <= 12):
            return None
        if meridiem == "pm" and hour != 12:
            hour += 12
        elif meridiem == "am" and hour == 12:
            hour = 0
        elif not meridiem and hour == 24 and minute:
            return None
        return f"{hour:02d}:{minute:02d}"

    def _date_text(self, lower):
        relative = re.search(r"\b(today|tomorrow)\b", lower)
        if relative:
            return (self.now().date() + timedelta(
                days=1 if relative.group(1) == "tomorrow" else 0)).isoformat()
        explicit = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", lower)
        if explicit:
            return explicit.group(1)
        for name, weekday in WEEKDAYS.items():
            if re.search(rf"\b{name}\b", lower):
                return self._next_weekday(weekday).isoformat()
        return None

    def _time_range(self, lower):
        match = re.search(r"\b(?:from|between)\s+(.+?)\s+(?:to|until|through|-)\s+(.+?)(?:\s+(?:in|on|to)\s+(?:my\s+)?calendar|\s+as busy|[.!?]*$)", lower)
        if not match:
            return None, None
        end_fragment = match.group(2)
        end_meridiem = re.search(r"\b(am|pm)\b", end_fragment.replace(".", ""))
        start = self._clock(match.group(1), end_meridiem.group(1) if end_meridiem else None)
        end = self._clock(end_fragment)
        return start, end

    def _calendar_intent(self, text, lower):
        """Parse the small calendar command surface offline.

        The backend performs all reference resolution and validation. This parser
        only extracts the operation and user-supplied values.
        """
        busy = re.search(r"\bblock\b|\bmark\s+(?:me\s+)?busy\b", lower)
        add_words = re.search(r"\b(?:add|save|put|schedule)\b", lower)
        remove_words = re.search(r"\b(?:remove|delete)\b", lower)
        edit_words = re.search(r"\b(?:move|edit|change|reschedule)\b", lower)
        time_edit = edit_words and re.search(
            r"\b(?:to|at)\s+(?:\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?|am|pm)|noon|midnight)\b", lower)
        if not (busy or ((add_words or remove_words or edit_words) and re.search(r"\bcalendar\b|\bentry\b", lower))
                or time_edit):
            return None

        explicit_event = _explicit_reference_number(lower, r"(?:event|shift)")
        explicit_entry = _explicit_reference_number(lower, r"(?:entry|calendar entry)")

        if busy and not remove_words:
            start, end = self._time_range(lower)
            cal = {"operation": "add_busy", "title": "Busy"}
            date_value = self._date_text(lower)
            if date_value:
                cal["date"] = date_value
            if start:
                cal["start_time"] = start
            if end:
                cal["end_time"] = end
            location = re.search(r"\bat\s+([^,.;]+)", text, re.I)
            if location and not re.search(r"\b\d", location.group(1)):
                cal["location"] = location.group(1).strip()
            return {"action": "calendar", "calendar": cal}

        if remove_words:
            target = text
            match = re.search(r"\b(?:remove|delete)\s+(?:the\s+|my\s+)?(.+?)\s+from\s+(?:my\s+)?calendar", text, re.I)
            if match:
                target = match.group(1)
            cal = {"operation": "remove", "target": target.strip(" .,")}
            if explicit_entry is not None:
                cal["entry_id"] = explicit_entry
            return {"action": "calendar", "calendar": cal}

        if edit_words:
            changes = {}
            date_value = self._date_text(lower)
            if date_value:
                changes["date"] = date_value
            times = list(re.finditer(r"\b(?:to|at)\s+(\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?|am|pm)?|noon|midnight)\b", lower))
            if times:
                start = self._clock(times[-1].group(1))
                if start:
                    changes["start_time"] = start
            target = text
            match = re.search(r"\b(?:move|edit|change|reschedule)\s+(?:the\s+|my\s+|that\s+)?(.+?)(?:\s+(?:to|at)\s+\d|\s+to\s+noon|\s+to\s+midnight|[.!?]*$)", text, re.I)
            if match:
                target = match.group(1)
            cal = {"operation": "edit", "target": target.strip(" .,"), "changes": changes}
            if explicit_entry is not None:
                cal["entry_id"] = explicit_entry
            return {"action": "calendar", "calendar": cal}

        target = "that"
        match = re.search(r"\b(?:add|save|put|schedule)\s+(?:the\s+|this\s+|that\s+)?(.+?)\s+(?:to|in|on)\s+(?:my\s+)?calendar", text, re.I)
        if match:
            target = match.group(1).strip(" .,")
        elif re.search(r"\b(?:that|this|it)\b", lower):
            target = "that"
        cal = {"operation": "add_event", "target": target}
        if explicit_event is not None:
            cal["event_id"] = explicit_event
        return {"action": "calendar", "calendar": cal}

    def _next_weekday(self, weekday):
        today = self.now().date()
        return today + timedelta(days=(weekday - today.weekday()) % 7)


def default_interpreter(now=None):
    """Gemini when a key is configured, else the offline rule interpreter."""
    import os
    if os.environ.get("GEMINI_API_KEY", "").strip():
        return GeminiInterpreter()
    return RuleInterpreter(now)
