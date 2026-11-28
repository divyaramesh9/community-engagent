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
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from gemini_client import DEFAULT_MODEL, MODELS_URL

INTERPRETATION_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "action": {"type": "STRING", "enum": ["search", "clarify", "message"]},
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
    },
    "required": ["action"],
}

SYSTEM_PROMPT = """You interpret one user message for an NYC civic and community
engagement event search. You never talk to the user directly; you only
return the JSON object described below. All listings cover civic and
community engagement across the five NYC boroughs.

Output fields:
- action: "search" to run the event search, "clarify" to ask a question,
  or "message" to reply without searching.
- reset: true when the message starts a new, unrelated search. false when
  it refines the current search (the session keeps unaffected filters).
- query: the activity or topic to rank on, e.g. "volunteer at a park
  cleanup". Keep it topical, not a restatement of filters. NEVER return
  action=search without a query when session.query is null: if the user's
  message names an activity, topic, or event type (e.g. "park cleanups",
  "community board meetings"), copy that phrase into query. Only omit
  query when the session already has a usable topic. If there is truly no
  topic anywhere, use action=clarify instead of action=search.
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
- soft: flexible preferences the user stated (e.g. "prefer outdoors")
  that must NOT become hard filters.

Rules:
- Resolve relative dates with the supplied NYC date. "this weekend"
  means the coming Saturday and Sunday; use date_from and date_to.
- A bare day name in a follow-up ("actually Sunday instead") replaces the
  previous date intent: set weekdays to that day and remove date_from
  and date_to, or set explicit dates — keep other filters.
- Put explicit requirements in filter_updates. "outdoor only" sets
  setting=outdoor; "prefer outdoors" goes in soft instead.
- "include unknown setting"-style acceptance sets
  include_unknown_setting=true while keeping setting.
- Calendar requests: if the user asks to save, add, edit, or remove a
  calendar item, respond with action=message explaining that calendar
  actions are not enabled yet in this stage.
- If the request lacks a usable topic and no prior topic or interests
  exist, use action=clarify — a filter-only request cannot be ranked.
- Ask at most one short clarifying question; only when truly needed.
- Never invent filters, events, links, or capabilities.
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
Correct output {"action": "clarify", "clarify": "What kind of outdoor activity should I look for — for example park cleanups, gardening, or trail stewardship?"}"""


def _extract_json(payload):
    parts = payload["candidates"][0]["content"]["parts"]
    text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
    return json.loads(text)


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
        for attempt, delay in enumerate((1, 2, None), start=1):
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
                if error.code not in {408, 500, 502, 503, 504} or delay is None:
                    raise
                time.sleep(delay)
        return _extract_json(result)


WEEKDAYS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
            "friday": 4, "saturday": 5, "sunday": 6}
BOROUGH_WORDS = {"bronx": "Bronx", "brooklyn": "Brooklyn",
                 "manhattan": "Manhattan", "queens": "Queens",
                 "staten island": "Staten Island"}
CALENDAR_WORDS = re.compile(
    r"\b(?:add|save|put|schedule|remove|delete|edit)\b.*\bcalendar\b|"
    r"\bcalendar\b.*\b(?:add|save|put|remove|delete|edit)\b", re.I)
UNSUPPORTED = [
    (re.compile(r"\bfree\b|\bcost\b|\bprice\b|\bcheap\b", re.I),
     "I can't filter by cost — the catalog doesn't track prices."),
    (re.compile(r"\baccessib|wheelchair|ada\b", re.I),
     "I can't filter by accessibility — check the publisher link for details."),
    (re.compile(r"\bzip ?code|\b\d{5}\b|within \d+ ?mi|miles? of|near me\b", re.I),
     "I can't filter by ZIP code or distance radius, but I can filter by "
     "borough, neighborhood text, or a maximum travel time from an address."),
    (re.compile(r"\bspots? left|\bavailab|sign ?up|register|capacity\b", re.I),
     "I can't check registration availability — the publisher link has "
     "current signup details."),
]


class RuleInterpreter:
    """Deterministic no-key interpreter for demoing Stage 1 offline.

    Handles topical requests, borough/date/time/attendance/setting
    phrases, corrections ("actually Sunday instead"), relaxation answers,
    calendar requests, and the unsupported-requirement messages above.
    """

    def __init__(self, now):
        from event_retrieval import NY
        from datetime import datetime
        self.now = now or (lambda: datetime.now(NY))

    def __call__(self, context):
        text = context["user"].strip()
        lower = " ".join(text.lower().split())
        session = context.get("session") or {}
        filters = session.get("filters") or {}

        if session.get("pending_relaxation"):
            if re.fullmatch(r"(yes|yeah|yep|sure|ok(?:ay)?|please|go ahead|include them|sounds good)[.!]?", lower):
                return {"action": "search", "relaxation": "accept"}
            if re.fullmatch(r"(no|nope|nah|not now|skip|no thanks)[.!]?", lower):
                return {"action": "message", "relaxation": "decline",
                        "message": "Okay, keeping your original requirements."}

        if CALENDAR_WORDS.search(text):
            return {"action": "message",
                    "message": "Calendar actions aren't enabled yet in this "
                               "stage. For now, use the verified publisher "
                               "link on each result to save or register."}
        for pattern, explanation in UNSUPPORTED:
            if pattern.search(text):
                return {"action": "message", "message": explanation}

        update, remove, travel = {}, set(), {}
        for word, borough in BOROUGH_WORDS.items():
            if re.search(rf"\b{word}\b", lower):
                update["boroughs"] = [borough]
        day_hits = [WEEKDAYS[m.group(0)] for m in re.finditer(
            r"\b(?:" + "|".join(WEEKDAYS) + r")\b", lower)]
        if re.search(r"\bthis weekend\b", lower):
            saturday = self._next_weekday(5)
            update["date_from"], update["date_to"] = (
                saturday.isoformat(), (saturday + timedelta(days=1)).isoformat())
            remove.update(("weekdays",))
        elif re.search(r"\bnext weekend\b", lower):
            saturday = self._next_weekday(5) + timedelta(days=7)
            update["date_from"], update["date_to"] = (
                saturday.isoformat(), (saturday + timedelta(days=1)).isoformat())
            remove.update(("weekdays",))
        elif re.search(r"\btoday\b", lower):
            today = self.now().date()
            update["date_from"], update["date_to"] = (
                today.isoformat(), today.isoformat())
            remove.update(("weekdays",))
        elif re.search(r"\btomorrow\b", lower):
            day = self.now().date() + timedelta(days=1)
            update["date_from"], update["date_to"] = (
                day.isoformat(), day.isoformat())
            remove.update(("weekdays",))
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
        if re.search(r"\bavoid (?:my )?(?:calendar|conflicts?)|free (?:on|in) my calendar\b", lower):
            update["avoid_calendar_conflicts"] = True

        is_filter_only = update and not re.search(
            r"\b(?:clean|volunteer|park|meeting|board|hearing|town hall|"
            r"workshop|tutor|pantry|food|garden|plant|protest|rally|"
            r"orient|train|help|serve|senior|mutual aid|library|river|"
            r"trail|beach|steward)\b", lower)

        if re.search(r"\binstead\b|\bactually\b|\bjust\b|\bonly\b", lower) or is_filter_only:
            reset = False
        else:
            reset = bool(session.get("query") or session.get("filters"))
        out = {"action": "search", "reset": reset,
               "filter_updates": update,
               "remove_filters": sorted(remove)}
        if travel:
            out["travel"] = travel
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

    def _next_weekday(self, weekday):
        today = self.now().date()
        return today + timedelta(days=(weekday - today.weekday()) % 7)


def default_interpreter(now=None):
    """Gemini when a key is configured, else the offline rule interpreter."""
    import os
    if os.environ.get("GEMINI_API_KEY", "").strip():
        return GeminiInterpreter()
    return RuleInterpreter(now)
