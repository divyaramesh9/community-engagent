"""Grounded response cards, diagnostics, relaxation offers, and redaction.

Everything here transforms already validated backend data into display-safe
structures or user-facing explanatory text. No model-authored content is
trusted as fact.
"""

from datetime import date, datetime, timedelta
import re
from zoneinfo import ZoneInfo

from conversation_terms import BOROUGHS
from style_policy import is_appropriate_heading
from event_media import event_image


def _soft_borough_from_texts(values):
    for value in values or []:
        lower = value.casefold()
        for key, borough in BOROUGHS.items():
            if key in lower:
                return borough
    return None


def _safe_links(event):
    """Keep only http/https publisher and registration links."""
    urls = []
    for url in event.get("source_urls") or []:
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            urls.append(url)
    registration = event.get("registration_url")
    if not (isinstance(registration, str)
            and registration.startswith(("http://", "https://"))):
        registration = None
    return urls, registration


def _setting_label(setting):
    return {"indoor": "Indoor", "outdoor": "Outdoor"}.get(
        setting, "Indoor/outdoor setting unverified")


def _public_schedule(event):
    """Whitelisted public schedule fields shared by cards and occurrences."""
    urls, registration = _safe_links(event)
    fields = {key: event.get(key) for key in (
        "event_id", "display_location", "resolved_attendance_mode", "setting",
        "venue_name", "street_address", "location_text", "attendance_mode",
        "borough", "start_date", "start_time", "end_date", "end_time", "timezone",
        "travel_minutes", "precipitation_probability", "weather",
    )}
    fields.update({
        "display_location": fields["display_location"] or "Location not published",
        "setting_label": _setting_label(fields["setting"]),
        "source_urls": urls,
        "registration_url": registration,
    })
    return fields


def event_card(event):
    """Build a factual card directly from the search tool result."""
    card = _public_schedule(event)
    card.update({
        "title": event.get("title"),
        "description": event.get("description"),
        "organizer": event.get("organizer"),
        "event_type": event.get("event_type"),
        "borough": event.get("borough"),
        "occurrence_count": event.get("occurrence_count"),
        # A photo, venue picture or host logo already saved locally; None keeps the drawing.
        "image": event_image(event),
        "occurrences": [_public_schedule(option)
                        for option in event.get("occurrences") or []],
    })
    return card


def flatten_occurrences(cards):
    """Flatten result cards into selectable occurrence records.

    Grouped occurrence options carry the exact shift ID and schedule but omit
    fields shared with the representative card, so copy those display fields
    from the card without treating them as newly verified occurrence facts.
    """
    flattened = []
    shared = ("title", "description", "organizer", "event_type", "borough", "display_location",
              "resolved_attendance_mode", "setting", "venue_name", "street_address",
              "location_text", "attendance_mode", "start_date", "start_time",
              "end_date", "end_time", "timezone", "source_urls", "registration_url")
    for card_index, card in enumerate(cards, start=1):
        options = card.get("occurrences") or [{}]
        for option in options:
            merged = {key: card.get(key) for key in shared}
            merged["event_id"] = card.get("event_id")
            for key, value in option.items():
                if value is not None and key != "score":
                    merged[key] = value
            merged["display_card_index"] = card_index
            merged["display_occurrence_index"] = len(flattened) + 1
            merged["display_card_occurrence_count"] = len(options)
            flattened.append(merged)
    return flattened


def _readable_date(value):
    try:
        parsed = date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return str(value)
    return f"{parsed.strftime('%B')} {parsed.day}, {parsed.year}"


def _filters_text(filters):
    parts = []
    if filters.get("boroughs"):
        parts.append("in " + " or ".join(filters["boroughs"]))
    if filters.get("date_from") and filters.get("date_to"):
        if filters["date_from"] == filters["date_to"]:
            parts.append(f"on {_readable_date(filters['date_from'])}")
        else:
            parts.append(f"from {_readable_date(filters['date_from'])} "
                         f"to {_readable_date(filters['date_to'])}")
    elif filters.get("date_from"):
        parts.append(f"on or after {_readable_date(filters['date_from'])}")
    elif filters.get("date_to"):
        parts.append(f"on or before {_readable_date(filters['date_to'])}")
    if filters.get("weekdays"):
        days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
                "Saturday", "Sunday"]
        selected = set(filters["weekdays"])
        if selected == {0, 1, 2, 3, 4}:
            parts.append("on weekdays")
        elif selected == {5, 6}:
            parts.append("on weekends")
        elif selected != set(range(7)):
            parts.append("on " + ", ".join(days[d] for d in sorted(selected)))
    if filters.get("day_times"):
        from day_times import describe
        parts.append(describe(filters["day_times"]))
    if filters.get("start_time_from") or filters.get("start_time_to"):
        parts.append("starting "
                     + (f"between {filters.get('start_time_from') or '00:00'} "
                        f"and {filters.get('start_time_to') or '24:00'}"))
    if filters.get("location"):
        parts.append(f"near “{filters['location']}”")
    if filters.get("attendance_mode"):
        parts.append({"online": "online only", "in_person": "in person only",
                      "hybrid": "hybrid only"}[filters["attendance_mode"]])
    if filters.get("setting"):
        label = {"indoor": "indoor", "outdoor": "outdoor"}[filters["setting"]]
        if filters.get("include_unknown_setting"):
            label += " or unverified-setting"
        parts.append(label + " only")
    if filters.get("max_travel_minutes") is not None:
        parts.append(f"within {filters['max_travel_minutes']:g} minutes of travel")
    if filters.get("max_precipitation_probability") is not None:
        parts.append(f"with at most {filters['max_precipitation_probability']:g}% "
                     "chance of precipitation")
    if filters.get("avoid_calendar_conflicts"):
        parts.append("avoiding your saved calendar conflicts")
    return " ".join(parts)


def _diagnostic_notes(result, *, exclude=()):
    """User-facing explanations grounded in the returned diagnostics."""
    unknown = result.get("unverified_counts") or {}
    excluded = set(exclude)
    explanations = {
        "setting": "some relevant listings don't say whether they're indoors or outdoors",
        "attendance_mode": "some listings don't specify how to attend",
        "location": "some listings don't publish a usable location",
        "start_time": "some listings don't publish a start time",
        "calendar_conflict": "availability couldn't be checked for some shifts",
        "source_status": "some occurrences couldn't be verified against the "
                         "publisher's current listing",
        "travel_time": "travel time couldn't be estimated for some options "
                       "(a missing venue, address, or provider error leaves it unknown)",
    }
    notes = [text for key, text in explanations.items()
             if unknown.get(key) and key not in excluded]
    if result.get("no_route_count") and "travel_time" not in excluded:
        notes.append(f"no route was found for {result['no_route_count']} checked shift(s)")
    if unknown.get("weather") and "weather" not in excluded:
        notes.append("the precipitation forecast couldn't be checked for some "
                     "events (it may be outside the 10-day hourly window)")
    for failure in result.get("provider_errors") or []:
        notes.append(f"the {failure.get('operation', 'provider')} check is "
                     "currently unavailable")
    skipped = result.get("provider_skipped_counts") or {}
    for operation, count in sorted(skipped.items()):
        notes.append(f"{count} {operation} check(s) were skipped after an "
                     "earlier provider failure")
    return notes


def _relaxation_offer(filters, result, *, saved_filters=()):
    """Propose one concrete relaxation when diagnostics support it.

    Returns {updates, question} or None. Applying the updates must keep all
    other requirements intact; acceptance is handled explicitly on the next
    turn and only these updates are ever applied.
    """
    if "filter_relaxation" in result:
        verified = result["filter_relaxation"]
        if not verified:
            return None
        article = "your saved " if set(verified["updates"]) <= set(saved_filters) else "the "
        labels = [article + label for label in verified["labels"]]
        if len(labels) == 1:
            requirements = labels[0]
        elif len(labels) == 2:
            requirements = " and ".join(labels)
        else:
            requirements = ", ".join(labels[:-1]) + ", and " + labels[-1]
        if verified.get("basis") == "catalog":
            question = (f"The catalog suggests that removing {requirements} could bring up matches. "
                        "Try that search and check the listings?")
        else:
            question = (f"Removing {requirements} would bring up matching events. "
                        "Search with those changes for this conversation?")
        return {"updates": verified["updates"], "question": question}
    events = result.get("events") or []
    unknown = result.get("unverified_counts") or {}
    if events and len(events) >= 3:
        return None
    if (filters.get("setting") and not filters.get("include_unknown_setting")
            and unknown.get("setting")):
        return {
            "updates": {"include_unknown_setting": True},
            "diagnostic": "setting",
            "question": "Some relevant listings don't specify whether they're "
                        "indoors or outdoors. Would you like me to include "
                        "them, labeled as unverified?",
        }
    if filters.get("attendance_mode") and unknown.get("attendance_mode"):
        return {
            "updates": {"attendance_mode": None},
            "diagnostic": "attendance_mode",
            "question": "Many listings don't specify how to attend. Removing "
                        "the attendance filter may also include events with a "
                        "different confirmed attendance mode. Broaden the "
                        "search this way?",
        }
    if filters.get("boroughs") and unknown.get("borough") and not events:
        return {
            "updates": {"boroughs": None},
            "diagnostic": "borough",
            "question": "Some listings don't publish a borough, so the "
                        "borough requirement excluded them. Removing it would "
                        "also allow events in other boroughs. Remove the "
                        "borough requirement?",
        }
    if (filters.get("max_travel_minutes") is not None and not events
            and (unknown.get("travel_time") or result.get("no_route_count"))):
        return {
            "updates": {"max_travel_minutes": None},
            "diagnostic": "travel_time",
            "question": "Travel time couldn't be verified for some options. "
                        "Remove the travel-time limit and keep everything "
                        "else?",
        }
    if (filters.get("max_precipitation_probability") is not None
            and not events and unknown.get("weather")):
        return {
            "updates": {"max_precipitation_probability": None},
            "diagnostic": "weather",
            "question": "The precipitation forecast couldn't be checked for "
                        "some events. Remove the weather requirement and keep "
                        "everything else?",
        }
    return None


def _redact_secret_text(text):
    if not isinstance(text, str):
        return text
    text = re.sub(r"(?i)(api[_-]?key|key|token|secret)=([^\s&]+)", r"\1=[redacted]", text)
    return re.sub(r"AIza[0-9A-Za-z_-]{20,}", "[redacted-api-key]", text)


def _redact_trace_data(value):
    if isinstance(value, str):
        return _redact_secret_text(value)
    if isinstance(value, dict):
        redacted = {}
        for key, item in value.items():
            key_text = str(key).casefold()
            if (any(marker in key_text for marker in ("token", "api_key", "apikey", "secret"))
                    or key_text == "origin"):
                redacted[key] = "[redacted]" if item is not None else item
            else:
                redacted[key] = _redact_trace_data(item)
        return redacted
    if isinstance(value, (list, tuple, set)):
        return [_redact_trace_data(item) for item in value]
    return value


def _redacted_interpretation_value(key, value):
    """Keep structure useful for debugging without private places/calendar text."""
    if isinstance(value, set):
        value = sorted(value)
    if key in {"message", "clarify"} and isinstance(value, str):
        # Model-authored user text can accidentally echo a precise origin or
        # private calendar detail; the trace only needs that the field existed.
        return "[redacted]"
    if not isinstance(value, dict):
        return _redact_trace_data(value)
    value = dict(value)
    if key in {"travel", "travel_weather", "control"} and value.get("origin"):
        value["origin"] = "[redacted]"
    if key == "control":
        for field_name in ("target", "destination"):
            if value.get(field_name):
                value[field_name] = "[redacted]"
    if key == "preference_updates" and value.get("origin"):
        value["origin"] = "[redacted]"
    if key == "calendar":
        for field_name in ("target", "title", "location"):
            if value.get(field_name):
                value[field_name] = "[redacted]"
        changes = value.get("changes")
        if isinstance(changes, dict):
            changes = dict(changes)
            for field_name in ("title", "location"):
                if changes.get(field_name):
                    changes[field_name] = "[redacted]"
            value["changes"] = changes
    return _redact_trace_data(value)


DEFAULT_HEADING = "For you"
_BROAD_QUERIES = {"civic and community events", "events", "things to do"}
_DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _month_day(value):
    return f"{value.strftime('%B')} {value.day}"


def _when_phrase(filters, today):
    """A short, natural phrase for the date part of a search ("this weekend")."""
    def parse(name):
        try:
            return date.fromisoformat(str(filters.get(name)))
        except (TypeError, ValueError):
            return None
    start, end = parse("date_from"), parse("date_to")
    if start and end:
        ahead = (start - today).days
        if start == end:
            if ahead == 0:
                return "today"
            if ahead == 1:
                return "tomorrow"
            if 1 < ahead < 7:
                return "on " + _DAY_NAMES[start.weekday()]
            return "on " + _month_day(start)
        if start.weekday() == 5 and (end - start).days == 1:
            return "this weekend" if 0 <= ahead < 7 else "the weekend of " + _month_day(start)
        if ahead <= 0 and (end - today).days <= 6:
            return "this week"
        if start.month == end.month:
            return f"{_month_day(start)}–{end.day}"
        return f"{_month_day(start)} – {_month_day(end)}"
    if start:
        return "from " + _month_day(start)
    if end:
        return "through " + _month_day(end)
    days = sorted(set(filters.get("weekdays") or []))
    if days == [5, 6]:
        return "on weekends"
    if days == [0, 1, 2, 3, 4]:
        return "on weekdays"
    if days and all(isinstance(d, int) and 0 <= d <= 6 for d in days):
        names = [_DAY_NAMES[d] + "s" for d in days]
        return "on " + (names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1])
    return ""


def _time_phrase(filters):
    start, end = filters.get("start_time_from") or "", filters.get("start_time_to") or ""
    if start and start >= "17:00":
        return "in the evening"
    if end and end <= "12:00":
        return "in the morning"
    if start >= "12:00" and end and end <= "17:00":
        return "in the afternoon"
    return ""


# Conversational padding that a topic picked straight from a message can carry.
_LEADING_FILLER = re.compile(r"^(?:(?:can you |could you |please )?(?:find|show|get|give)(?: me)?|i(?:'d| would)? (?:like|want|need)(?: to)?(?: find)?|looking for|any|some)\s+", re.I)
_TRAILING_FILLER = re.compile(r"\s+(?:(?:that|which)\s+)?(?:i|we)\s+(?:can|could|might|would)\b.*$|\s+(?:for|near|around)\s+me\b.*$|\s+(?:please|thanks?)\b.*$", re.I)


def _topic_words(query):
    topic = " ".join(str(query or "").split()).strip(" .?!")
    for _ in range(2):
        topic = _LEADING_FILLER.sub("", topic)
    return _TRAILING_FILLER.sub("", topic).strip(" ,.")


def results_heading(query, filters, *, soft_borough=None, today=None):
    """A short heading for a results list that sums up the search as the
    conversation has shaped it so far: topic, place and time, e.g.
    "Park cleanups in Brooklyn this weekend". Falls back to "For you" when the
    search has nothing specific to name."""
    filters = filters or {}
    today = today or datetime.now(ZoneInfo("America/New_York")).date()
    topic = _topic_words(query)
    if topic and not is_appropriate_heading(topic):
        topic = ""  # never repeat unsuitable wording back as a title; describe the rest of the search instead
    boroughs = [b for b in filters.get("boroughs") or [] if isinstance(b, str)]
    for name in boroughs + ([soft_borough] if soft_borough else []):
        topic = re.sub(rf"\s+in\s+{re.escape(name)}$", "", topic, flags=re.IGNORECASE)
    broad = not topic or topic.casefold() in _BROAD_QUERIES or "," in topic
    words = topic.casefold()
    lead = []
    if filters.get("attendance_mode") == "online" and "online" not in words:
        lead.append("online")
    elif filters.get("attendance_mode") == "in_person" and "in person" not in words and "in-person" not in words:
        lead.append("in-person")
    if filters.get("setting") in ("indoor", "outdoor") and filters["setting"] not in words:
        lead.append(filters["setting"])
    if broad:
        topic = "events" if lead else ""
    tail = []
    if boroughs and not any(b.casefold() in words for b in boroughs):
        tail.append("in " + " or ".join("the Bronx" if b == "Bronx" else b for b in boroughs))
    if isinstance(filters.get("location"), str) and filters["location"].strip():
        tail.append("near " + filters["location"].strip())
    for phrase in (_when_phrase(filters, today), _time_phrase(filters)):
        if phrase:
            tail.append(phrase)
    if not topic and tail:
        topic = "things to do"
    if not topic:
        return DEFAULT_HEADING
    text = " ".join(lead + [topic[0].lower() + topic[1:] if lead else topic] + tail)
    text = text[0].upper() + text[1:]
    if len(text) > 80:
        text = text[:80].rsplit(" ", 1)[0]
    return text if is_appropriate_heading(text) else DEFAULT_HEADING
