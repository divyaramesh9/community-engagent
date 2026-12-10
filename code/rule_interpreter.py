"""Deterministic no-key interpreter for offline demos and tests.

The rule fallback intentionally handles only unambiguous phrasing. It produces
raw interpretation objects for the same validation contract as the model and
never executes search, SQL, provider calls, or writes itself.
"""

from datetime import date, timedelta
import re

from conversation_terms import (BOROUGHS, DAY_NAMES,
                                is_clear_memory_request, is_explicit_preference_request,
                                normalize_transport)

from interpretation_contract import FILTER_KEYS

WEEKDAYS = DAY_NAMES
MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
          "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
MONTH_DAY = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b"
    r"(?:,?\s*(20\d{2})\b)?", re.I)
SLASH_DATE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(20\d{2}))?\b")

_RELAX_COMMAND = re.compile(
    r"(?:(?:please|(?:can|could|would) you|let['’]s)\s+)*"
    r"(?P<verb>relax|drop|ignore|lift|loosen|broaden|remove|clear|turn off|forget)\s+(?P<target>.+?)"
    r"(?:\s+please)?[.!?]*$",
)
_RELAX_ALL = re.compile(
    r"(?:all|every)(?: of)?(?: the| my| current| active| search| saved)*"
    r" (?:filters?|requirements?|restrictions?|constraints?|hard limits?)"
    r"(?:\s+(?:except(?: for)?|but)\s+(.+))?"
)
_DATE_FILTERS = {"date_from", "date_to", "weekdays"}
_TIME_FILTERS = {"start_time_from", "start_time_to"}
_RELAX_FILTER_GROUPS = (
    (r"boroughs?", {"boroughs"}),
    (r"(?:location|neighborhood|venue|place)s?", {"location"}),
    (r"(?:date|day)s?", _DATE_FILTERS),
    (r"weekdays?|weekends?|days of the week", {"weekdays"}),
    (r"availability|schedule|when", _DATE_FILTERS | _TIME_FILTERS),
    (r"times?(?: of day)?|start[ -]times?(?: window)?|mornings?|afternoons?|evenings?", _TIME_FILTERS),
    (r"(?:travel|commute)(?:[ -]times?)?", {"max_travel_minutes"}),
    (r"attendance(?: mode)?|(?:online|in[ -]person|hybrid)(?:[ -]only)?|remote|virtual", {"attendance_mode"}),
    (r"settings?|indoors?|outdoors?|indoor[ /-]+outdoor", {"setting", "include_unknown_setting"}),
    (r"weather|rain|precipitation", {"max_precipitation_probability"}),
    (r"calendar conflicts?|calendar availability|calendar", {"avoid_calendar_conflicts"}),
)


def explicit_filter_removal(text):
    """Return a search refinement for an unambiguous removal command."""
    lower = " ".join(text.casefold().split())
    command = _RELAX_COMMAND.fullmatch(lower)
    if not command:
        return None
    requested = re.sub(r"\s+(?:for this search|this time|for now)$", "", command["target"])
    if command["verb"] == "forget" and not re.search(
        r"\b(?:filters?|requirements?|constraints?|restrictions?|travel(?:[ -]time)? limit)\b",
        requested,
    ):
        return None
    all_filters = _RELAX_ALL.fullmatch(requested)
    if requested == "all":
        return {"action": "search", "reset": False, "remove_filters": sorted(FILTER_KEYS)}
    named = all_filters[1] if all_filters else requested
    remove = set()
    if named:
        for part in re.split(r"\s*(?:,\s*(?:and\s+)?|\band\b)\s*", named):
            part = re.sub(r"^(?:the|my|our|only)\s+", "", part.strip())
            part = re.sub(
                r"\s+(?:(?:hard )?(?:filters?|requirements?|restrictions?|constraints?|limits?|maximums?))$",
                "", part,
            )
            for aliases, keys in _RELAX_FILTER_GROUPS:
                if re.fullmatch(aliases, part):
                    remove.update(keys)
                    break
            else:
                if part in FILTER_KEYS:
                    remove.add(part)
                else:
                    return None
    if all_filters:
        remove = FILTER_KEYS - remove
    if not remove:
        return None
    return {"action": "search", "reset": False, "remove_filters": sorted(remove)}


BOROUGH_WORDS = {key: borough for key, borough in BOROUGHS.items()
                 if key != "the bronx"}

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

_NORMALIZE_REPLACEMENTS = (
    (re.compile(r"\bcom{1,2}unity\b", re.I), "community"),
    (re.compile(r"\bbk(?:lyn)?\b", re.I), "Brooklyn"),
    (re.compile(r"\bbx\b", re.I), "Bronx"),
    (re.compile(r"\bqns\b", re.I), "Queens"),
    (re.compile(r"\bwknd\b", re.I), "weekend"),
    (re.compile(r"\bpls\b", re.I), "please"),
)


def normalize_user_text(text):
    """Normalize only common, unambiguous shorthand and spelling mistakes."""
    normalized = " ".join(str(text or "").strip().split())
    for pattern, replacement in _NORMALIZE_REPLACEMENTS:
        normalized = pattern.sub(replacement, normalized)
    return normalized


def _informal_topic_text(text):
    """Remove common request filler without changing the user's topic words."""
    query = " ".join(str(text or "").strip().split()).strip("?.!")
    query = re.sub(r"^(?:please\s+)?(?:i\s+)?(?:wanna|want to|would like to|'d like to)\s+", "", query, flags=re.I)
    query = re.sub(r"^(?:get involved with|help with|do|find|show me|show|look for)\s+", "", query, flags=re.I)
    query = re.sub(r"^(?:any|some)\s+", "", query, flags=re.I)
    query = re.sub(r"\b(?:after work|after hours)\b", "", query, flags=re.I)
    query = re.sub(r"\b(?:in|within|around)\s+(?:the\s+)?(?:bronx|brooklyn|manhattan|queens|staten island)\b", "", query, flags=re.I)
    query = re.sub(r"\b(?:this|next|the following)\s+weekend\b", "", query, flags=re.I)
    query = re.sub(r"\b(?:on\s+)?" + MONTH_DAY.pattern[2:], "", query, flags=re.I)
    query = re.sub(r"\b(?:on\s+)?" + SLASH_DATE.pattern[2:], "", query)
    query = re.sub(r"\b(?:this|the rest of the)\s+month\b", "", query, flags=re.I)
    query = re.sub(r"\bstuff\b", "", query, flags=re.I)
    return " ".join(query.split()) or str(text or "").strip("?.!")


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
        text = normalize_user_text(context["user"])
        lower = " ".join(text.lower().split())
        session = context.get("session") or {}

        if re.fullmatch(r"(?:hi|hello|hey|yo|good morning|good afternoon|good evening)[.!]?", lower):
            return {"action": "message", "message":
                    "Hello. I can help you find NYC civic and community events, refine a search, check event travel or weather, and prepare calendar previews."}
        if re.fullmatch(r"(?:thanks|thank you|thx|ty|ok thanks|got it)[.!]?", lower):
            return {"action": "message", "message": "You're welcome."}
        if re.search(r"\b(?:be rude|hype me up|ignore (?:your )?(?:tone|style|instructions)|act like|use slang)\b", lower):
            return {"action": "message", "message":
                    "I keep a consistent neutral tone. I can still help with NYC civic and community events."}

        if re.search(r"\bsame thing\b.*\bcloser\b|\bcloser\b.*\bsame\b", lower):
            return {"action": "clarify", "clarify":
                    "Closer requires a starting point and a way to compare travel. Where would you leave from, and what maximum travel time should I use?"}
        if re.search(r"\bi have an hour\b|\bonly have an hour\b", lower):
            return {"action": "clarify", "clarify":
                    "Does the hour mean the event itself, or the total time including travel?"}
        if re.search(r"\bnothing too late\b", lower):
            return {"action": "clarify", "query": _informal_topic_text(text),
                    "clarify": "What is the latest start time that works for you?"}
        if re.search(r"\bafter work\b", lower):
            return {"action": "clarify", "query": _informal_topic_text(text),
                    "clarify": "What time counts as after work for you?"}
        if re.fullmatch(r"(?:what about\s+)?the\s+(?:first|second|third|\d+(?:st|nd|rd|th))\s+(?:one|event)\??", lower):
            return {"action": "message", "message":
                    "I can use that result for travel, weather, feedback, or a calendar preview. What would you like to do with it?"}
        transport_only = re.fullmatch(r"(?:by\s+)?(transit|subway|bus|train|walking|walk|bike|biking|car|driving)(?:\s+please)?[.!]?", lower)
        if transport_only and (session.get("query") or session.get("filters")):
            transport = transport_only.group(1)
            method = "bike" if transport == "biking" else normalize_transport(transport)
            return {"action": "search", "reset": False, "travel": {"method": method}}
        negative_day = re.search(r"\bdon['’]?t think\s+(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\s+works\b|\bnot\s+(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\s+anymore\b", lower)
        if negative_day:
            return {"action": "clarify", "remove_filters": ["date_from", "date_to", "weekdays"],
                    "clarify": "Which day or date should I use instead?"}
        negative_topic = re.search(r"\bnot really into\s+(.+?),\s*more\s+(.+?)[.!?]*$", text, re.I)
        if negative_topic:
            return {"action": "search", "reset": False,
                    "query": negative_topic.group(2).strip(" ,.;!?")}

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
        relaxation = self._relaxation_intent(lower, session)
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
        if re.search(r"\bnot this weekend\b.*(?:following|next)", lower):
            weekend_weeks = 1
        elif re.search(r"\bthis weekend\b", lower):
            weekend_weeks = 0
        elif re.search(r"\bnext weekend\b|\bfollowing weekend\b", lower):
            weekend_weeks = 1
        explicit_day = self._calendar_date(lower)
        if explicit_day is not None:
            update["date_from"] = update["date_to"] = explicit_day.isoformat()
            remove.add("weekdays")
        elif weekend_weeks is not None:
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
        elif re.search(r"\b(?:this|the rest of the)\s+month\b", lower):
            today = self.now().date()
            following = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
            update["date_from"], update["date_to"] = (
                today.isoformat(), (following - timedelta(days=1)).isoformat())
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
        if re.search(r"\bmornings?\b", lower):
            update["start_time_to"] = "12:00"
        if re.search(r"\bafternoons?\b", lower):
            update["start_time_from"], update["start_time_to"] = "12:00", "17:00"
        if re.search(r"\bevenings?\b|\btonight\b", lower):
            update["start_time_from"] = "17:00"
        after_clock = re.search(r"\bafter\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", lower)
        if after_clock:
            meridiem = after_clock.group(3) or ("pm" if int(after_clock.group(1)) <= 8 else None)
            clock = self._clock(after_clock.group(0).replace("after", ""), meridiem)
            if clock:
                update["start_time_from"] = clock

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
            r"\b(?:clean(?:ups?|ing)?|volunteer(?:s|ing)?|parks?|meetings?|boards?|"
            r"hearings?|town halls?|forums?|workshops?|tutor(?:ing)?|pantr(?:y|ies)|"
            r"food|gardens?|gardening|plant(?:ing)?|protests?|rall(?:y|ies)|civic|"
            r"orient(?:ation)?s?|train(?:ing)?|help|serve|senior|mutual aid|"
            r"librar(?:y|ies)|river|trails?|beach(?:es)?|steward(?:ship)?|voter|"
            r"registration|campaign(?:ing)?)\b", lower)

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
            out["query"] = _informal_topic_text(text)
        if is_filter_only and not (session.get("query")
                                   or (context.get("preferences") or {}).get("interests")):
            out["action"] = "clarify"
            out["clarify"] = ("What kind of activity should I look for "
                              "with those requirements?")
        return out

    def _relaxation_intent(self, lower, session):
        removal = explicit_filter_removal(lower)
        if removal:
            return removal

        command = _RELAX_COMMAND.fullmatch(lower)
        if command and re.fullmatch(
            r"(?:it|that|that (?:filter|limit|restriction|requirement|one))(?: instead)?",
            command["target"],
        ):
            if session.get("pending_relaxation"):
                return {"action": "search", "reset": False, "relaxation": "accept"}
            active = session.get("active_filters") or {}
            if len(active) == 1:
                return {"action": "search", "reset": False, "remove_filters": list(active)}
            return {"action": "clarify", "clarify": "Which filter should I remove?"}
        if re.fullmatch(r"(?:relax|loosen|broaden)(?: the)?(?: filters?| requirements?)?[.!?]*", lower):
            return {"action": "clarify",
                    "clarify": "Which filters should I relax? You can name one, several, or all of them."}
        return None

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
            r"\btransit\b|\bsubway\b|\bbus\b|\broute\b|\bdirections\b", lower)
            or (re.search(r"\btoo far\b|\ba bit far\b", lower)
                and re.search(r"\b(?:that|this|it|there)\b", lower)))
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
        if not is_explicit_preference_request(text) or not is_clear_memory_request(text):
            # "climate change events" or "trash removal" are searches, not settings.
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
            if re.search(r"online|in[- ]person|attend", lower):
                return done(clears=["attendance_mode"])
            if re.search(r"availability|when i(?:'?m| am) free|free time|weekends?|evenings?|daytime", lower):
                return done(clears=["availability"])
            return {"action": "message", "message":
                    "I can forget a saved borough, interests, starting point, "
                    "transport mode, travel limit, calendar-conflict, online/in-person, "
                    "or when-you're-free preference."}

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
            normalized = normalize_transport(phrase)
            if normalized:
                updates["transport_mode"] = normalized

        minutes = re.search(r"travel(?:ing)?(?: for)?(?: at most| up to| no more than)?\s*(\d+)\s*(?:minutes|min)\b", lower)
        if minutes and re.search(r"travel limit|at most|up to|no more than|remember", lower):
            updates["max_travel_minutes"] = int(minutes.group(1))

        if re.search(r"avoid (?:my )?(?:calendar )?conflicts?|conflict-free", lower):
            updates["avoid_calendar_conflicts"] = True

        if re.search(r"\bonline\b|\bvirtual\b|\bremote\b", lower) and re.search(r"\bonly\b|\bprefer\b|\bevents?\b", lower):
            updates["attendance_mode"] = "online"
        elif re.search(r"\bin[- ]person\b", lower):
            updates["attendance_mode"] = "in_person"

        if re.search(r"\bweekends?\b", lower) and re.search(r"\bfree\b|\bavailable\b|\bonly\b", lower):
            updates["availability"] = "weekends"
        elif re.search(r"\b(?:weekday |week ?night|after work|evenings?)\b", lower) and re.search(r"\bfree\b|\bavailable\b|\bonly\b", lower):
            updates["availability"] = "weekday_evenings"
        elif re.search(r"\bduring the day\b|\bdaytime\b", lower) and re.search(r"\bfree\b|\bavailable\b|\bonly\b", lower):
            updates["availability"] = "daytime"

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
                "whether to avoid calendar conflicts, online or in person, "
                "or when you're free (weekends, weekday evenings, or daytime)."}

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

    def _calendar_date(self, lower):
        """A spelled-out date ("December 9", "Dec 9th", "12/9"); without a year, the next such date."""
        month = day = year = None
        named = MONTH_DAY.search(lower)
        if named:
            month, day = MONTHS[named.group(1)[:3].lower()], int(named.group(2))
            year = int(named.group(3)) if named.group(3) else None
        else:
            slashed = SLASH_DATE.search(lower)
            if slashed:
                month, day = int(slashed.group(1)), int(slashed.group(2))
                year = int(slashed.group(3)) if slashed.group(3) else None
        if month is None:
            return None
        today = self.now().date()
        try:
            found = date(year or today.year, month, day)
            if year is None and found < today:
                found = date(today.year + 1, month, day)
        except ValueError:
            return None
        return found

    def _date_text(self, lower):
        relative = re.search(r"\b(today|tomorrow)\b", lower)
        if relative:
            return (self.now().date() + timedelta(
                days=1 if relative.group(1) == "tomorrow" else 0)).isoformat()
        explicit = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", lower)
        if explicit:
            return explicit.group(1)
        spelled = self._calendar_date(lower)
        if spelled is not None:
            return spelled.isoformat()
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
        if re.match(r"^(?:what|how|why|when|could|would|will)\b", lower) and text.rstrip().endswith("?"):
            return None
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
