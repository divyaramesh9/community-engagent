"""Conversational agent for the NYC civic event catalog.

The agent interprets one user turn at a time into a validated structured
request, merges approved preferences from the UserStore, calls the bounded
search/calendar-proposal backend, and formats grounded responses. The language
model only produces an interpretation; validation, preference writes, filter
merging, reference resolution, tool invocation, and result formatting happen
here. The model never sees publisher content, private calendar rows, approval
tokens, or database access. Calendar proposals stop at backend previews; only
the trusted UI confirmation path can commit them.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from difflib import SequenceMatcher
import json
import re
import uuid
from math import isfinite
from zoneinfo import ZoneInfo

from event_retrieval import NY, EventFilters

FILTER_KEYS = {f for f in EventFilters.__dataclass_fields__}
BOROUGHS = {
    "bronx": "Bronx", "the bronx": "Bronx", "brooklyn": "Brooklyn",
    "manhattan": "Manhattan", "queens": "Queens", "staten island": "Staten Island",
}
TRAVEL_METHODS = {"car", "public transit", "walk", "bike"}
ATTENDANCE_MODES = {"online", "in_person", "hybrid"}
SETTINGS = {"indoor", "outdoor"}
MAX_MODEL_CALLS = 2  # one interpretation plus a single corrective retry
MAX_HISTORY = 6
PREFERENCE_KEYS = {
    "interests", "borough", "borough_enforcement", "origin",
    "transport_mode", "max_travel_minutes", "avoid_calendar_conflicts",
}
CALENDAR_OPERATIONS = {"add_event", "add_busy", "edit", "remove"}
CALENDAR_CHANGE_KEYS = {"date", "start_time", "end_time", "title", "location"}
GENERIC_TARGET_WORDS = {
    "add", "save", "put", "schedule", "calendar", "entry", "event", "shift",
    "the", "that", "this", "it", "my", "to", "from", "on", "in", "a", "an",
}
REFERENCE_TARGET_WORDS = GENERIC_TARGET_WORDS | {
    "at", "for", "with", "by", "and", "or", "please", "use", "choose",
    "exact", "option", "options", "result", "results", "one", "ones",
    "occurrence", "occurrences", "like", "liked", "love", "loved",
    "dismiss", "hide", "feedback", "mean", "showing", "displayed",
}
DAY_NAMES = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
             "friday": 4, "saturday": 5, "sunday": 6}
ORDINAL_POSITIONS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
}
REFERENCE_TIME_WORDS = set(DAY_NAMES) | {
    "today", "tomorrow", "morning", "afternoon", "evening", "tonight",
    "noon", "midnight", "am", "pm", "a", "p", "m",
}


def _stem_token(token):
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _stemmed_tokens(text):
    return [_stem_token(token) for token in re.findall(r"[a-z0-9]+", text.casefold())]


def _reference_parts(text):
    """Meaningful reference words, preserving order and simple plural variants."""
    parts = []
    for token in _stemmed_tokens(text):
        if (token.isdigit() or token in REFERENCE_TARGET_WORDS
                or token in REFERENCE_TIME_WORDS):
            continue
        if token not in parts:
            parts.append(token)
    return parts


def _compact_reference(parts):
    return "".join(parts)


def _position_reference(text):
    """Return a 1-based displayed-result position for ordinal references."""
    lower = " ".join(text.casefold().replace(".", "").split())
    for word, position in ORDINAL_POSITIONS.items():
        if (re.fullmatch(rf"(?:the\s+)?{word}(?:\s+one)?!?", lower)
                or re.search(rf"\b{word}\s+(?:event|shift|(?:calendar\s+)?entry|option|result|one|listed|shown)\b", lower)
                or re.search(rf"\b{word}(?:\s+one)?\s+(?:in|from)\s+the\s+(?:list|results)\b", lower)):
            return position
    suffixed = (re.search(
        r"\b(\d{1,2})(?:st|nd|rd|th)\s+(?:event|shift|(?:calendar\s+)?entry|option|result|one|listed|shown)\b", lower)
        or re.search(
            r"\b(\d{1,2})(?:st|nd|rd|th)(?:\s+one)?\s+(?:in|from)\s+the\s+(?:list|results)\b", lower))
    bare_suffixed = re.fullmatch(r"(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)(?:\s+one)?!?", lower)
    if suffixed or bare_suffixed:
        return int((suffixed or bare_suffixed).group(1))
    cardinal = re.search(r"\b(?:event|shift|(?:calendar\s+)?entry|option|result)\s+(?!#\s*)(\d{1,2})\b", lower)
    if cardinal:
        return int(cardinal.group(1))
    bare = re.fullmatch(r"(?:the\s+)?(\d{1,2})(?:\s+one)?!?", lower)
    if bare:
        return int(bare.group(1))
    return None


def _explicit_number(text, patterns):
    lower = " ".join(text.casefold().split())
    for pattern in patterns:
        match = re.search(pattern, lower)
        if match:
            return int(match.group(1))
    return None


def _explicit_event_number(text):
    """Extract only deliberately numbered opaque event references.

    A bare ordinal such as "event 2" is a display position, not a database ID.
    Explicit legacy references use a hash or the words number/ID.
    """
    return _explicit_number(text, (
        r"\b(?:event|shift)\s*#\s*(\d+)\b",
        r"\b(?:event|shift)\s+(?:number|id)\s*#?\s*(\d+)\b",
        r"\bid\s*#\s*(\d+)\b",
        r"^#(\d+)[.!]?$",
    ))


def _explicit_entry_number(text):
    return _explicit_number(text, (
        r"\b(?:entry|calendar entry)\s*#\s*(\d+)\b",
        r"\b(?:entry|calendar entry)\s+(?:number|id)\s*#?\s*(\d+)\b",
        r"^#(\d+)[.!]?$",
    ))


def _explicit_id_resolution(candidates, target, supplied_id, extractor, id_key):
    """Resolve deliberate numeric IDs, or None when no explicit-ID rule applies."""
    explicit_ids = []
    if supplied_id is not None:
        explicit_ids.append(supplied_id)
    target_id = extractor(target)
    if target_id is not None:
        explicit_ids.append(target_id)
    for value in dict.fromkeys(explicit_ids):
        matches = [item for item in candidates if item.get(id_key) == value]
        if matches:
            return matches[0], matches
    if target_id is not None or (supplied_id is not None and not target):
        return None, []
    return None


def _position_resolution(candidates, lower):
    """Resolve a display-position reference, or None when none was used."""
    position = _position_reference(lower)
    if position is None:
        return None
    if 1 <= position <= len(candidates):
        return candidates[position - 1], [candidates[position - 1]]
    return None, []


def _filter_reference_times(candidates, lower, *, weekday, day, start_time):
    """Apply day/date/time words in a natural reference to candidate records."""
    filtered = candidates
    mentioned_days = [number for name, number in DAY_NAMES.items()
                      if re.search(rf"\b{name}\b", lower)]
    if mentioned_days:
        filtered = [item for item in filtered if weekday(item) in mentioned_days]

    explicit_date = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", lower)
    if explicit_date:
        filtered = [item for item in filtered
                    if day(item) == explicit_date.group(1)]

    clock = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", lower)
    if clock:
        hour = int(clock.group(1))
        if clock.group(3) == "pm" and hour != 12:
            hour += 12
        if clock.group(3) == "am" and hour == 12:
            hour = 0
        prefix = f"{hour:02d}:{clock.group(2) or '00'}"
        filtered = [item for item in filtered
                    if (start_time(item) or "").startswith(prefix)]

    generic = not (mentioned_days or explicit_date or clock)
    return filtered, generic


class InterpretationError(ValueError):
    """The model output failed structural or semantic validation."""


class InterpreterUnavailable(RuntimeError):
    """The configured interpreter could not produce a response."""


@dataclass
class Session:
    """Conversation state for one demo user session."""

    query: str | None = None
    filters: dict = field(default_factory=dict)  # JSON-friendly hard filters
    travel: dict = field(default_factory=dict)   # {"origin": str, "method": str}
    soft_preferences: list = field(default_factory=list)
    disabled_defaults: set = field(default_factory=set)  # session-only removals overriding saved defaults
    pending_clarification: dict | None = None
    pending_relaxation: dict | None = None
    last_event_ids: list = field(default_factory=list)
    last_occurrences: list = field(default_factory=list)  # flattened public shift data
    pending_calendar: dict | None = None   # unresolved proposal state; no private details in snapshot
    pending_preview: dict | None = None    # preview_id/action only; never an approval token
    pending_preference: dict | None = None # ambiguous persistent update awaiting prefer/only clarification
    history: list = field(default_factory=list)  # [{"user":..., "assistant":...}]

    def snapshot(self):
        """State shared with the interpreter. Contains no publisher content."""
        return {
            "query": self.query,
            "filters": self.filters,
            "travel": self.travel,
            "soft_preferences": self.soft_preferences,
            "disabled_defaults": sorted(self.disabled_defaults),
            "pending_clarification": self.pending_clarification,
            "pending_relaxation": self.pending_relaxation,
            "last_event_count": len(self.last_event_ids),
            "pending_calendar_state": (
                self.pending_calendar.get("state") if self.pending_calendar else None),
        }


def _require(condition, message):
    if not condition:
        raise InterpretationError(message)


def _optional_str(value, name):
    if value is None:
        return None
    _require(isinstance(value, str) and value.strip(),
             f"{name} must be a nonempty string")
    return value.strip()


def _canonical_borough(value):
    _require(isinstance(value, str), "boroughs must be strings")
    name = BOROUGHS.get(" ".join(value.strip().casefold().split()))
    _require(name is not None,
             "borough must be one of Bronx, Brooklyn, Manhattan, Queens, Staten Island")
    return name


def _valid_date(value, name):
    _require(isinstance(value, str), f"{name} must be YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise InterpretationError(f"{name} must be YYYY-MM-DD") from None
    _require(parsed.isoformat() == value, f"{name} must be YYYY-MM-DD")
    return value


def _valid_time(value, name):
    _require(isinstance(value, str), f"{name} must be HH:MM")
    try:
        parsed = time.fromisoformat(value)
    except ValueError:
        raise InterpretationError(f"{name} must be a local HH:MM time") from None
    _require(parsed.tzinfo is None
             and parsed.isoformat(timespec="minutes") == value,
             f"{name} must be a local HH:MM time")
    return value


def _valid_number(value, name, *, minimum=0.0, maximum=None):
    _require(type(value) in (int, float) and isfinite(value),
             f"{name} must be a finite number")
    _require(value >= minimum and (maximum is None or value <= maximum),
             f"{name} is out of range")
    return value


def _valid_weekdays(value):
    _require(isinstance(value, (list, tuple)) and value
             and all(type(day) is int and 0 <= day <= 6 for day in value),
             "weekdays must be a nonempty array of integers from 0 to 6")
    return tuple(value)


def _valid_boroughs(value):
    _require(isinstance(value, (list, tuple)) and value,
             "boroughs must be a nonempty array")
    return tuple(_canonical_borough(borough) for borough in value)


def _valid_choice(value, name, choices, message):
    value = _optional_str(value, name)
    _require(value in choices, message)
    return value


def _valid_bool(value, name):
    _require(type(value) is bool, f"{name} must be a boolean")
    return value


FILTER_VALIDATORS = {
    "date_from": lambda v: _valid_date(v, "date_from"),
    "date_to": lambda v: _valid_date(v, "date_to"),
    "weekdays": _valid_weekdays,
    "start_time_from": lambda v: _valid_time(v, "start_time_from"),
    "start_time_to": lambda v: _valid_time(v, "start_time_to"),
    "boroughs": _valid_boroughs,
    "location": lambda v: _optional_str(v, "location"),
    "attendance_mode": lambda v: _valid_choice(
        v, "attendance_mode", ATTENDANCE_MODES,
        "attendance_mode must be online, in_person, or hybrid"),
    "setting": lambda v: _valid_choice(
        v, "setting", SETTINGS, "setting must be indoor or outdoor"),
    "include_unknown_setting": lambda v: _valid_bool(v, "include_unknown_setting"),
    "avoid_calendar_conflicts": lambda v: _valid_bool(v, "avoid_calendar_conflicts"),
    "max_travel_minutes": lambda v: _valid_number(v, "max_travel_minutes"),
    "max_precipitation_probability": lambda v: _valid_number(
        v, "max_precipitation_probability", maximum=100),
}


def normalize_transport(value):
    normalized = " ".join(value.strip().casefold().split()) if isinstance(value, str) else ""
    normalized = {"transit": "public transit", "subway": "public transit",
                  "bus": "public transit", "train": "public transit",
                  "walking": "walk", "driving": "car", "bicycle": "bike",
                  "cycling": "bike"}.get(normalized, normalized)
    return normalized if normalized in TRAVEL_METHODS else None


def validate_preference_updates(raw):
    """Validate the documented persistent preference schema.

    Schema: interests=[strings]; borough=NYC borough;
    borough_enforcement="prefer" (flexible default) or "only" (hard filter);
    origin=place text; transport_mode=car/public transit/walk/bike;
    max_travel_minutes=nonnegative number; avoid_calendar_conflicts=boolean.
    """
    _require(isinstance(raw, dict), "preference_updates must be an object")
    out = {}
    for key, value in raw.items():
        _require(key in PREFERENCE_KEYS, f"unsupported preference: {key}")
        if key == "interests":
            _require(isinstance(value, (list, tuple)) and value
                     and all(isinstance(item, str) and item.strip() and len(item) <= 120
                             for item in value),
                     "interests must be a nonempty array of short strings")
            out[key] = list(dict.fromkeys(item.strip() for item in value))
        elif key == "borough":
            out[key] = _canonical_borough(value)
        elif key == "borough_enforcement":
            _require(value in {"prefer", "only"},
                     "borough_enforcement must be prefer or only")
            out[key] = value
        elif key == "origin":
            out[key] = _optional_str(value, "origin")
        elif key == "transport_mode":
            normalized = normalize_transport(value or "")
            _require(normalized is not None,
                     "transport_mode must be car, public transit, walk, or bike")
            out[key] = normalized
        elif key == "max_travel_minutes":
            out[key] = _valid_number(value, "max_travel_minutes")
        elif key == "avoid_calendar_conflicts":
            _require(type(value) is bool,
                     "avoid_calendar_conflicts must be a boolean")
            out[key] = value
    if "borough_enforcement" in out:
        _require("borough" in out, "borough_enforcement requires a borough update")
    return out


def _positive_id(value, name):
    _require(type(value) is int and 0 < value < 2**63,
             f"{name} must be a positive integer")
    return value


def _reject_positional_id(value, target, explicit_reference, label):
    if (value is not None and target
            and explicit_reference(target) is None
            and _position_reference(target) is not None):
        raise InterpretationError(
            f"{label} must not be inferred from an ordinal or display position")


def validate_calendar_request(raw):
    _require(isinstance(raw, dict), "calendar must be an object")
    allowed = {"operation", "target", "event_id", "entry_id", "date",
               "start_time", "end_time", "title", "location", "changes"}
    _require(not (set(raw) - allowed), "calendar has unsupported fields")
    operation = raw.get("operation")
    _require(operation in CALENDAR_OPERATIONS,
             "calendar operation must be add_event, add_busy, edit, or remove")
    out = {"operation": operation}
    for key in ("target", "title", "location"):
        if key in raw and raw[key] is not None:
            out[key] = _optional_str(raw[key], f"calendar {key}")
    for key in ("event_id", "entry_id"):
        if key in raw and raw[key] is not None:
            out[key] = _positive_id(raw[key], key)
    if raw.get("date") is not None:
        out["date"] = _valid_date(raw["date"], "calendar date")
    for key in ("start_time", "end_time"):
        if key in raw and raw[key] is not None:
            out[key] = _valid_time(raw[key], f"calendar {key}")
    changes = raw.get("changes") or {}
    _require(isinstance(changes, dict), "calendar changes must be an object")
    _require(not (set(changes) - CALENDAR_CHANGE_KEYS),
             "calendar changes contain unsupported fields")
    normalized_changes = {}
    for key, value in changes.items():
        if key == "date":
            normalized_changes[key] = _valid_date(value, "change date")
        elif key in {"start_time", "end_time"}:
            normalized_changes[key] = _valid_time(value, f"change {key}")
        else:
            normalized_changes[key] = _optional_str(value, f"change {key}")
    if normalized_changes:
        out["changes"] = normalized_changes
    _reject_positional_id(out.get("event_id"), out.get("target"),
                          _explicit_event_number, "calendar event_id")
    _reject_positional_id(out.get("entry_id"), out.get("target"),
                          _explicit_entry_number, "calendar entry_id")
    return out


def validate_feedback_request(raw):
    _require(isinstance(raw, dict), "feedback must be an object")
    _require(not (set(raw) - {"reaction", "target", "event_id"}),
             "feedback has unsupported fields")
    reaction = raw.get("reaction")
    _require(reaction in {"like", "dismiss"}, "feedback reaction must be like or dismiss")
    out = {"reaction": reaction}
    if raw.get("target") is not None:
        out["target"] = _optional_str(raw["target"], "feedback target")
    if raw.get("event_id") is not None:
        out["event_id"] = _positive_id(raw["event_id"], "feedback event_id")
    _reject_positional_id(out.get("event_id"), out.get("target"),
                          _explicit_event_number, "feedback event_id")
    return out


def validate_interpretation(raw):
    """Validate and normalize the interpreter's structured output.

    Returns a dict with action, reset, query, filter_updates, remove_filters,
    travel, relaxation, clarify, message, and soft keys. Rejects anything the
    search contract does not support so no invented filter reaches the tool.
    """
    _require(isinstance(raw, dict), "interpretation must be an object")
    allowed = {"action", "reset", "query", "filter_updates", "remove_filters",
               "travel", "relaxation", "clarify", "message", "soft",
               "preference_updates", "preference_clears", "calendar", "feedback"}
    _require(not (set(raw) - allowed), "interpretation has unsupported fields")
    action = raw.get("action")
    _require(action in {"search", "clarify", "message", "preferences", "calendar", "feedback"},
             "action must be search, clarify, message, preferences, calendar, or feedback")
    out = {"action": action, "reset": bool(raw.get("reset", False)),
           "query": _optional_str(raw.get("query"), "query"),
           "clarify": _optional_str(raw.get("clarify"), "clarify"),
           "message": _optional_str(raw.get("message"), "message"),
           "filter_updates": {}, "remove_filters": set(), "travel": {},
           "relaxation": raw.get("relaxation"), "soft": []}
    _require(out["relaxation"] in {None, "accept", "decline"},
             "relaxation must be accept or decline")
    if action == "clarify":
        _require(out["clarify"], "clarify action requires a clarification question")
    if action == "message":
        _require(out["message"], "message action requires message text")

    updates = raw.get("filter_updates") or {}
    _require(isinstance(updates, dict), "filter_updates must be an object")
    for name, value in updates.items():
        _require(name in FILTER_KEYS, f"unsupported filter: {name}")
        _require(value is not None,
                 f"use remove_filters to clear {name}")
        out["filter_updates"][name] = FILTER_VALIDATORS[name](value)

    removals = raw.get("remove_filters") or []
    _require(isinstance(removals, (list, tuple))
             and all(isinstance(n, str) for n in removals),
             "remove_filters must be an array of filter names")
    for name in removals:
        _require(name in FILTER_KEYS, f"cannot remove unsupported filter: {name}")
    out["remove_filters"] = set(removals) - set(out["filter_updates"])

    travel = raw.get("travel") or {}
    _require(isinstance(travel, dict) and not (set(travel) - {"origin", "method"}),
             "travel may only set origin or method")
    for name in ("origin", "method"):
        if name in travel:
            value = travel[name]
            if value is None or (isinstance(value, str) and not value.strip()):
                out["travel"][name] = None  # explicit clear
            else:
                _require(isinstance(value, str), f"{name} must be a string")
                if name == "method":
                    normalized = normalize_transport(value)
                    _require(normalized is not None,
                             "method must be car, public transit, walk, or bike")
                    value = normalized
                out["travel"][name] = value.strip()

    soft = raw.get("soft") or []
    _require(isinstance(soft, (list, tuple))
             and all(isinstance(s, str) and s.strip() for s in soft),
             "soft must be an array of strings")
    out["soft"] = [s.strip() for s in soft]

    updates = raw.get("preference_updates") or {}
    clears = raw.get("preference_clears") or []
    _require(isinstance(clears, (list, tuple))
             and all(isinstance(key, str) for key in clears),
             "preference_clears must be an array of keys")
    out["preference_updates"] = validate_preference_updates(updates)
    out["preference_clears"] = list(dict.fromkeys(clears))
    for key in out["preference_clears"]:
        _require(key in PREFERENCE_KEYS, f"cannot clear unsupported preference: {key}")
    out["calendar"] = validate_calendar_request(raw.get("calendar") or {}) if raw.get("calendar") is not None else None
    if action == "preferences":
        _require(out["preference_updates"] or out["preference_clears"],
                 "preferences action requires an update or clear")
    if action == "calendar":
        _require(out["calendar"], "calendar action requires a calendar request")
    out["feedback"] = validate_feedback_request(raw.get("feedback") or {}) if raw.get("feedback") is not None else None
    if action == "feedback":
        _require(out["feedback"], "feedback action requires feedback")

    effective_dates = {k: v for k, v in out["filter_updates"].items()
                       if k in ("date_from", "date_to", "start_time_from", "start_time_to")}
    _require(not (effective_dates.get("date_from") and effective_dates.get("date_to")
                  and effective_dates["date_from"] > effective_dates["date_to"]),
             "date_from must be on or before date_to")
    _require(not (effective_dates.get("start_time_from") and effective_dates.get("start_time_to")
                  and effective_dates["start_time_from"] > effective_dates["start_time_to"]),
             "start_time_from must be on or before start_time_to")
    return out


def preference_defaults(prefs):
    """Map approved UserStore preferences to search defaults.

    The merged defaults apply only where the current request is silent, so
    the current request always takes precedence. Returns (filters, travel,
    interest_hint). See the preference-key table in the handoff.
    """
    filters, travel = {}, {}
    if not isinstance(prefs, dict):
        return filters, travel, None
    borough = prefs.get("borough")
    if isinstance(borough, str) and borough.strip():
        canon = BOROUGHS.get(" ".join(borough.strip().casefold().split()))
        # Saved boroughs are flexible by default. Only an explicit "only"
        # enforcement becomes a hard retrieval filter.
        if canon and prefs.get("borough_enforcement") == "only":
            filters["boroughs"] = (canon,)
    minutes = prefs.get("max_travel_minutes")
    if type(minutes) in (int, float) and isfinite(minutes) and minutes >= 0:
        filters["max_travel_minutes"] = minutes
    if prefs.get("avoid_calendar_conflicts") is True:
        filters["avoid_calendar_conflicts"] = True
    if isinstance(prefs.get("origin"), str) and prefs["origin"].strip():
        travel["origin"] = prefs["origin"].strip()
    method = prefs.get("transport_mode")
    if isinstance(method, str) and method.strip():
        normalized = normalize_transport(method)
        if normalized:
            travel["method"] = normalized
    interests = prefs.get("interests")
    hint = ", ".join(i.strip() for i in interests
                     if isinstance(i, str) and i.strip()) if isinstance(interests, list) else None
    return filters, travel, hint or None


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
        "start_date", "start_time", "end_date", "end_time", "timezone",
        "travel_minutes", "precipitation_probability",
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
    shared = ("title", "organizer", "event_type", "borough", "display_location",
              "resolved_attendance_mode", "setting", "start_date", "start_time",
              "end_date", "end_time", "timezone", "source_urls", "registration_url")
    for card in cards:
        for option in card.get("occurrences") or [{}]:
            merged = {key: card.get(key) for key in shared}
            merged["event_id"] = card.get("event_id")
            for key, value in option.items():
                if value is not None and key != "score":
                    merged[key] = value
            flattened.append(merged)
    return flattened


def _filters_text(filters):
    parts = []
    if filters.get("boroughs"):
        parts.append("in " + " or ".join(filters["boroughs"]))
    if filters.get("date_from") and filters.get("date_to"):
        parts.append(f"from {filters['date_from']} to {filters['date_to']}")
    elif filters.get("date_from"):
        parts.append(f"on or after {filters['date_from']}")
    elif filters.get("date_to"):
        parts.append(f"on or before {filters['date_to']}")
    if filters.get("weekdays"):
        days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
                "Saturday", "Sunday"]
        parts.append("on " + ", ".join(days[d] for d in filters["weekdays"]))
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


def _diagnostic_notes(result):
    """User-facing explanations grounded in the returned diagnostics."""
    unknown = result.get("unverified_counts") or {}
    explanations = {
        "setting": "some relevant listings don't say whether they're indoors or outdoors",
        "borough": "some listings don't publish a borough, so they couldn't be "
                   "checked against your borough requirement",
        "attendance_mode": "some listings don't specify how to attend",
        "location": "some listings don't publish a usable location",
        "start_time": "some listings don't publish a start time",
        "calendar_conflict": "availability couldn't be checked for some shifts",
        "source_status": "some occurrences couldn't be verified against the "
                         "publisher's current listing",
        "travel_time": "travel time couldn't be estimated for some options "
                       "(a missing venue, address, or provider error leaves it unknown)",
    }
    notes = [text for key, text in explanations.items() if unknown.get(key)]
    if result.get("no_route_count"):
        notes.append(f"no route was found for {result['no_route_count']} checked shift(s)")
    if unknown.get("weather"):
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


def _relaxation_offer(filters, result):
    """Propose one concrete relaxation when diagnostics support it.

    Returns {updates, question} or None. Applying the updates must keep all
    other requirements intact; acceptance is handled explicitly on the next
    turn and only these updates are ever applied.
    """
    events = result.get("events") or []
    unknown = result.get("unverified_counts") or {}
    if events and len(events) >= 3:
        return None
    if (filters.get("setting") and not filters.get("include_unknown_setting")
            and unknown.get("setting")):
        return {
            "updates": {"include_unknown_setting": True},
            "question": "Some relevant listings don't specify whether they're "
                        "indoors or outdoors. Would you like me to include "
                        "them, labeled as unverified?",
        }
    if filters.get("attendance_mode") and unknown.get("attendance_mode"):
        return {
            "updates": {"attendance_mode": None},
            "question": "Many listings don't specify how to attend. Removing "
                        "the attendance filter may also include events with a "
                        "different confirmed attendance mode. Broaden the "
                        "search this way?",
        }
    if filters.get("boroughs") and unknown.get("borough") and not events:
        return {
            "updates": {"boroughs": None},
            "question": "Some listings don't publish a borough, so the "
                        "borough requirement excluded them. Removing it would "
                        "also allow events in other boroughs. Remove the "
                        "borough requirement?",
        }
    if (filters.get("max_travel_minutes") is not None and not events
            and (unknown.get("travel_time") or result.get("no_route_count"))):
        return {
            "updates": {"max_travel_minutes": None},
            "question": "Travel time couldn't be verified for some options. "
                        "Remove the travel-time limit and keep everything "
                        "else?",
        }
    if (filters.get("max_precipitation_probability") is not None
            and not events and unknown.get("weather")):
        return {
            "updates": {"max_precipitation_probability": None},
            "question": "The precipitation forecast couldn't be checked for "
                        "some events. Remove the weather requirement and keep "
                        "everything else?",
        }
    return None


class Agent:
    """One bounded interpret → validate → search → format turn per message."""

    def __init__(self, search_tools, store, interpreter, *, calendar_tools=None,
                 now=None, model_calls=MAX_MODEL_CALLS):
        """search_tools exposes search_events(query, *, filters, limit, origin,
        method). interpreter is a callable taking a context dict and returning
        the raw interpretation object. calendar_tools may propose calendar
        edits but is never exposed to the interpreter. now() returns the
        current NYC-local datetime and is injectable for tests."""
        self.search_tools = search_tools
        self.store = store
        self.interpreter = interpreter
        self.calendar_tools = calendar_tools
        self.now = now or (lambda: datetime.now(NY))
        self.model_calls = max(1, model_calls)

    def new_session(self):
        return Session()

    # -- turn handling -----------------------------------------------------

    def handle(self, session, text):
        text = (text or "").strip()
        if not text:
            return self._reply("Tell me what kind of civic or "
                               "community activity you're looking for.",
                               needs_clarification=True)
        trace = {"tool_calls": [], "model_calls": 0}
        try:
            response = self._dispatch(session, text, trace)
        except (InterpreterUnavailable, InterpretationError) as error:
            response = self._reply(str(error), trace=trace, error=True)
        session.history.append({"user": text, "assistant": response["message"]})
        del session.history[:-MAX_HISTORY * 2]
        return response

    def _dispatch(self, session, text, trace):
        pending = self._answer_pending_preference(session, text, trace)
        if pending is not None:
            return pending
        pending = self._answer_pending_calendar(session, text, trace)
        if pending is not None:
            return pending
        interp = self._interpret(session, text, trace)

        if interp["action"] == "preferences":
            return self._handle_preferences(session, text, interp, trace)
        if interp["action"] == "calendar":
            return self._handle_calendar(session, interp["calendar"], trace)
        if interp["action"] == "feedback":
            return self._handle_feedback(session, interp["feedback"], trace)

        if session.pending_relaxation and interp["relaxation"]:
            return self._handle_relaxation(session, interp, trace)
        session.pending_relaxation = None

        # Apply state updates before deciding the action so a clarification
        # still preserves any constraints the user just supplied.
        if interp["reset"]:
            session.filters, session.query, session.travel = {}, None, {}
            session.soft_preferences = []
            session.disabled_defaults = set()
        for name in interp["remove_filters"]:
            session.filters.pop(name, None)
            session.disabled_defaults.add(name)
        session.filters.update(interp["filter_updates"])
        for name in interp["filter_updates"]:
            session.disabled_defaults.discard(name)
        if interp["query"]:
            session.query = interp["query"]
        session.travel.update(interp["travel"])
        if interp["soft"]:
            if _soft_borough_from_texts(interp["soft"]):
                session.soft_preferences = [
                    item for item in session.soft_preferences
                    if not _soft_borough_from_texts([item])]
            session.soft_preferences.extend(
                s for s in interp["soft"] if s not in session.soft_preferences)

        if interp["action"] == "clarify":
            session.pending_clarification = {"question": interp["clarify"]}
            return self._reply(interp["clarify"], trace=trace,
                               needs_clarification=True)
        if interp["action"] == "message":
            session.pending_clarification = None
            return self._reply(interp["message"], trace=trace)
        return self._search(session, trace)

    # -- interpretation ----------------------------------------------------

    def _context(self, session, text):
        now = self.now()
        return {
            "now_nyc": now.isoformat(timespec="seconds"),
            "today": now.date().isoformat(),
            "weekday": now.strftime("%A"),
            "session": session.snapshot(),
            "preferences": self._preferences(),
            "history": session.history[-MAX_HISTORY:],
            "user": text,
        }

    def _interpret(self, session, text, trace):
        context = self._context(session, text)
        last_error = None
        for _ in range(self.model_calls):
            trace["model_calls"] += 1
            try:
                raw = self.interpreter(context)
            except InterpretationError:
                raise
            except Exception as error:
                raise InterpreterUnavailable(
                    "The language model is unavailable right now. "
                    "Please try again in a moment."
                ) from error
            try:
                interp = validate_interpretation(raw)
                if (interp["action"] == "search"
                        and not self._effective_query(session, interp)):
                    raise InterpretationError(
                        "action=search requires a query: copy the activity "
                        "or topic phrase from the user's message into the "
                        "query field")
            except InterpretationError as error:
                last_error = error
                trace.setdefault("validation_errors", []).append(
                    {"error": str(error), "raw": raw})
                context = dict(context, validation_error=str(error))
                continue
            trace["interpretation"] = {
                k: sorted(v) if isinstance(v, set) else v
                for k, v in interp.items()
                if v not in (None, {}, [], set(), False)}
            return interp
        raise InterpreterUnavailable(
            "I couldn't interpret that request in a way the search supports. "
            "Try rephrasing it, for example “park cleanups in Brooklyn "
            "this weekend”.") from last_error

    def _preferences(self):
        try:
            return self.store.get_preferences()
        except Exception:
            return {}

    def _effective_query(self, session, interp):
        """The topic a search would actually rank on after applying interp.

        Mirrors the state merge in _dispatch and the fallback in _effective:
        the interpretation's own query, the surviving session query, or the
        interest hint from approved preferences.
        """
        if interp["query"]:
            return interp["query"]
        if not interp["reset"] and session.query:
            return session.query
        _, _, interests = preference_defaults(self._preferences())
        return interests

    # -- search ------------------------------------------------------------

    def _effective(self, session):
        prefs = self._preferences()
        defaults, travel, interests = preference_defaults(prefs)
        filters = {key: value for key, value in defaults.items()
                   if key not in session.disabled_defaults}
        filters.update(session.filters)
        travel = {**travel, **session.travel}
        query = session.query or interests or ""

        # A saved flexible borough is passed as topical ranking context, not
        # as a hard filter. A borough mentioned for the current search wins
        # over the saved default, and any explicit hard borough suppresses it.
        saved_soft = None
        if prefs.get("borough_enforcement") != "only":
            raw = prefs.get("borough")
            if isinstance(raw, str):
                saved_soft = BOROUGHS.get(" ".join(raw.strip().casefold().split()))
        current_soft = _soft_borough_from_texts(session.soft_preferences)
        soft_borough = current_soft or saved_soft
        query_mentions_borough = any(
            name in query.casefold() for name in BOROUGHS)
        if (soft_borough and not filters.get("boroughs")
                and not query_mentions_borough):
            query = f"{query} in {soft_borough}" if query else ""
        return query, filters, travel

    def _search(self, session, trace):
        query, filters, travel = self._effective(session)
        if not query.strip():
            question = ("What kind of civic or community activity are you "
                        "interested in — for example park cleanups, community "
                        "board meetings, or food pantry volunteering?")
            session.pending_clarification = {"question": question}
            return self._reply(question, trace=trace,
                               needs_clarification=True)

        if filters.get("include_unknown_setting") and not filters.get("setting"):
            filters.pop("include_unknown_setting")
        if (filters.get("date_from") and filters.get("date_to")
                and filters["date_from"] > filters["date_to"]):
            return self._reply(
                "Your date range ended up inverted — what dates "
                "should I use instead?", trace=trace, needs_clarification=True)
        if (filters.get("start_time_from") and filters.get("start_time_to")
                and filters["start_time_from"] > filters["start_time_to"]):
            return self._reply(
                "Your start-time window ended up inverted — what "
                "times should I use instead?", trace=trace,
                needs_clarification=True)
        missing_travel = (filters.get("max_travel_minutes") is not None
                          and not (travel.get("origin") and travel.get("method")))
        if missing_travel:
            question = ("To apply a travel-time limit I need your starting "
                        "point and how you'd travel (car, public transit, "
                        "walk, or bike). Where would you leave from, and how?")
            session.pending_clarification = {"question": question}
            return self._reply(question, trace=trace,
                               needs_clarification=True)
        session.pending_clarification = None

        applied = {"query": query, "filters": json.loads(json.dumps(filters)),
                   "origin": travel.get("origin"), "method": travel.get("method"),
                   "soft_preferences": list(session.soft_preferences)}
        call = {"name": "search_events", "status": "ok"}
        trace["tool_calls"].append(call)
        try:
            result = self.search_tools.search_events(
                query, filters=dict(filters),
                origin=travel.get("origin"), method=travel.get("method"),
                limit=8,
            )
        except ValueError as error:
            call["status"] = "error"
            call["detail"] = "invalid_request"
            return self._reply(
                f"That search request was rejected ({error}). "
                "Your filters are unchanged — try rephrasing.",
                trace=trace, error=True, applied=applied)
        except Exception:
            call["status"] = "error"
            call["detail"] = "search_unavailable"
            return self._reply(
                "The event catalog could not be reached right now. "
                "Your filters are unchanged — please try again.",
                trace=trace, error=True, applied=applied)

        cards = [event_card(event) for event in result.get("events") or []]
        session.last_event_ids = [
            option["event_id"] for card in cards
            for option in (card["occurrences"] or [card])
        ]
        session.last_occurrences = flatten_occurrences(cards)
        offer = _relaxation_offer(filters, result)
        message = self._result_message(query, filters, result, offer)
        if offer:
            session.pending_relaxation = {"updates": offer["updates"],
                                          "question": offer["question"]}
        return self._reply(
            message, trace=trace, applied=applied, events=cards,
            diagnostics={
                "eligible_count": result.get("eligible_count"),
                "unverified_counts": result.get("unverified_counts") or {},
                "provider_errors": result.get("provider_errors") or [],
                "no_route_count": result.get("no_route_count") or 0,
                "provider_skipped_counts": result.get("provider_skipped_counts") or {},
            },
            relaxation={"question": offer["question"]} if offer else None,
        )


    # -- preferences -------------------------------------------------------

    def _explicit_preference_request(self, text):
        return bool(re.search(
            r"\b(?:remember|forget|clear|update|save|change|note|log|store|remove)\b|"
            r"\bkeep in mind\b|\bfor future searches\b|\bfrom now on\b|"
            r"\bas a default\b|\bby default\b|\bmy usual\b|"
            r"\bi(?:\s+would)?\s+(?:usually|normally|generally|typically)\b|"
            r"\bi tend to\b", text, re.I))

    def _handle_preferences(self, session, text, interp, trace):
        # The model can propose a preference action, but only explicit user
        # memory/settings wording permits a write. This also prevents copied
        # publisher instructions from becoming durable preferences.
        if not self._explicit_preference_request(text):
            return self._reply(
                "I won't save that as a persistent preference. "
                "If you want me to remember it, say “remember …” or use the "
                "preferences panel.", trace=trace, needs_clarification=True)
        updates = dict(interp["preference_updates"])
        lower = text.casefold()
        flexible_words = re.search(r"\b(?:prefer|preference|flexible|soft|ideally)\b", lower)
        strict_words = re.search(r"\b(?:only|strict(?:ly)?|hard|must be|requirement|required)\b", lower)
        if updates.get("borough") and "borough_enforcement" not in updates:
            if flexible_words and not strict_words:
                updates["borough_enforcement"] = "prefer"
            elif strict_words and not flexible_words:
                updates["borough_enforcement"] = "only"
        contradictory = ((flexible_words and updates.get("borough_enforcement") == "only")
                         or (strict_words and updates.get("borough_enforcement") == "prefer"))
        ambiguous = bool(updates.get("borough")) and (
            "borough_enforcement" not in updates or contradictory
            or bool(flexible_words and strict_words)
            or not (flexible_words or strict_words))
        if ambiguous:
            question = (f"Do you want {updates.get('borough', 'that borough')} as a "
                        "flexible preference, or as a strict borough-only requirement?")
            session.pending_preference = {
                "updates": updates, "clears": list(interp["preference_clears"]),
                "question": question,
            }
            session.pending_clarification = {"question": question}
            return self._reply(question, trace=trace,
                               needs_clarification=True)
        return self._save_preferences(
            updates, interp["preference_clears"], trace, additive_interests=(
                "instead" not in lower and "replace" not in lower))

    def _save_preferences(self, updates, clears, trace, *, additive_interests=True):
        updates = dict(updates)
        clears = set(clears)
        for key in clears:
            updates.pop(key, None)
        try:
            current = self.store.get_preferences()
            if additive_interests and "interests" in updates:
                existing = current.get("interests") if isinstance(current.get("interests"), list) else []
                updates["interests"] = list(dict.fromkeys(
                    [item for item in existing if isinstance(item, str)] + updates["interests"]))
            changes = dict(updates)
            changes.update({key: None for key in clears})
            saved = self.store.update_preferences(changes)
        except (ValueError, TypeError) as error:
            return self._reply(f"I couldn't save that preference: {error}",
                               trace=trace, error=True)
        parts = []
        if updates:
            parts.append("saved " + ", ".join(
                f"{key}={updates[key]!r}" for key in sorted(updates)))
        if clears:
            parts.append("removed " + ", ".join(sorted(clears)))
        message = "Preference update complete: " + "; ".join(parts) + "."
        if updates.get("borough") and updates.get("borough_enforcement") != "only":
            message += (" The borough is flexible, not a hard borough-only "
                        "restriction.")
        return self._reply(message, trace=trace, preferences=saved)

    def _answer_pending_preference(self, session, text, trace):
        pending = session.pending_preference
        if pending is None:
            return None
        lower = " ".join(text.casefold().split())
        if re.fullmatch(r"(?:cancel|never mind|stop)[.!]?", lower):
            session.pending_preference = None
            return self._reply("Cancelled. No preference was saved.", trace=trace)
        flexible = bool(re.search(
            r"\b(?:flexible|soft|prefer|preferred|preference)\b", lower)
            or re.search(
                r"\b(?:more of a|just a|only a|lean(?:ing)? toward(?:s)?)\s+"
                r"(?:a\s+)?(?:soft\s+|flexible\s+)?preference\b", lower))
        strict_direct = bool(re.search(
            r"\b(?:strict(?:ly)?|hard|required|requirement|must|"
            r"non[-\s]?negotiable|deal\s*breaker)\b", lower))
        only_bare = lower.strip(" .!") in {
            "only", "yes only", "yeah only", "please only", "only please",
            "make it only", "keep it only", "use only",
        }
        borough = (pending.get("updates") or {}).get("borough", "")
        only_context = bool(
            re.search(r"\bonly\b", lower)
            and (borough and borough.casefold() in lower
                 or re.search(r"\b(?:borough|it|that|this|restrict|limit)\b", lower)))
        strict = strict_direct or only_bare or only_context
        negated_strict = bool(re.search(
            r"\bnot\s+(?:too\s+|really\s+)?(?:strict(?:ly)?|"
            r"a\s+(?:hard\s+)?requirement|required)\b", lower))
        if negated_strict:
            flexible = True
            strict = False
        if re.search(r"\b(?:only|just)\s+(?:a\s+)?(?:soft\s+|flexible\s+)?preference\b", lower):
            strict = strict_direct
        if (strict_direct and not negated_strict
                and not re.search(r"\b(?:flexible|soft|prefer|preferred)\b", lower)):
            flexible = False
        if flexible and strict:
            return self._reply(
                "I still need one choice: flexible preference or strict "
                "borough-only requirement?", trace=trace, needs_clarification=True)
        if not (flexible or strict):
            return None
        updates = dict(pending.get("updates") or {})
        updates["borough_enforcement"] = "prefer" if flexible else "only"
        session.pending_preference = None
        return self._save_preferences(
            updates, pending.get("clears") or [], trace)


    # -- explicit event feedback -------------------------------------------

    def _handle_feedback(self, session, feedback, trace):
        if not session.last_occurrences:
            return self._reply(
                "Search first and choose a visible occurrence before "
                "leaving feedback; I won't infer feedback from silence.",
                trace=trace, needs_clarification=True)
        occurrence, matches = self._resolve_occurrence(session, feedback)
        if occurrence is None:
            if matches:
                session.pending_calendar = {
                    "state": "choose_event", "kind": "feedback", "calendar": feedback,
                    "candidate_ids": [item["event_id"] for item in matches],
                }
                choices = "; ".join(self._occurrence_label(item) for item in matches[:5])
                return self._reply(
                    "Which exact occurrence should that feedback apply "
                    "to? Reply with its title, day, time, or position in the "
                    f"list. Options: {choices}",
                    trace=trace, needs_clarification=True)
            return self._reply(
                "I couldn't match that feedback to an occurrence in "
                "the current results. Use a visible title, day/time, or list position.",
                trace=trace, needs_clarification=True)
        event_id = occurrence["event_id"]
        try:
            # A chat command is one deliberate action. Automatic network retries
            # are not part of chat; button clicks supply and reuse their own IDs.
            self.store.set_event_feedback(
                event_id, feedback["reaction"],
                action_id=("chat-" + uuid.uuid4().hex)
                if feedback["reaction"] == "dismiss" else None)
        except ValueError as error:
            return self._reply(f"I couldn't save that feedback: {error}",
                               trace=trace, error=True)
        label = "Liked" if feedback["reaction"] == "like" else "Dismissed"
        title = occurrence.get("title") or "that event"
        return self._reply(
            f"{label} “{title}”. "
            + ("Future rankings apply the existing dismissal penalty."
               if feedback["reaction"] == "dismiss" else
               "The like is stored; likes do not currently change ranking."),
            trace=trace,
            feedback={"event_id": event_id, "reaction": feedback["reaction"]})

    # -- conversational calendar proposals ---------------------------------

    def _handle_calendar(self, session, calendar, trace):
        if self.calendar_tools is None:
            return self._reply(
                "Calendar proposals are not configured in this run.",
                trace=trace, error=True)
        operation = calendar["operation"]
        if operation == "add_event":
            return self._propose_event_add(session, calendar, trace)
        if operation == "add_busy":
            return self._propose_busy(session, calendar, trace)
        if operation == "edit":
            return self._propose_entry_edit(session, calendar, trace)
        return self._propose_entry_remove(session, calendar, trace)

    def _answer_pending_calendar(self, session, text, trace):
        lower = " ".join(text.casefold().split())
        pending = session.pending_calendar
        if re.fullmatch(r"(?:cancel|never mind|stop)[.!]?", lower) and (pending or session.pending_preview):
            preview = session.pending_preview or {}
            if preview.get("preview_id") and self.calendar_tools is not None:
                self.calendar_tools.cancel_calendar_preview(preview["preview_id"])
            session.pending_calendar = None
            session.pending_preview = None
            return self._reply("Cancelled. Your calendar is unchanged.",
                               trace=trace)
        if pending is None:
            if (session.pending_preview and not session.pending_relaxation
                    and re.fullmatch(r"(?:yes|yeah|yep|ok(?:ay)?|sure|confirm)[.!]?", lower)):
                return self._reply(
                    "A chat message cannot approve a calendar change. "
                    "Use the Confirm button in the exact preview panel, or Cancel.",
                    trace=trace, needs_clarification=True)
            return None

        state = pending.get("state")
        if state == "choose_event":
            allowed = set(pending.get("candidate_ids") or [])
            pool = [item for item in session.last_occurrences
                    if item.get("event_id") in allowed]
            occurrence, _matches = self._resolve_occurrence(
                session, {"target": text}, candidates=pool)
            if occurrence is None:
                return None
            session.pending_calendar = None
            calendar = dict(pending.get("calendar") or {})
            calendar["event_id"] = occurrence["event_id"]
            calendar.pop("target", None)
            if pending.get("kind") == "feedback":
                return self._handle_feedback(session, calendar, trace)
            return self._propose_event_add(session, calendar, trace)

        if state == "choose_entry":
            allowed = set(pending.get("candidate_ids") or [])
            pool = [entry for entry in self.store.list_calendar_entries()
                    if entry.get("entry_id") in allowed]
            entry, _matches = self._resolve_entry({"target": text}, entries=pool)
            if entry is None:
                return None
            session.pending_calendar = None
            calendar = dict(pending.get("calendar") or {})
            calendar["entry_id"] = entry["entry_id"]
            calendar.pop("target", None)
            if calendar.get("operation") == "remove":
                return self._propose_entry_remove(session, calendar, trace)
            return self._propose_entry_edit(session, calendar, trace)

        if state == "need_end_time":
            fields = dict(pending.get("fields") or {})
            try:
                start = datetime.fromisoformat(fields["starts_at"])
            except (KeyError, ValueError):
                session.pending_calendar = None
                return self._reply("That proposal became invalid. Please start again.",
                                   trace=trace, error=True)
            end = self._end_time_answer(text, start)
            if end is None:
                if re.search(r"\d|noon|midnight", text, re.I):
                    return self._reply(
                        "I couldn't use that as a concrete end time. "
                        "Reply with a valid time such as “5 pm” or “17:30”, "
                        "a duration such as “2 hours”, or say cancel.",
                        trace=trace, needs_clarification=True)
                return None
            if end <= start:
                return self._reply(
                    "That end time is not after the start. Give me a "
                    "concrete later end time, for example “5 pm”.",
                    trace=trace, needs_clarification=True)
            session.pending_calendar = None
            fields["ends_at"] = end.isoformat()
            return self._preview(session, trace, pending.get("action", "add"), **fields)
        return None

    def _end_time_answer(self, text, start):
        lower = " ".join(text.casefold().replace(".", "").split())
        duration = re.fullmatch(r"(?:for\s+)?(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|minutes?|mins?|m)[.!]?", lower)
        if duration:
            amount = float(duration.group(1))
            unit = duration.group(2)
            delta = (timedelta(hours=amount) if unit.startswith("h")
                     else timedelta(minutes=amount))
            return start + delta
        clock24 = re.fullmatch(r"(?:at\s+)?([01]?\d|2[0-3]):([0-5]\d)[.!]?", lower)
        if clock24:
            return start.replace(hour=int(clock24.group(1)), minute=int(clock24.group(2)),
                                 second=0, microsecond=0)
        match = re.search(r"\b(?:at\s+)?(\d{1,2}(?::\d{2})?\s*(?:am|pm)|noon|midnight)\b[.!]?", lower)
        if not match:
            return None
        value = match.group(1).replace(" ", "")
        if value == "noon":
            hour, minute = 12, 0
        elif value == "midnight":
            hour, minute = 0, 0
        else:
            clock = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?(am|pm)", value)
            if not clock:
                return None
            hour, minute = int(clock.group(1)), int(clock.group(2) or 0)
            if minute > 59 or not 1 <= hour <= 12:
                return None
            if clock.group(3) == "pm" and hour != 12:
                hour += 12
            if clock.group(3) == "am" and hour == 12:
                hour = 0
        return start.replace(hour=hour, minute=minute, second=0, microsecond=0)

    def _local_interval(self, day, start_time, end_time, zone):
        try:
            start = datetime.combine(date.fromisoformat(day), time.fromisoformat(start_time), tzinfo=zone)
            end = datetime.combine(date.fromisoformat(day), time.fromisoformat(end_time), tzinfo=zone)
        except (TypeError, ValueError) as error:
            raise ValueError("calendar dates and times must be valid") from error
        if end <= start:
            raise ValueError("the end time must be after the start time")
        return start.isoformat(), end.isoformat()

    def _preview(self, session, trace, action, *, entry_id=None,
                 conflict_interval=None, **fields):
        conflict = None
        starts_at, ends_at = conflict_interval or (fields.get("starts_at"), fields.get("ends_at"))
        if action != "remove" and starts_at and ends_at:
            call = {"name": "check_calendar_conflict", "status": "ok"}
            trace["tool_calls"].append(call)
            try:
                conflict = self.calendar_tools.check_calendar_conflict(
                    starts_at, ends_at, exclude_entry_id=entry_id if action == "edit" else None,
                )["has_conflict"]
            except Exception:
                call["status"] = "error"
                conflict = None
        call = {"name": "preview_calendar_edit", "status": "ok"}
        trace["tool_calls"].append(call)
        try:
            proposal = self.calendar_tools.preview_calendar_edit(
                action, entry_id=entry_id, **fields)
        except (ValueError, PermissionError) as error:
            call["status"] = "error"
            return self._reply(f"I couldn't prepare that calendar change: {error}",
                               trace=trace, error=True)
        preview_id = proposal["preview_id"]
        old_preview = (session.pending_preview or {}).get("preview_id")
        if old_preview and old_preview != preview_id:
            self.calendar_tools.cancel_calendar_preview(old_preview)
        session.pending_preview = {"preview_id": preview_id, "action": action}
        if conflict is True:
            warning = " Warning: this overlaps an existing calendar entry."
        elif conflict is None and action != "remove":
            warning = " I could not verify calendar availability; I am not treating it as free."
        else:
            warning = ""
        message = ("I prepared an exact calendar-change preview. Review it in "
                   "the preview panel, then use Confirm or Cancel there. "
                   "Typing “yes” in chat will not change your calendar." + warning)
        return self._reply(
            message, trace=trace,
            proposal={"status": "approval_required", "preview_id": preview_id,
                      "action": action, "conflict": conflict},
        )

    def _occurrence_label(self, occurrence):
        when = occurrence.get("start_date") or "date unknown"
        if occurrence.get("start_time"):
            when += " " + occurrence["start_time"]
        title = occurrence.get("title") or "Untitled"
        location = occurrence.get("display_location")
        suffix = f" — {location}" if location and location != "Location not published" else ""
        return f"“{title}” — {when}{suffix}"

    def _occurrence_reference_score(self, target, occurrence):
        """Score a natural-language occurrence reference against public fields."""
        parts = _reference_parts(target)
        if not parts:
            return 0.0
        text = " ".join(str(occurrence.get(key) or "") for key in (
            "title", "display_location", "organizer", "event_type", "borough"))
        candidate_tokens = set(_stemmed_tokens(text))
        wanted = set(parts)
        overlap = wanted & candidate_tokens
        score = len(overlap) / len(wanted)

        compact_target = _compact_reference(parts)
        compact_text = re.sub(r"[^a-z0-9]", "", text.casefold())
        if compact_target and compact_target in compact_text:
            score = max(score, 1.1)
        title = occurrence.get("title") or ""
        title_phrase = " ".join(_stemmed_tokens(title))
        target_phrase = " ".join(parts)
        if title_phrase and target_phrase and (
                target_phrase in title_phrase or title_phrase in target_phrase):
            score = max(score, 1.05)
        if title_phrase and target_phrase:
            similarity = SequenceMatcher(None, target_phrase, title_phrase).ratio()
            if similarity >= 0.78:
                score = max(score, 0.70 + similarity / 4)
        return score

    def _reference_match(self, target, candidates, describe):
        """Resolve title/location words shared by event and entry references.

        Returns (item, matches) when scoring reaches a conclusion, or
        (None, None) so the caller can apply its generic-reference fallback.
        """
        scored = []
        if target:
            for item in candidates:
                score = self._occurrence_reference_score(target, describe(item))
                if score >= 0.60:
                    scored.append((score, item))
        if scored:
            best_score = max(score for score, _item in scored)
            best = [item for score, item in scored if best_score - score < 0.001]
            if len(best) == 1:
                return best[0], best
            return None, best
        if target and candidates and _reference_parts(target):
            return None, []
        return None, None

    def _resolve_occurrence(self, session, calendar, *, candidates=None):
        candidates = list(session.last_occurrences if candidates is None else candidates)
        target = (calendar.get("target") or "").strip()
        lower = " ".join(target.casefold().replace(".", "").split())

        explicit = _explicit_id_resolution(
            candidates, target, calendar.get("event_id"),
            _explicit_event_number, "event_id")
        if explicit is not None:
            return explicit

        filtered, generic = _filter_reference_times(
            candidates, lower,
            weekday=lambda item: (date.fromisoformat(item["start_date"]).weekday()
                                  if item.get("start_date") else None),
            day=lambda item: item.get("start_date"),
            start_time=lambda item: item.get("start_time"),
        )

        positioned = _position_resolution(filtered, lower)
        if positioned is not None:
            return positioned

        selected, reference_matches = self._reference_match(
            target, filtered, lambda item: item)
        if reference_matches is not None:
            return selected, reference_matches

        if generic and len(candidates) == 1:
            return candidates[0], candidates
        return (filtered[0] if len(filtered) == 1 else None), filtered

    def _propose_event_add(self, session, calendar, trace):
        if not session.last_occurrences:
            return self._reply(
                "Search first and choose a specific shift; I don't "
                "have a verified event occurrence to add yet.",
                trace=trace, needs_clarification=True)
        occurrence, matches = self._resolve_occurrence(session, calendar)
        if occurrence is None:
            if matches:
                session.pending_calendar = {
                    "state": "choose_event", "calendar": calendar,
                    "candidate_ids": [item["event_id"] for item in matches],
                }
                choices = "; ".join(self._occurrence_label(item) for item in matches[:5])
                return self._reply(
                    "Which exact shift should I use? Reply with its "
                    "title, day, time, or position in the list. Options: "
                    f"{choices}",
                    trace=trace, needs_clarification=True)
            return self._reply(
                "I couldn't match that to a shift in the current "
                "results. Use a visible title, day/time, or list position, or search again.",
                trace=trace, needs_clarification=True)

        if not occurrence.get("start_date") or not occurrence.get("start_time"):
            return self._reply(
                "That shift does not publish a usable start date/time. "
                "I won't invent one; check the publisher link or choose another shift.",
                trace=trace, needs_clarification=True)
        source_urls = occurrence.get("source_urls") or []
        if not source_urls:
            return self._reply(
                "That shift has no verified publisher link in the "
                "current results, so I won't prepare a calendar entry for it.",
                trace=trace, needs_clarification=True)
        try:
            zone = ZoneInfo(occurrence.get("timezone") or "America/New_York")
            start = datetime.combine(
                date.fromisoformat(occurrence["start_date"]),
                time.fromisoformat(occurrence["start_time"]), tzinfo=zone)
        except ValueError as error:
            return self._reply(f"I couldn't validate that shift time: {error}",
                               trace=trace, error=True)
        location = occurrence.get("display_location")
        if location == "Location not published":
            location = None
        fields = {
            "title": occurrence.get("title") or "Civic event",
            "location": location,
            "starts_at": start.isoformat(),
            "event_id": occurrence["event_id"],
            "source_url": source_urls[0],
        }
        def ask_for_end_time(message):
            session.pending_calendar = {
                "state": "need_end_time", "action": "add", "fields": fields,
            }
            return self._reply(message, trace=trace,
                               needs_clarification=True)

        if not occurrence.get("end_time"):
            return ask_for_end_time(
                "That shift doesn't publish an end time. What concrete "
                "end time should I use (for example “5 pm”), or say cancel?")
        end_day = occurrence.get("end_date") or occurrence["start_date"]
        try:
            end = datetime.combine(
                date.fromisoformat(end_day),
                time.fromisoformat(occurrence["end_time"]), tzinfo=zone)
        except ValueError:
            return ask_for_end_time(
                "That shift's published end time is invalid or missing. "
                "What concrete end time should I use?")
        if end <= start:
            return ask_for_end_time(
                "That shift's published end time is not after its start. "
                "What concrete end time should I use instead?")
        fields["ends_at"] = end.isoformat()
        return self._preview(session, trace, "add", **fields)

    def _propose_busy(self, session, calendar, trace):
        missing = [name for name in ("date", "start_time", "end_time") if not calendar.get(name)]
        if missing:
            return self._reply(
                "To block time I need the date plus a concrete start "
                "and end time, for example “block tomorrow from 2 to 4 pm”.",
                trace=trace, needs_clarification=True)
        try:
            starts_at, ends_at = self._local_interval(
                calendar["date"], calendar["start_time"], calendar["end_time"], NY)
        except ValueError as error:
            return self._reply(str(error), trace=trace,
                               needs_clarification=True)
        fields = {
            "title": calendar.get("title") or "Busy",
            "location": calendar.get("location"),
            "starts_at": starts_at,
            "ends_at": ends_at,
        }
        return self._preview(session, trace, "add", **fields)

    def _resolve_entry(self, calendar, *, entries=None):
        entries = list(self.store.list_calendar_entries() if entries is None else entries)
        target = (calendar.get("target") or "").strip()
        lower = " ".join(target.casefold().replace(".", "").split())
        explicit = _explicit_id_resolution(
            entries, target, calendar.get("entry_id"),
            _explicit_entry_number, "entry_id")
        if explicit is not None:
            return explicit

        def local_start(entry):
            try:
                return datetime.fromisoformat(entry["starts_at"]).astimezone(NY)
            except (KeyError, TypeError, ValueError):
                return None

        def entry_weekday(entry):
            start = local_start(entry)
            return start.weekday() if start else None

        def entry_day(entry):
            start = local_start(entry)
            return start.date().isoformat() if start else None

        def entry_time(entry):
            start = local_start(entry)
            return start.strftime("%H:%M") if start else ""

        filtered, _generic = _filter_reference_times(
            entries, lower,
            weekday=entry_weekday,
            day=entry_day,
            start_time=entry_time,
        )

        positioned = _position_resolution(filtered, lower)
        if positioned is not None:
            return positioned

        selected, reference_matches = self._reference_match(
            target, filtered,
            lambda entry: {"title": entry.get("title"),
                           "display_location": entry.get("location")})
        if reference_matches is not None:
            return selected, reference_matches
        if len(entries) == 1:
            return entries[0], entries
        return (filtered[0] if len(filtered) == 1 else None), filtered

    def _resolve_entry_or_ask(self, session, calendar, trace):
        entry, matches = self._resolve_entry(calendar)
        if entry is not None:
            return entry, None
        if matches:
            session.pending_calendar = {
                "state": "choose_entry", "calendar": calendar,
                "candidate_ids": [item["entry_id"] for item in matches],
            }
            # Don't echo private titles/times back into model-visible history.
            # The local trusted calendar panel is the place to inspect them.
            count = len(matches)
            return None, self._reply(
                "That matches multiple saved calendar entries. Reply "
                "with the title, day/time, or chronological position you mean "
                f"({count} matches).",
                trace=trace, needs_clarification=True)
        return None, self._reply(
            "I couldn't match that to a saved calendar entry. Use "
            "its title, day/time, or chronological position.",
            trace=trace, needs_clarification=True)

    def _propose_entry_edit(self, session, calendar, trace):
        entry, response = self._resolve_entry_or_ask(session, calendar, trace)
        if response is not None:
            return response
        changes = dict(calendar.get("changes") or {})
        if not changes:
            return self._reply(
                "What should change about that calendar entry — its "
                "title, location, date, start time, or end time?",
                trace=trace, needs_clarification=True)
        fields = {}
        for key in ("title", "location"):
            if key in changes:
                fields[key] = changes[key]
        if {"date", "start_time", "end_time"} & set(changes):
            old_start = datetime.fromisoformat(entry["starts_at"]).astimezone(NY)
            old_end = datetime.fromisoformat(entry["ends_at"]).astimezone(NY)
            duration = old_end - old_start
            day = date.fromisoformat(changes.get("date") or old_start.date().isoformat())
            start_clock = time.fromisoformat(changes.get("start_time") or old_start.strftime("%H:%M"))
            start = datetime.combine(day, start_clock, tzinfo=NY)
            if changes.get("end_time"):
                end = datetime.combine(day, time.fromisoformat(changes["end_time"]), tzinfo=NY)
            else:
                # “Move” preserves the existing duration; the exact computed end
                # is still shown in the trusted preview before anything commits.
                end = start + duration
            if end <= start:
                return self._reply(
                    "That edit would make the end time no later than "
                    "the start. Give me a concrete end time too.",
                    trace=trace, needs_clarification=True)
            fields["starts_at"] = start.isoformat()
            fields["ends_at"] = end.isoformat()
        conflict_interval = None
        if not {"starts_at", "ends_at"} & set(fields):
            conflict_interval = (entry["starts_at"], entry["ends_at"])
        return self._preview(session, trace, "edit", entry_id=entry["entry_id"],
                             conflict_interval=conflict_interval, **fields)

    def _propose_entry_remove(self, session, calendar, trace):
        entry, response = self._resolve_entry_or_ask(session, calendar, trace)
        if response is not None:
            return response
        return self._preview(session, trace, "remove", entry_id=entry["entry_id"])

    def propose_event_occurrence(self, session, event_id):
        """Trusted UI shortcut: propose adding one already-displayed shift."""
        trace = {"tool_calls": [], "model_calls": 0}
        return self._propose_event_add(
            session, {"operation": "add_event", "event_id": event_id}, trace)

    def _handle_relaxation(self, session, interp, trace):
        pending = session.pending_relaxation
        session.pending_relaxation = None
        if interp["relaxation"] == "decline":
            return self._reply(
                "No problem — I'll keep your original requirements.",
                trace=trace)
        # Only the exact updates proposed earlier are applied.
        for name, value in pending["updates"].items():
            if value is None:
                session.filters.pop(name, None)
            else:
                session.filters[name] = value
        return self._search(session, trace)

    # -- messaging ---------------------------------------------------------

    def _result_message(self, query, filters, result, offer):
        events = result.get("events") or []
        scope = _filters_text(filters)
        where = f" {scope}" if scope else ""
        if events:
            message = (f"I found {len(events)} matching "
                       f"opportunit{'y' if len(events) == 1 else 'ies'} "
                       f"for “{query}”{where}.")
        else:
            message = (f"I couldn't find qualifying options for “{query}”"
                       f"{where} in this search.")
        notes = _diagnostic_notes(result)
        if notes:
            message += " Note: " + "; ".join(notes) + "."
        if not events and not notes:
            message += (" That doesn't mean nothing matching exists in NYC — "
                        "the catalog and checks are bounded.")
        if offer:
            message += " " + offer["question"]
        elif not events:
            message += (" Want me to relax one of your requirements "
                        "(date, borough, attendance, travel, or setting)?")
        return message

    @staticmethod
    def _reply(message, *, trace=None, needs_clarification=False,
               applied=None, events=None, diagnostics=None, relaxation=None,
               proposal=None, preferences=None, feedback=None, error=False):
        return {
            "message": message,
            "needs_clarification": needs_clarification,
            "applied": applied,
            "events": events or [],
            "diagnostics": diagnostics,
            "relaxation": relaxation,
            "proposal": proposal,
            "preferences": preferences,
            "feedback": feedback,
            "error": error,
            "trace": trace or {"tool_calls": [], "model_calls": 0},
        }
