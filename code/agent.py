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

import concurrent.futures
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from difflib import SequenceMatcher
import json
import os
import re
import sqlite3
import time as time_module
import uuid
from math import isfinite
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from event_retrieval import BROWSE_ALL_QUERY, NY, EventFilters, ProviderError
from style_policy import (CHAT_APPROVAL_MESSAGE, NEVER_MIND_MESSAGE,
                          START_OVER_MESSAGE, clean_reply_text,
                          is_tone_override_request)
from tools import event_location, get_travel_time, get_weather_forecast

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
    "occurrence", "occurrences", "there", "like", "liked", "love", "loved",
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
                or re.search(rf"\b{word}\s+(?:event|shift|(?:calendar\s+)?entry|option|result|one|row|occurrence|listed|shown)\b", lower)
                or re.search(rf"\b{word}(?:\s+one)?\s+(?:in|from)\s+the\s+(?:list|results)\b", lower)):
            return position
    suffixed = (re.search(
        r"\b(\d{1,2})(?:st|nd|rd|th)\s+(?:event|shift|(?:calendar\s+)?entry|option|result|one|row|occurrence|listed|shown)\b", lower)
        or re.search(
            r"\b(\d{1,2})(?:st|nd|rd|th)(?:\s+one)?\s+(?:in|from)\s+the\s+(?:list|results)\b", lower))
    bare_suffixed = re.fullmatch(r"(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)(?:\s+one)?!?", lower)
    if suffixed or bare_suffixed:
        return int((suffixed or bare_suffixed).group(1))
    cardinal = re.search(r"\b(?:event|shift|(?:calendar\s+)?entry|option|result|row|occurrence)\s+(?!#\s*)(\d{1,2})\b", lower)
    if cardinal:
        return int(cardinal.group(1))
    bare = re.fullmatch(r"(?:the\s+)?(\d{1,2})(?:\s+one)?!?", lower)
    if bare:
        return int(bare.group(1))
    return None


def _event_position_reference(text):
    """Return a displayed event-card position for explicitly event/card ordinals.

    This is deliberately separate from shift/row ordinals: "second event" must
    not silently become the second occurrence row inside the first recurring
    event card.
    """
    lower = " ".join(text.casefold().replace(".", "").split())
    for word, position in ORDINAL_POSITIONS.items():
        if re.search(rf"\b{word}\s+(?:event|result|listing|card)\b", lower):
            return position
    suffixed = re.search(
        r"\b(\d{1,2})(?:st|nd|rd|th)\s+(?:event|result|listing|card)\b", lower)
    if suffixed:
        return int(suffixed.group(1))
    cardinal = re.search(r"\b(?:event|result|listing|card)\s+(?!#\s*)(\d{1,2})\b", lower)
    return int(cardinal.group(1)) if cardinal else None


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
    # During an ambiguity answer the candidate pool is narrowed, but the user
    # still means the row number visible in the original results. Prefer the
    # stable display metadata over the narrowed pool's list position.
    indexed = [item for item in candidates
               if item.get("display_occurrence_index") == position]
    if len(indexed) == 1:
        return indexed[0], indexed
    if any(item.get("display_occurrence_index") is not None for item in candidates):
        return None, []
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


def _plain_lower(text):
    return " ".join((text or "").casefold().split())


def _explicit_citywide_request(text):
    """True when the user explicitly removes borough narrowing."""
    lower = _plain_lower(text)
    pattern = re.compile(
        r"\b(?:(?:all|across|throughout)(?:\s+all)?(?:\s+the)?(?:\s+five)?\s+boroughs|"
        r"citywide|anywhere\s+in\s+(?:nyc|new york(?:\s+city)?)|"
        r"all\s+over\s+(?:nyc|new york(?:\s+city)?))\b")
    for match in pattern.finditer(lower):
        prefix = lower[:match.start()]
        if not re.search(r"\b(?:not|except|excluding|rather than|instead of)(?:\s+in)?\s*$", prefix):
            return True
    return False


def _mentions_borough(text):
    lower = _plain_lower(text)
    return any(re.search(rf"\b{re.escape(name)}\b", lower) for name in BOROUGHS)


def _explicit_borough_requirements(text):
    """Extract boroughs constrained by explicit in/within wording.

    This deterministic guard is intentionally narrower than the interpreter:
    preference wording such as "prefer Brooklyn" remains soft, while a direct
    "events in the Bronx" constraint must never be dropped by the model.
    """
    lower = _plain_lower(text)
    if _explicit_citywide_request(lower):
        return []
    found = []
    for key, borough in BOROUGHS.items():
        for match in re.finditer(
                rf"\b(?:in|within)\s+{re.escape(key)}\b", lower):
            prefix = lower[:match.start()]
            if re.search(r"\b(?:prefer|preferring|ideally|if possible)\b[^.!?;]*$", prefix):
                continue
            if re.search(r"\b(?:not|except)\s*$", prefix):
                continue
            if borough not in found:
                found.append(borough)
    return found


def _borough_exclusions(text):
    """Extract explicit borough exclusions using except/not wording."""
    lower = _plain_lower(text)
    excluded = []
    for key, borough in BOROUGHS.items():
        if re.search(
                rf"\b(?:except|excluding|other than|but not|not)\s+"
                rf"(?:in\s+|within\s+)?(?:the\s+)?{re.escape(key)}\b", lower):
            excluded.append(borough)
    return excluded


def _corrected_borough_fragment(text):
    """Extract an unambiguous bare borough correction fragment."""
    lower = _plain_lower(text).strip(" .!?")
    lower = re.sub(r"^(?:actually|nah|no)[,\s]+", "", lower)
    lower = re.sub(r"\s+instead$", "", lower)
    for key, borough in BOROUGHS.items():
        if lower == key or lower == f"the {key}":
            return borough
    match = re.fullmatch(
        r"([a-z ]+?)(?:\s+instead)?\s*(?:,|\s+but)?\s+not\s+([a-z ]+)", lower)
    if match:
        positive = BOROUGHS.get(match.group(1).strip())
        negative = BOROUGHS.get(match.group(2).strip())
        if positive and negative and positive != negative:
            return positive
    return None


def _informational_calendar_question(text):
    lower = _plain_lower(text)
    return bool(
        re.match(r"^(?:what|how|why)\b", lower)
        and re.search(r"\b(?:removed?|deleted?|edited?|moved?|changed?|added?)\b", lower)
        and re.search(r"\b(?:calendar|entry|event|this|that)\b", lower)
        and text.rstrip().endswith("?"))


def _start_over_request(text):
    return _plain_lower(text).strip(" .!") in {
        "start over", "restart", "reset", "reset search", "start fresh",
        "new search", "clear this", "clear search",
    }


_BROWSE_TOPIC_WORDS = re.compile(
    r"\b(?:clean|volunteer|park|meetings?|board|hearing|town hall|workshop|"
    r"tutor|pantry|food|garden|plant|protest|rally|civic|orient|train|"
    r"senior|mutual aid|library|river|trail|beach|steward|voter|registration|"
    r"campaign(?:ing)?)\b")


def _generic_browse_request(text):
    """True for broad requests such as "events in the Bronx next week".

    Filter and question words are removed; if only generic browse nouns remain,
    the catalog's civic/community scope itself is the topic. Specific wording
    such as "voter registration events" is topical and returns False.
    """
    lower = _plain_lower(text)
    if not re.search(
            r"\b(?:events?|opportunit(?:y|ies)|activities|things to do)\b|"
            r"\b(?:anything|something)\s+(?:happening|going on)\b", lower):
        return False
    if _BROWSE_TOPIC_WORDS.search(lower):
        return False
    remainder = lower
    removals = (
        r"\b(?:please\s+)?(?:show me|show|find|look for|search for|list|see)\b",
        r"\b(?:what|what's|whats|are|is|there|happening|available|going on)\b",
        r"\b(?:any|all|some|anything|something)\b",
        r"\b(?:events?|opportunit(?:y|ies)|activities|things to do)\b",
        r"\b(?:in|within|around)\s+(?:the\s+)?(?:bronx|brooklyn|manhattan|queens|staten island)\b",
        r"\b(?:(?:all|across|throughout)(?:\s+all)?(?:\s+the)?(?:\s+five)?\s+boroughs|citywide)\b",
        r"\b(?:next|this)\s+(?:week|month|weekend)\b",
        r"\b(?:today|tomorrow|tonight|morning|afternoon|evening)\b",
        r"\b(?:indoors?|outdoors?|online|virtual|remote|in person|only)\b",
        r"\b(?:on\s+)?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
    )
    for pattern in removals:
        remainder = re.sub(pattern, " ", remainder)
    remainder = re.sub(r"[^a-z0-9]+", " ", remainder)
    return not remainder.strip()


class InterpretationError(ValueError):
    """The model output failed structural or semantic validation."""


class InterpreterUnavailable(RuntimeError):
    """The configured interpreter could not produce a response."""


class ToolTimeout(RuntimeError):
    """A bounded backend/tool wait elapsed before a result was available."""


@dataclass
class Session:
    """Conversation state for one demo user session."""

    query: str | None = None
    filters: dict = field(default_factory=dict)  # JSON-friendly hard filters
    travel: dict = field(default_factory=dict)   # {"origin": str, "method": str}
    soft_preferences: list = field(default_factory=list)
    citywide: bool = False  # explicit current-search scope; suppresses saved soft borough bias
    disabled_defaults: set = field(default_factory=set)  # session-only removals overriding saved defaults
    pending_clarification: dict | None = None
    pending_relaxation: dict | None = None
    last_event_ids: list = field(default_factory=list)
    last_occurrences: list = field(default_factory=list)  # flattened public shift data
    selected_occurrence_id: int | None = None  # exact row most recently chosen in conversation/UI
    pending_calendar: dict | None = None   # unresolved proposal state; no private details in snapshot
    pending_preview: dict | None = None    # preview_id/action only; never an approval token
    pending_preference: dict | None = None # ambiguous persistent update awaiting prefer/only clarification
    pending_travel_weather: dict | None = None  # unresolved standalone lookup; no provider payloads
    history: list = field(default_factory=list)  # [{"user":..., "assistant":...}]
    turn_index: int = 0
    filter_provenance: dict = field(default_factory=dict)  # filter -> {source, turn}

    def snapshot(self):
        """State shared with the interpreter. Contains no publisher content."""
        return {
            "query": self.query,
            "filters": self.filters,
            "travel": self.travel,
            "soft_preferences": self.soft_preferences,
            "citywide": self.citywide,
            "disabled_defaults": sorted(self.disabled_defaults),
            "filter_provenance": self.filter_provenance,
            "pending_clarification": self.pending_clarification,
            "pending_relaxation": self.pending_relaxation,
            "last_event_count": len(self.last_event_ids),
            "pending_calendar_state": (
                self.pending_calendar.get("state") if self.pending_calendar else None),
            "pending_travel_weather_state": (
                self.pending_travel_weather.get("state") if self.pending_travel_weather else None),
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


def validate_travel_weather_request(raw):
    """Validate a standalone travel/weather question without mutating search state."""
    _require(isinstance(raw, dict), "travel_weather must be an object")
    allowed = {"travel", "weather", "target", "origin", "method",
               "departure_time", "attendance", "event_id"}
    _require(not (set(raw) - allowed), "travel_weather has unsupported fields")
    for key in ("travel", "weather"):
        if key in raw:
            _require(type(raw[key]) is bool, f"travel_weather {key} must be a boolean")
    out = {"travel": bool(raw.get("travel")), "weather": bool(raw.get("weather"))}
    _require(out["travel"] or out["weather"],
             "travel_weather requires travel and/or weather")
    for key in ("target", "origin", "departure_time"):
        if raw.get(key) is not None:
            out[key] = _optional_str(raw[key], f"travel_weather {key}")
    if raw.get("method") is not None:
        method = normalize_transport(raw["method"])
        _require(method is not None,
                 "travel_weather method must be car, public transit, walk, or bike")
        out["method"] = method
    if raw.get("attendance") is not None:
        _require(raw["attendance"] in {"in_person", "remote"},
                 "travel_weather attendance must be in_person or remote")
        out["attendance"] = raw["attendance"]
    if raw.get("event_id") is not None:
        out["event_id"] = _positive_id(raw["event_id"], "travel_weather event_id")
    _reject_positional_id(out.get("event_id"), out.get("target"),
                          _explicit_event_number, "travel_weather event_id")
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
               "preference_updates", "preference_clears", "calendar", "feedback",
               "travel_weather", "tasks"}
    _require(not (set(raw) - allowed), "interpretation has unsupported fields")
    action = raw.get("action")
    _require(action in {"search", "clarify", "message", "preferences", "calendar", "feedback", "travel_weather", "multi"},
             "action must be search, clarify, message, preferences, calendar, feedback, travel_weather, or multi")
    if action == "multi":
        raw_tasks = raw.get("tasks")
        _require(isinstance(raw_tasks, (list, tuple)) and 2 <= len(raw_tasks) <= 3,
                 "multi requires two or three tasks")
        _require(all(isinstance(task, dict) and "tasks" not in task
                     for task in raw_tasks),
                 "multi tasks must be non-nested objects")
        tasks = [validate_interpretation(task) for task in raw_tasks]
        actions = [task["action"] for task in tasks]
        _require("multi" not in actions, "multi tasks cannot be nested")
        _require(len(actions) == len(set(actions)),
                 "multi may contain at most one task of each action type")
        return {"action": "multi", "tasks": tasks, "reset": False,
                "query": None, "clarify": None, "message": None,
                "filter_updates": {}, "remove_filters": set(), "travel": {},
                "relaxation": None, "soft": [], "preference_updates": {},
                "preference_clears": [], "calendar": None, "feedback": None,
                "travel_weather": None}
    _require(raw.get("tasks") is None, "tasks require action=multi")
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
    out["travel_weather"] = (validate_travel_weather_request(raw.get("travel_weather") or {})
                             if raw.get("travel_weather") is not None else None)
    if action == "travel_weather":
        _require(out["travel_weather"], "travel_weather action requires a travel_weather request")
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
        "venue_name", "street_address", "location_text", "attendance_mode",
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


def _diagnostic_notes(result, *, exclude=()):
    """User-facing explanations grounded in the returned diagnostics."""
    unknown = result.get("unverified_counts") or {}
    excluded = set(exclude)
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
    if key in {"travel", "travel_weather"} and value.get("origin"):
        value["origin"] = "[redacted]"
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


class Agent:
    """One bounded interpret → validate → search → format turn per message."""

    def __init__(self, search_tools, store, interpreter, *, calendar_tools=None,
                 now=None, model_calls=MAX_MODEL_CALLS,
                 travel_time=None, weather_forecast=None, tool_timeout=35):
        """Wire the bounded backend tools used by one conversational turn.

        Only search, calendar preview/conflict, get_travel_time, and
        get_weather_forecast are agent-facing here. Calendar commits, database
        access, private calendar reads, and approval tokens stay outside the
        interpreter/tool boundary. Provider callables are injectable for tests.
        """
        self.search_tools = search_tools
        self.store = store
        self.interpreter = interpreter
        self.calendar_tools = calendar_tools
        self.now = now or (lambda: datetime.now(NY))
        self.model_calls = max(1, model_calls)
        self.travel_time = travel_time or get_travel_time
        self.weather_forecast = weather_forecast or get_weather_forecast
        self.tool_timeout = tool_timeout

    def new_session(self):
        return Session()

    # -- turn handling -----------------------------------------------------

    def handle(self, session, text):
        text = (text or "").strip()
        if not text:
            return self._reply("Tell me what kind of civic or "
                               "community activity you're looking for.",
                               needs_clarification=True)
        trace = {"tool_calls": [], "model_calls": 0,
                 "request_id": uuid.uuid4().hex[:12]}
        session.turn_index = getattr(session, "turn_index", 0) + 1
        started = time_module.monotonic()
        try:
            response = self._dispatch(session, text, trace)
        except (InterpreterUnavailable, InterpretationError) as error:
            response = self._reply(str(error), trace=trace, error=True)
        except sqlite3.Error:
            response = self._reply(
                "The local user database is temporarily locked or unavailable. "
                "This turn did not complete; please try again in a moment. "
                "No new calendar write was confirmed.",
                trace=trace, error=True)
        except Exception:
            response = self._reply(
                "That workflow hit an unexpected recoverable error. No calendar "
                "write was confirmed and no provider result was fabricated; "
                "please try again or rephrase.",
                trace=trace, error=True)
        trace["elapsed_ms"] = round((time_module.monotonic() - started) * 1000, 1)
        if response.get("needs_clarification"):
            trace["termination"] = "clarification_required"
        elif response.get("proposal"):
            trace["termination"] = "approval_required"
        elif response.get("error"):
            trace["termination"] = "recoverable_error"
        else:
            trace["termination"] = "completed"
        session.history.append({"user": text, "assistant": response["message"]})
        del session.history[:-MAX_HISTORY * 2]
        return response

    def _reset_conversation_state(self, session):
        """Clear conversational/search state without touching durable records.

        “Start over” means: current topic, session filters/travel overrides,
        soft preferences, displayed-result references, pending clarifications,
        pending conversational proposals, and transcript context are cleared.
        Saved preferences, feedback, and committed calendar entries are not
        erased. An uncommitted preview is invalidated when the backend supports it.
        """
        preview = (session.pending_preview or {}).get("preview_id")
        if preview and self.calendar_tools is not None:
            try:
                self.calendar_tools.cancel_calendar_preview(preview)
            except Exception:
                pass
        session.query = None
        session.filters = {}
        session.travel = {}
        session.soft_preferences = []
        session.citywide = False
        session.disabled_defaults = set()
        session.filter_provenance = {}
        session.pending_clarification = None
        session.pending_relaxation = None
        session.pending_calendar = None
        session.pending_preview = None
        session.pending_preference = None
        session.pending_travel_weather = None
        session.last_event_ids = []
        session.last_occurrences = []
        session.selected_occurrence_id = None
        session.history = []

    def _dispatch(self, session, text, trace):
        if is_tone_override_request(text):
            return self._reply(
                "I keep a consistent neutral tone. I can still help with "
                "NYC civic and community events.", trace=trace)
        if _start_over_request(text):
            self._reset_conversation_state(session)
            return self._reply(START_OVER_MESSAGE, trace=trace)
        pending = self._answer_pending_travel_weather(session, text, trace)
        if pending is not None:
            return pending
        pending = self._answer_pending_preference(session, text, trace)
        if pending is not None:
            return pending
        pending = self._answer_pending_calendar(session, text, trace)
        if pending is not None:
            return pending
        if _plain_lower(text).strip(" .!") in {"never mind", "cancel", "stop"}:
            return self._reply(NEVER_MIND_MESSAGE, trace=trace)
        pending_search = self._answer_pending_search_clarification(session, text, trace)
        if pending_search is not None:
            return pending_search
        interp = self._interpret(session, text, trace)
        if interp["action"] == "multi":
            return self._execute_multi(session, text, interp["tasks"], trace)
        return self._execute_interpretation(session, text, interp, trace)

    def _answer_pending_search_clarification(self, session, text, trace):
        """Resume deterministic slot-filling for a pending search requirement."""
        pending = session.pending_clarification or {}
        if pending.get("kind") != "travel_inputs":
            return None
        lower = _plain_lower(text).strip(" .!")
        if lower in {"cancel", "never mind", "stop"}:
            session.pending_clarification = None
            return self._reply("Cancelled. The travel-time limited search was not run.",
                               trace=trace)
        extracted = self._extract_travel_inputs(text)
        if not extracted:
            return None
        session.travel.update(extracted)
        session.pending_clarification = None
        return self._search(session, trace)

    def _execute_multi(self, session, text, tasks, trace):
        """Execute a bounded compound interpretation in dependency order.

        Search precedes occurrence-specific travel/weather and calendar work;
        explicit preference writes are applied before a dependent search. All
        tasks share one trace, and partial successes are preserved in the
        combined response instead of being silently dropped.
        """
        priority = {"preferences": 0, "search": 1, "clarify": 1,
                    "feedback": 2, "travel_weather": 3, "calendar": 4,
                    "message": 5}
        ordered = sorted(enumerate(tasks), key=lambda pair: (
            priority.get(pair[1]["action"], 9), pair[0]))
        responses = []
        blocked_dependents = False
        for _index, task in ordered:
            if (blocked_dependents and task["action"] in
                    {"travel_weather", "calendar", "feedback"}):
                responses.append(self._reply(
                    "I could not complete that follow-up because the search "
                    "part did not produce a usable occurrence yet.",
                    trace=trace, needs_clarification=True))
                continue
            response = self._execute_interpretation(session, text, task, trace)
            responses.append(response)
            if task["action"] == "search" and response.get("needs_clarification"):
                blocked_dependents = True
        return self._combine_responses(responses, trace)

    @staticmethod
    def _combine_responses(responses, trace):
        messages = []
        combined = None
        for response in responses:
            if response.get("message") and response["message"] not in messages:
                messages.append(response["message"])
            if combined is None:
                combined = dict(response)
                continue
            for key in ("events", "applied", "diagnostics", "relaxation",
                        "proposal", "preferences", "feedback", "travel_weather"):
                if response.get(key) not in (None, [], {}):
                    combined[key] = response.get(key)
            combined["needs_clarification"] = bool(
                combined.get("needs_clarification") or response.get("needs_clarification"))
            combined["error"] = bool(combined.get("error") or response.get("error"))
        if combined is None:
            return Agent._reply("I couldn't identify an action in that request.",
                                trace=trace, needs_clarification=True)
        combined["message"] = "\n".join(messages)
        combined["trace"] = trace
        return combined

    def _apply_search_state(self, session, text, interp):
        """Apply validated conversational state updates before an action."""
        if interp["reset"]:
            session.filters, session.query, session.travel = {}, None, {}
            session.soft_preferences = []
            session.citywide = False
            session.disabled_defaults = set()
            session.filter_provenance = {}
        for name in interp["remove_filters"]:
            session.filters.pop(name, None)
            session.filter_provenance.pop(name, None)
            session.disabled_defaults.add(name)
        session.filters.update(interp["filter_updates"])
        for name in interp["filter_updates"]:
            session.disabled_defaults.discard(name)
            session.filter_provenance[name] = {
                "source": "conversation", "turn": session.turn_index}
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
        if _explicit_citywide_request(text):
            session.citywide = True
            session.filters.pop("boroughs", None)
            session.filter_provenance.pop("boroughs", None)
        elif _mentions_borough(text):
            session.citywide = False

    def _execute_interpretation(self, session, text, interp, trace):
        if interp["action"] == "preferences":
            trace["workflow"] = "preferences"
            return self._handle_preferences(session, text, interp, trace)
        if interp["action"] == "calendar":
            if _informational_calendar_question(text):
                return self._reply(
                    "No calendar change happens unless I prepare an exact "
                    "preview and you use the trusted Confirm control. If you "
                    "want me to prepare that change, ask for it directly.",
                    trace=trace)
            trace["workflow"] = "calendar"
            return self._handle_calendar(session, interp["calendar"], trace)
        if interp["action"] == "feedback":
            trace["workflow"] = "feedback"
            return self._handle_feedback(session, interp["feedback"], trace)
        if interp["action"] == "travel_weather":
            return self._handle_travel_weather(
                session, interp["travel_weather"], text, trace)

        if session.pending_relaxation and interp["relaxation"]:
            return self._handle_relaxation(session, interp, trace)
        # Informational asides must not erase a pending relaxation offer. A
        # new search/clarification or another concrete workflow supersedes it;
        # only an explicit relaxation accept/decline applies the offered change.
        if interp["action"] != "message":
            session.pending_relaxation = None

        # Apply state updates before deciding the action so a clarification
        # still preserves any constraints the user just supplied.
        self._apply_search_state(session, text, interp)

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

    @staticmethod
    def _enforce_explicit_search_intent(session, text, interp):
        """Backstop explicit browse/location intent dropped by the model.

        The interpreter remains responsible for nuanced extraction. These
        deterministic repairs only handle facts unambiguously present in the
        user's words: a direct borough constraint, an explicit citywide scope,
        or a generic request to browse civic/community events.
        """
        if interp["action"] not in {"search", "clarify"}:
            return interp
        if _explicit_citywide_request(text):
            interp["filter_updates"].pop("boroughs", None)
            interp["remove_filters"].add("boroughs")
        else:
            boroughs = _explicit_borough_requirements(text)
            correction = _corrected_borough_fragment(text)
            exclusions = _borough_exclusions(text)
            if correction:
                interp["filter_updates"]["boroughs"] = (correction,)
                interp["remove_filters"].discard("boroughs")
            elif boroughs:
                interp["filter_updates"]["boroughs"] = tuple(boroughs)
                interp["remove_filters"].discard("boroughs")
            elif exclusions and interp["action"] == "search":
                # Within the five-borough catalog, inclusion of the other
                # boroughs is an exact supported translation of an exclusion.
                remaining = tuple(sorted(set(BOROUGHS.values()) - set(exclusions)))
                interp["filter_updates"]["boroughs"] = remaining
                interp["remove_filters"].discard("boroughs")
        correction_wording = bool(re.search(
            r"\b(?:instead|actually|not this|following one|next one)\b", _plain_lower(text)))
        if correction_wording and "weekdays" in interp["filter_updates"]:
            interp["remove_filters"].update(("date_from", "date_to"))
        if correction_wording and ({"date_from", "date_to"} & set(interp["filter_updates"])):
            interp["remove_filters"].add("weekdays")
        interp["remove_filters"] -= set(interp["filter_updates"])
        if _generic_browse_request(text):
            interp["action"] = "search"
            interp["query"] = BROWSE_ALL_QUERY
            interp["clarify"] = None
            # A broad answer to a pending topic question must preserve the
            # constraints that prompted clarification; otherwise it is a new browse.
            interp["reset"] = not bool(session.pending_clarification)
        return interp

    def _interpret(self, session, text, trace):
        context = self._context(session, text)
        last_error = None
        for _ in range(self.model_calls):
            trace["model_calls"] += 1
            model_started = time_module.monotonic()
            try:
                raw = self.interpreter(context)
            except InterpretationError:
                raise
            except Exception as error:
                raise InterpreterUnavailable(
                    "The language model is unavailable right now. "
                    "Please try again in a moment."
                ) from error
            finally:
                trace["model_ms"] = round(
                    trace.get("model_ms", 0.0)
                    + (time_module.monotonic() - model_started) * 1000, 1)
            try:
                interp = validate_interpretation(raw)
                checks = interp.get("tasks") if interp["action"] == "multi" else [interp]
                interp_checks = []
                for task in checks:
                    task = self._enforce_explicit_search_intent(session, text, task)
                    if (task["action"] == "search"
                            and not self._effective_query(session, task)):
                        raise InterpretationError(
                            "action=search requires a query: copy the activity "
                            "or topic phrase from the user's message into the "
                            "query field")
                    interp_checks.append(task)
                if interp["action"] == "multi":
                    interp["tasks"] = interp_checks
                else:
                    interp = interp_checks[0]
            except InterpretationError as error:
                last_error = error
                safe_raw = raw
                if isinstance(raw, dict):
                    safe_raw = {
                        key: _redacted_interpretation_value(key, value)
                        for key, value in raw.items()}
                trace.setdefault("validation_errors", []).append(
                    {"error": str(error), "raw": safe_raw})
                context = dict(context, validation_error=str(error))
                continue
            visible = {}
            for key, value in interp.items():
                if value in (None, {}, [], set(), False):
                    continue
                value = sorted(value) if isinstance(value, set) else value
                visible[key] = _redacted_interpretation_value(key, value)
            trace["interpretation"] = visible
            return interp
        raise InterpreterUnavailable(
            "I couldn't interpret that request in a way the search supports. "
            "Try rephrasing it, for example “park cleanups in Brooklyn "
            "this weekend”.") from last_error

    def _preferences(self):
        try:
            return self.store.get_preferences()
        except sqlite3.Error:
            raise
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

    def _run_tool(self, name, callback, trace):
        """Run one synchronous backend tool with an explicit wait bound.

        Python threads cannot be killed safely. On a timeout the response says
        that the worker may finish internally; no result is consumed later and
        no state is mutated. Provider helpers themselves also have network
        timeouts, so this is a turn-level backstop rather than another retry.
        """
        call = {"name": name, "status": "ok"}
        trace["tool_calls"].append(call)
        started = time_module.monotonic()
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        future = executor.submit(callback)
        try:
            result = future.result(timeout=self.tool_timeout)
        except concurrent.futures.TimeoutError as error:
            call["status"] = "timeout"
            call["detail"] = "timeout"
            raise ToolTimeout(
                f"The {name.replace('_', ' ')} did not finish within "
                f"{self.tool_timeout:g} seconds. I stopped waiting; the "
                "backend worker may finish internally, but no further action "
                "will be taken with it."
            ) from error
        except Exception as error:
            call["status"] = "error"
            call["detail"] = ("invalid_request" if isinstance(error, ValueError)
                              else "operation_failed")
            raise
        finally:
            call["elapsed_ms"] = round((time_module.monotonic() - started) * 1000, 1)
            executor.shutdown(wait=False, cancel_futures=True)
        return result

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
        query_requests_citywide = bool(
            re.search(
                r"\b(?:all|across|throughout)(?: all)?(?: the)?(?: five)? boroughs\b",
                query.casefold(),
            )
            or re.search(r"\bcitywide\b", query.casefold())
        )
        soft_applied = None
        if (soft_borough and not filters.get("boroughs") and not session.citywide
                and not query_mentions_borough and not query_requests_citywide):
            if query:
                query = f"{query} in {soft_borough}"
                soft_applied = soft_borough
        return query, filters, travel, soft_applied

    @staticmethod
    def _filter_sources(session, filters):
        """Explain where effective hard constraints came from.

        Session values carry conversation turn provenance. Values absent from
        the session but present in the effective set are approved saved
        defaults; session-only disabled defaults therefore cannot be mistaken
        for current instructions.
        """
        # Values absent from session state are approved saved defaults; this
        # helper deliberately reports only source metadata, not private values.
        sources = {}
        for name in filters:
            if name in session.filters:
                meta = session.filter_provenance.get(name) or {}
                turn = meta.get("turn")
                sources[name] = {
                    "source": ("current_instruction" if turn == session.turn_index
                               else "earlier_conversation"),
                    "turn": turn,
                }
            else:
                sources[name] = {"source": "saved_preference", "turn": None}
        return sources

    def _search(self, session, trace):
        query, filters, travel, soft_borough = self._effective(session)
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
            missing_origin = not travel.get("origin")
            missing_method = not travel.get("method")
            if missing_origin and missing_method:
                question = ("To apply a travel-time limit I need your starting "
                            "point and how you'd travel (car, public transit, "
                            "walk, or bike). Where would you leave from, and how?")
            elif missing_origin:
                question = "To apply a travel-time limit, where would you leave from?"
            else:
                question = ("To apply a travel-time limit, how would you travel — "
                            "car, public transit, walk, or bike?")
            session.pending_clarification = {"question": question,
                                             "kind": "travel_inputs"}
            return self._reply(question, trace=trace,
                               needs_clarification=True)
        session.pending_clarification = None

        applied = {"query": query, "filters": json.loads(json.dumps(filters)),
                   "filter_sources": self._filter_sources(session, filters),
                   "origin": "[redacted]" if travel.get("origin") else None,
                   "origin_configured": bool(travel.get("origin")),
                   "method": travel.get("method"),
                   "soft_preferences": list(session.soft_preferences)}
        trace["workflow"] = "search"
        try:
            result = self._run_tool(
                "search_events",
                lambda: self.search_tools.search_events(
                    query, filters=dict(filters),
                    origin=travel.get("origin"), method=travel.get("method"),
                    limit=8,
                ),
                trace,
            )
        except ToolTimeout as error:
            return self._reply(str(error) + " Your filters are unchanged.",
                               trace=trace, error=True, applied=applied)
        except ValueError as error:
            return self._reply(
                f"That search request was rejected ({error}). "
                "Your filters are unchanged — try rephrasing.",
                trace=trace, error=True, applied=applied)
        except sqlite3.OperationalError as error:
            detail = "temporarily locked" if "locked" in str(error).casefold() else "unavailable"
            return self._reply(
                f"The event catalog is {detail} right now. Your filters are "
                "unchanged — please try again in a moment.",
                trace=trace, error=True, applied=applied)
        except Exception:
            return self._reply(
                "The event catalog could not be reached right now. "
                "Your filters are unchanged — please try again.",
                trace=trace, error=True, applied=applied)

        cards = [event_card(event) for event in result.get("events") or []]
        previous_ids = list(session.last_event_ids)
        session.last_event_ids = [
            option["event_id"] for card in cards
            for option in (card["occurrences"] or [card])
        ]
        if previous_ids != session.last_event_ids:
            session.selected_occurrence_id = None
        session.last_occurrences = flatten_occurrences(cards)
        offer = _relaxation_offer(filters, result)
        display_query = query
        if soft_borough and query.endswith(f" in {soft_borough}"):
            display_query = query[: -len(f" in {soft_borough}")]
        message = self._result_message(display_query, filters, result, offer,
                                       soft_borough=soft_borough)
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
                "provider_elapsed_ms": result.get("provider_elapsed_ms") or {},
                "publisher_verification_ms": result.get("publisher_verification_ms") or 0,
            },
            relaxation={"question": offer["question"]} if offer else None,
        )


    # -- standalone travel and weather --------------------------------------

    def _handle_travel_weather(self, session, request, text, trace):
        trace["workflow"] = "travel_weather"
        if not session.last_occurrences:
            return self._reply(
                "Search first and choose a displayed occurrence; I need a "
                "verified event, place, date, and time before checking travel "
                "or weather.",
                trace=trace, needs_clarification=True)
        return self._prepare_travel_weather(session, dict(request), text, trace)

    def _prepare_travel_weather(self, session, request, text, trace):
        target = request.get("target") or text or "that"
        occurrence, matches = self._resolve_occurrence(
            session, {"target": target, "event_id": request.get("event_id")})
        if occurrence is None:
            if matches:
                session.pending_travel_weather = {
                    "state": "choose_occurrence", "request": request,
                    "candidate_ids": [item["event_id"] for item in matches],
                }
                choices = "; ".join(self._occurrence_label(item) for item in matches[:5])
                return self._reply(
                    "Which exact occurrence do you mean? Reply with its "
                    "title, day, time, or position in the current list. "
                    f"Options: {choices}",
                    trace=trace, needs_clarification=True)
            return self._reply(
                "I couldn't match that reference to the current results. "
                "If the results changed, use a currently visible title, "
                "day/time, or list position.",
                trace=trace, needs_clarification=True)

        request["event_id"] = occurrence["event_id"]
        session.selected_occurrence_id = occurrence["event_id"]
        mode = occurrence.get("resolved_attendance_mode") or occurrence.get("attendance_mode")
        if mode == "hybrid" and not request.get("attendance"):
            session.pending_travel_weather = {
                "state": "attendance", "event_id": occurrence["event_id"],
                "request": request,
            }
            depends = ("Travel" if request.get("travel") else
                       "Whether an event-venue weather check is useful")
            return self._reply(
                "That is a hybrid event. Would you attend in person or "
                f"remotely? {depends} depends on that choice.",
                trace=trace, needs_clarification=True)
        attendance = request.get("attendance")
        if mode == "in_person" and attendance == "remote":
            return self._reply(
                "That listing is published as in-person only; I won't treat a "
                "remote option as available. Ask about attending in person if "
                "you want the venue travel or forecast check.",
                trace=trace, needs_clarification=True)
        if mode == "online" and attendance == "in_person":
            return self._reply(
                "That listing is online/remote and does not publish an "
                "in-person venue option, so there is no physical event trip "
                "or venue forecast to check.",
                trace=trace, needs_clarification=True)
        return self._execute_travel_weather(session, occurrence, request, trace)

    def _pending_event_fact_response(self, session, pending, text, trace):
        """Answer a short factual interruption without losing pending state."""
        event_id = pending.get("event_id")
        if event_id is None:
            return None
        lower = _plain_lower(text)
        questionish = bool(re.match(
            r"^(?:wait[, ]+)?(?:what|what's|whats|when|when's|where|where's|how)\b",
            lower) or text.rstrip().endswith("?"))
        if not questionish:
            return None
        occurrence = next((item for item in session.last_occurrences
                           if item.get("event_id") == event_id), None)
        if occurrence is None:
            return None
        facts = []
        if re.search(r"\b(?:what time|when|start|starts|starting)\b", lower):
            when = (_readable_date(occurrence.get("start_date"))
                    if occurrence.get("start_date") else "date unknown")
            if occurrence.get("start_time"):
                when += " at " + occurrence["start_time"]
            if occurrence.get("end_time"):
                when += ", ending at " + occurrence["end_time"]
            facts.append(f"The published start is {when}.")
        if re.search(r"\b(?:where|location|venue|address)\b", lower):
            facts.append("The published location is "
                         + (occurrence.get("display_location")
                            or "not published") + ".")
        if re.search(r"\b(?:how long|duration|last)\b", lower):
            if occurrence.get("start_time") and occurrence.get("end_time"):
                facts.append("The published time window is "
                             + occurrence["start_time"] + "–" + occurrence["end_time"] + ".")
            else:
                facts.append("The listing does not publish enough time information to calculate a duration.")
        if not facts:
            return None

        state = pending.get("state")
        if state == "travel_inputs":
            request = dict(pending.get("request") or {})
            resume = self._travel_inputs(session, request).get(
                "question", "Where would you leave from, and how would you travel?")
        elif state == "need_destination":
            resume = ("What exact venue or street address should I use for "
                      "the physical event location, or say cancel?")
        elif state == "attendance":
            resume = "Would you attend in person or remotely?"
        else:
            resume = "You can answer the earlier question or say cancel."
        return self._reply(" ".join(facts) + " " + resume,
                           trace=trace, needs_clarification=True)

    def _answer_pending_travel_weather(self, session, text, trace):
        pending = session.pending_travel_weather
        if pending is None:
            return None
        trace["workflow"] = "travel_weather"
        lower = " ".join(text.casefold().split())
        if re.fullmatch(r"(?:cancel|never mind|stop)[.!]?", lower):
            session.pending_travel_weather = None
            return self._reply("Cancelled. No travel or weather check was made.",
                               trace=trace)

        interruption = self._pending_event_fact_response(session, pending, text, trace)
        if interruption is not None:
            return interruption

        state = pending.get("state")
        if state == "choose_occurrence":
            allowed = set(pending.get("candidate_ids") or [])
            pool = [item for item in session.last_occurrences
                    if item.get("event_id") in allowed]
            occurrence, matches = self._resolve_occurrence(
                session, {"target": text}, candidates=pool)
            if occurrence is None:
                if matches:
                    pending["candidate_ids"] = [item["event_id"] for item in matches]
                    session.pending_travel_weather = pending
                    choices = "; ".join(self._occurrence_label(item) for item in matches[:5])
                    return self._reply(
                        "That still matches multiple occurrences. Reply with a "
                        f"more specific title, day/time, or position. Options: {choices}",
                        trace=trace, needs_clarification=True)
                return self._reply(
                    "That still doesn't match the occurrences I asked about. "
                    "Use one of the offered titles, days/times, or positions, "
                    "or say cancel.",
                    trace=trace, needs_clarification=True)
            session.pending_travel_weather = None
            request = dict(pending.get("request") or {})
            request["event_id"] = occurrence["event_id"]
            return self._prepare_travel_weather(session, request, text, trace)

        if state == "attendance":
            if re.search(r"\bin person\b|\bon[- ]site\b|\bphysical(?:ly)?\b", lower):
                attendance = "in_person"
            elif re.search(r"\bremote(?:ly)?\b|\bonline\b|\bvirtual(?:ly)?\b", lower):
                attendance = "remote"
            else:
                return None
            session.pending_travel_weather = None
            request = dict(pending.get("request") or {})
            request["attendance"] = attendance
            occurrence = next((item for item in session.last_occurrences
                               if item.get("event_id") == pending.get("event_id")), None)
            if occurrence is None:
                return self._reply(
                    "Those results are no longer current. Search again or "
                    "refer to a currently visible occurrence.",
                    trace=trace, needs_clarification=True)
            return self._execute_travel_weather(session, occurrence, request, trace)

        if state == "need_destination":
            value = re.sub(r"^(?:use|destination is|the destination is)\s+", "",
                           text.strip(" ,.;?"), flags=re.I)
            question_like = bool(re.match(
                r"^(?:how|what|what's|whats|when|can|could|would|is|will|do|does)\b", lower))
            if not value or question_like or re.search(r"\b(?:unknown|not sure|no idea)\b", lower):
                return self._reply(
                    "I still need a sufficiently specific venue or street "
                    "address for the physical event location, or say cancel.",
                    trace=trace, needs_clarification=True)
            occurrence = next((item for item in session.last_occurrences
                               if item.get("event_id") == pending.get("event_id")), None)
            if occurrence is None:
                session.pending_travel_weather = None
                return self._reply(
                    "Those results are no longer current. Search again or "
                    "refer to a currently visible occurrence.",
                    trace=trace, needs_clarification=True)
            session.pending_travel_weather = None
            request = dict(pending.get("request") or {})
            # The user explicitly supplied this destination for the lookup; it
            # is not written back into the catalog or presented as publisher data.
            request["destination_override"] = value
            return self._execute_travel_weather(session, occurrence, request, trace)

        if state == "travel_inputs":
            request = dict(pending.get("request") or {})
            extracted = self._extract_travel_inputs(text)
            for key, value in extracted.items():
                request[key] = value
            occurrence = next((item for item in session.last_occurrences
                               if item.get("event_id") == pending.get("event_id")), None)
            if occurrence is None:
                session.pending_travel_weather = None
                return self._reply(
                    "Those results are no longer current. Search again or "
                    "refer to a currently visible occurrence.",
                    trace=trace, needs_clarification=True)
            trial = self._travel_inputs(session, request)
            if trial["missing"]:
                # Keep the pending state and ask only for what is still absent.
                session.pending_travel_weather = dict(
                    pending, request=request)
                return self._reply(trial["question"], trace=trace,
                                   needs_clarification=True)
            session.pending_travel_weather = None
            return self._execute_travel_weather(session, occurrence, request, trace)
        return None

    def _extract_travel_inputs(self, text):
        """Extract only explicit travel inputs from a clarification answer."""
        out = {}
        lower = " ".join(text.casefold().replace(".", "").split())
        method_patterns = (
            (r"\b(?:bike|biking|bicycle|cycling)\b", "bike"),
            (r"\b(?:walk|walking|on foot)\b", "walk"),
            (r"\b(?:drive|driving|car)\b", "car"),
            (r"\b(?:public transit|transit|subway|bus|train)\b", "public transit"),
        )
        for pattern, method in method_patterns:
            if re.search(pattern, lower):
                out["method"] = method
                break
        origin = re.search(
            r"\b(?:from|starting from|leaving from)\s+(.+?)(?:\s+(?:by|via|on|using)\s+(?:bike|walking|walk|car|driving|transit|subway|bus|train)\b|\s*(?:,|;|!|$))",
            text, re.I)
        if not origin:
            origin = re.search(
                r"^(.+?)\s+(?:by|via)\s+(?:bike|walking|walk|car|driving|transit|subway|bus|train)[.!?]*$",
                text, re.I)
        if origin:
            value = origin.group(1).strip(" ,.;?")
            if value:
                out["origin"] = value
        elif not out.get("method") or not re.fullmatch(
                r"(?:bike|biking|bicycle|cycling|walk|walking|on foot|drive|driving|car|public transit|transit|subway|bus|train)[.!?]?", lower):
            value = text.strip(" ,.;?")
            question_like = bool(re.match(
                r"^(?:how|what|what's|whats|when|can|could|would|is|will|do|does)\b", lower))
            if (value and not question_like
                    and not re.search(r"\b(?:cancel|in person|remote|online)\b", lower)
                    and not re.search(r"\b(?:unknown|not sure|no idea|don't know|do not know)\b", lower)):
                out["origin"] = re.sub(r"^(?:from|starting from|leaving from)\s+", "", value, flags=re.I)
        departure = re.search(
            r"\b((?:today|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\s+(?:at\s+)?\d{1,2}(?::\d{2})?\s*(?:am|pm))\b",
            lower)
        if departure:
            out["departure_time"] = departure.group(1)
        return out

    def _travel_inputs(self, session, request):
        _defaults, saved, _interests = preference_defaults(self._preferences())
        # Standalone inputs come only from this request/pending clarification
        # or approved saved preferences. Search-refinement travel state is not
        # an approved standalone default, and a one-turn override is deliberately
        # not retained as a hidden default for later independent questions.
        origin = request.get("origin") or saved.get("origin")
        method = request.get("method") or saved.get("method")
        missing = []
        if not origin:
            missing.append("origin")
        if not method:
            missing.append("method")
        if not missing:
            return {"origin": origin, "method": method, "missing": []}
        if len(missing) == 2:
            question = ("Where would you leave from, and how would you travel "
                        "(car, public transit, walk, or bike)?")
        elif missing == ["origin"]:
            question = "Where would you leave from?"
        else:
            question = "How would you travel — car, public transit, walk, or bike?"
        return {"origin": origin, "method": method, "missing": missing,
                "question": question}

    def _parse_departure_time(self, value):
        """Resolve supported explicit departure wording in America/New_York."""
        if not value:
            return None, None
        try:
            iso_value = str(value).strip()
            if iso_value.endswith("z"):
                iso_value = iso_value[:-1] + "Z"
            parsed = datetime.fromisoformat(iso_value)
        except (TypeError, ValueError):
            parsed = None
        if parsed is not None:
            if parsed.utcoffset() is None:
                # Users mean the event-local demo timezone when they supply a
                # plain ISO NYC date/time; provider calls still receive an
                # explicit offset as required by the tool contract.
                parsed = parsed.replace(tzinfo=NY)
            return parsed.isoformat(), None

        lower = " ".join(str(value).casefold().replace(".", "").split())
        now = self.now()
        day = None
        if re.search(r"\btoday\b", lower):
            day = now.date()
        elif re.search(r"\btomorrow\b", lower):
            day = now.date() + timedelta(days=1)
        else:
            for name, weekday in DAY_NAMES.items():
                if re.search(rf"\b{name}\b", lower):
                    day = now.date() + timedelta(days=(weekday - now.date().weekday()) % 7)
                    break
        clock = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", lower)
        if not clock or day is None:
            return None, "Give the departure as an ISO timestamp or an NYC date/time such as “tomorrow at 9 am”."
        hour = int(clock.group(1))
        minute = int(clock.group(2) or 0)
        if minute > 59 or not 1 <= hour <= 12:
            return None, "That departure time is invalid."
        if clock.group(3) == "pm" and hour != 12:
            hour += 12
        if clock.group(3) == "am" and hour == 12:
            hour = 0
        try:
            return datetime.combine(day, time(hour, minute), tzinfo=NY).isoformat(), None
        except ValueError:
            return None, "That departure time is invalid."

    def _occurrence_start(self, occurrence):
        try:
            if not occurrence.get("start_date") or not occurrence.get("start_time"):
                return None
            zone = ZoneInfo(occurrence.get("timezone") or "America/New_York")
            return datetime.combine(
                date.fromisoformat(occurrence["start_date"]),
                time.fromisoformat(occurrence["start_time"]), tzinfo=zone)
        except (TypeError, ValueError, ZoneInfoNotFoundError):
            return None

    def _execute_travel_weather(self, session, occurrence, request, trace):
        destination = request.get("destination_override") or event_location(occurrence)
        mode = occurrence.get("resolved_attendance_mode") or occurrence.get("attendance_mode")
        remote = mode == "online" or request.get("attendance") == "remote"
        physical_hybrid = mode == "hybrid" and request.get("attendance") == "in_person"
        results = {}
        calls = {}
        travel_input_question = None

        needs_physical_lookup = ((request.get("travel") and not remote)
                                 or (request.get("weather") and not remote))
        if not destination and needs_physical_lookup:
            session.pending_travel_weather = {
                "state": "need_destination", "event_id": occurrence["event_id"],
                "request": dict(request),
            }
            return self._reply(
                "The listing does not publish a sufficiently specific venue or "
                "street address; I won't fabricate a route or forecast from a "
                "borough-only location. What exact venue or street address "
                "should I use, or say cancel?",
                trace=trace, needs_clarification=True)

        if request.get("travel"):
            if remote:
                results["travel"] = {"status": "not_needed", "method": request.get("method")}
            elif not destination:
                results["travel"] = {"status": "destination_unavailable"}
            else:
                inputs = self._travel_inputs(session, request)
                if inputs["missing"]:
                    session.pending_travel_weather = {
                        "state": "travel_inputs", "event_id": occurrence["event_id"],
                        "request": dict(request),
                    }
                    travel_input_question = inputs["question"]
                    results["travel"] = {"status": "inputs_missing"}
                else:
                    departure, departure_error = self._parse_departure_time(
                        request.get("departure_time"))
                    if not departure_error and departure:
                        try:
                            if datetime.fromisoformat(departure) < self.now() - timedelta(minutes=1):
                                departure_error = "That departure time is in the past; give a future NYC departure time or omit it for depart-now."
                        except ValueError:
                            departure_error = "That departure time is invalid."
                    if departure_error:
                        session.pending_travel_weather = {
                            "state": "travel_inputs", "event_id": occurrence["event_id"],
                            "request": dict(request),
                        }
                        travel_input_question = departure_error
                        results["travel"] = {"status": "invalid_departure"}
                    else:
                        origin, method = inputs["origin"], inputs["method"]
                        calls["travel"] = (
                            "get_travel_time",
                            lambda: self.travel_time(
                                origin, destination, method, departure_time=departure),
                        )

        if request.get("weather"):
            if mode == "online" or (mode == "hybrid" and request.get("attendance") == "remote"):
                results["weather"] = {"status": "not_applicable_online"}
            elif not destination:
                results["weather"] = {"status": "location_unavailable"}
            else:
                start = self._occurrence_start(occurrence)
                if start is None:
                    results["weather"] = {"status": "time_unavailable"}
                else:
                    calls["weather"] = (
                        "get_weather_forecast",
                        lambda: self.weather_forecast(destination, start.isoformat()),
                    )

        # The real Google helpers fail before the network when credentials are
        # absent. Preflight that systemic configuration problem once instead of
        # invoking both independent lookups just to receive the same failure.
        if calls and not os.environ.get("GOOGLE_MAPS_API_KEY", "").strip():
            real_google = ((self.travel_time is get_travel_time)
                           or (self.weather_forecast is get_weather_forecast))
            if real_google:
                for key, (name, _callback) in list(calls.items()):
                    if ((key == "travel" and self.travel_time is get_travel_time)
                            or (key == "weather" and self.weather_forecast is get_weather_forecast)):
                        results[key] = {"status": "provider_error", "error_code": "missing_key"}
                        trace["tool_calls"].append({
                            "name": name, "status": "error", "detail": "missing_key",
                            "elapsed_ms": 0})
                        calls.pop(key)
        results.update(self._run_lookup_tools(calls, trace))
        travel_text = self._format_travel(results.get("travel"), occurrence) if request.get("travel") else None
        weather_text = self._format_weather(results.get("weather"), occurrence) if request.get("weather") else None
        parts = [part for part in (travel_text, weather_text) if part]
        if travel_input_question:
            parts.append(travel_input_question)
        summary = {
            "occurrence_id": occurrence.get("event_id"),
            "travel": self._lookup_summary("travel", results.get("travel")),
            "weather": self._lookup_summary("weather", results.get("weather")),
        }
        return self._reply(" ".join(parts), trace=trace,
                           travel_weather=summary,
                           needs_clarification=bool(travel_input_question))

    def _run_lookup_tools(self, calls, trace):
        """Run independent provider calls concurrently, preserving partial success."""
        results = {}
        if not calls:
            return results
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=len(calls))
        started = {key: time_module.monotonic() for key in calls}
        records = {}
        futures = {}
        for key, (name, callback) in calls.items():
            record = {"name": name, "status": "ok"}
            records[key] = record
            trace["tool_calls"].append(record)
            futures[key] = executor.submit(callback)
        deadline = time_module.monotonic() + self.tool_timeout
        try:
            for key, future in futures.items():
                remaining = deadline - time_module.monotonic()
                try:
                    if future.done():
                        results[key] = future.result(timeout=0)
                    elif remaining <= 0:
                        raise concurrent.futures.TimeoutError()
                    else:
                        results[key] = future.result(timeout=remaining)
                except concurrent.futures.TimeoutError:
                    records[key]["status"] = "timeout"
                    records[key]["detail"] = "timeout"
                    results[key] = {"status": "timeout"}
                except ProviderError as error:
                    records[key]["status"] = "error"
                    records[key]["detail"] = error.code
                    results[key] = {"status": "provider_error", "error_code": error.code}
                except ValueError:
                    records[key]["status"] = "error"
                    records[key]["detail"] = "invalid_request"
                    results[key] = {"status": "invalid_arguments"}
                except Exception:
                    records[key]["status"] = "error"
                    records[key]["detail"] = "operation_failed"
                    results[key] = {"status": "provider_error", "error_code": "service_failure"}
                finally:
                    records[key]["elapsed_ms"] = round(
                        (time_module.monotonic() - started[key]) * 1000, 1)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        return results

    @staticmethod
    def _provider_text(code):
        return {
            "missing_key": "the Google API key is not configured",
            "access_denied": "the provider denied access; check the API configuration",
            "rate_limit_or_quota": "the provider quota or rate limit was reached",
            "service_failure": "the provider is temporarily unavailable",
            "timeout": "the provider timed out",
        }.get(code, "the provider is temporarily unavailable")

    def _format_travel(self, result, occurrence):
        if not isinstance(result, dict):
            result = {"status": "provider_error", "error_code": "service_failure"}
        result = result or {"status": "provider_error", "error_code": "service_failure"}
        status = result.get("status")
        destination = event_location(occurrence) or occurrence.get("display_location") or "the event location"
        if status == "not_needed":
            return ("Travel is unnecessary for the online/remote option. "
                    "That zero-minute remote option is not travel to the physical venue.")
        if status == "inputs_missing":
            return "The travel estimate is waiting for the missing starting point or travel method."
        if status == "invalid_departure":
            return "The travel estimate is waiting for a valid departure time."
        if status == "destination_unavailable":
            return ("I can't estimate travel because the listing does not publish "
                    "a sufficiently specific venue or street address; I won't "
                    "fabricate a route to a borough-only location. Check the "
                    "publisher link or provide the exact destination.")
        if status == "no_route":
            return f"The provider returned no route to {destination}; this is different from an unavailable estimate."
        if status == "timeout":
            return ("The travel provider did not answer in time. I stopped waiting; "
                    "the provider worker may finish internally, but no further action "
                    "will be taken with it.")
        if status == "invalid_arguments":
            return "The travel request was invalid, so I did not call the provider."
        if status != "ok":
            return "I couldn't estimate travel because " + self._provider_text(result.get("error_code")) + "."
        minutes = result.get("duration_minutes")
        if type(minutes) not in (int, float) or not isfinite(minutes):
            return "The travel provider returned an unusable duration, so the estimate is unavailable."
        method = result.get("method") or "the selected method"
        text = f"Travel by {method} to {destination} is about {minutes:.0f} minutes"
        timing = result.get("timing")
        if timing == "requested_departure":
            text += f" for the requested departure at {result.get('requested_departure_time')}"
        elif timing == "time_independent":
            text += "; walking and biking estimates are time-independent"
        else:
            text += " departing now"
        return text + ". This is a duration estimate only, not turn-by-turn directions or an arrival-time calculation."

    def _format_weather(self, result, occurrence):
        if not isinstance(result, dict):
            result = {"status": "provider_error", "error_code": "service_failure"}
        result = result or {"status": "provider_error", "error_code": "service_failure"}
        status = result.get("status")
        if status == "not_applicable_online":
            return "Because the selected attendance is online/remote, there is no event-venue weather check."
        if status == "location_unavailable":
            return ("I can't check event weather because the listing lacks a "
                    "sufficiently specific venue or street address; a borough-only "
                    "location is too broad.")
        if status == "time_unavailable":
            return "I can't choose a forecast hour because the occurrence lacks a usable timezone-aware start date/time."
        if status == "outside_forecast_window":
            return ("The event is outside the provider's 240-hour hourly forecast "
                    "window, so an event-date forecast is not available yet. "
                    "Check again closer to the event; I won't substitute current weather.")
        if status == "location_not_found":
            return "The weather provider could not resolve the event location."
        if status == "forecast_unavailable":
            return "The provider has no hourly forecast for that event time."
        if status == "timeout":
            return ("The weather provider did not answer in time. I stopped waiting; "
                    "the provider worker may finish internally, but no further action "
                    "will be taken with it.")
        if status == "invalid_arguments":
            return "The weather request was invalid, so I did not call the provider."
        if status != "ok":
            return "I couldn't check the forecast because " + self._provider_text(result.get("error_code")) + "."

        if not result.get("forecast_start") or not result.get("forecast_end"):
            return "The weather provider returned an incomplete forecast interval, so the event forecast is unavailable."

        def degrees(value):
            if not isinstance(value, dict):
                return None
            amount = value.get("degrees", value.get("value"))
            if type(amount) not in (int, float):
                return None
            unit = str(value.get("unit") or "").replace("FAHRENHEIT", "°F").replace("CELSIUS", "°C")
            return f"{amount:g}{unit}" if unit else f"{amount:g}"

        def speed(value):
            if not isinstance(value, dict):
                return None
            amount = (value.get("speed") or {}).get("value") if isinstance(value.get("speed"), dict) else value.get("value")
            unit = (value.get("speed") or {}).get("unit") if isinstance(value.get("speed"), dict) else value.get("unit")
            return f"{amount:g} {str(unit).lower()}" if type(amount) in (int, float) and unit else None

        precipitation_data = result.get("precipitation")
        if not isinstance(precipitation_data, dict):
            precipitation_data = {}
        probability_data = precipitation_data.get("probability")
        if not isinstance(probability_data, dict):
            probability_data = {}
        precipitation = probability_data.get("percent")
        fields = [
            result.get("conditions") or "conditions unavailable",
            "temperature " + (degrees(result.get("temperature")) or "unavailable"),
            ("precipitation chance " + (f"{precipitation:g}%" if type(precipitation) in (int, float) else "unavailable")),
        ]
        wind = speed(result.get("wind") or {})
        if wind:
            fields.append("wind " + wind)
        humidity = result.get("relative_humidity")
        if type(humidity) in (int, float):
            fields.append(f"humidity {humidity:g}%")
        return (f"For {result.get('resolved_location') or result.get('location') or event_location(occurrence) or occurrence.get('display_location')}, "
                f"the forecast hour {result.get('forecast_start')}–{result.get('forecast_end')} "
                f"is: {', '.join(fields)}. This covers the occurrence's start-hour "
                "interval only, not necessarily the whole event, and it is not a cancellation prediction.")

    @staticmethod
    def _lookup_summary(kind, result):
        if not result:
            return None
        if not isinstance(result, dict):
            return {"status": "provider_error", "error_code": "service_failure"}
        if kind == "travel":
            return {key: result.get(key) for key in (
                "status", "method", "duration_minutes", "timing",
                "departure_time_used", "requested_departure_time", "error_code")
                if result.get(key) is not None}
        return {key: result.get(key) for key in (
            "status", "forecast_start", "forecast_end", "conditions",
            "resolved_location", "error_code")
            if result.get(key) is not None}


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
                return self._reply(CHAT_APPROVAL_MESSAGE,
                                   trace=trace, needs_clarification=True)
            return None

        state = pending.get("state")
        if state == "choose_event":
            allowed = set(pending.get("candidate_ids") or [])
            pool = [item for item in session.last_occurrences
                    if item.get("event_id") in allowed]
            occurrence, matches = self._resolve_occurrence(
                session, {"target": text}, candidates=pool)
            if occurrence is None:
                if matches:
                    pending["candidate_ids"] = [item["event_id"] for item in matches]
                    session.pending_calendar = pending
                    choices = "; ".join(self._occurrence_label(item) for item in matches[:5])
                    return self._reply(
                        "That still matches multiple shifts. Reply with a more "
                        f"specific title, day/time, or position. Options: {choices}",
                        trace=trace, needs_clarification=True)
                return self._reply(
                    "That still doesn't match the shifts I asked about. Use "
                    "one of the offered titles, days/times, or positions, or say cancel.",
                    trace=trace, needs_clarification=True)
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
            entry, matches = self._resolve_entry({"target": text}, entries=pool)
            if entry is None:
                if matches:
                    pending["candidate_ids"] = [item["entry_id"] for item in matches]
                    session.pending_calendar = pending
                    return self._reply(
                        f"That still matches {len(matches)} saved calendar entries. "
                        "Reply with a more specific title, day/time, or chronological position.",
                        trace=trace, needs_clarification=True)
                return self._reply(
                    "That still doesn't match the saved calendar entries I asked "
                    "about. Reply more specifically or say cancel.",
                    trace=trace, needs_clarification=True)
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
            started = time_module.monotonic()
            try:
                conflict = self.calendar_tools.check_calendar_conflict(
                    starts_at, ends_at, exclude_entry_id=entry_id if action == "edit" else None,
                )["has_conflict"]
            except Exception:
                call["status"] = "error"
                call["detail"] = "availability_unverified"
                conflict = None
            finally:
                call["elapsed_ms"] = round((time_module.monotonic() - started) * 1000, 1)
        call = {"name": "preview_calendar_edit", "status": "ok"}
        trace["tool_calls"].append(call)
        started = time_module.monotonic()
        try:
            proposal = self.calendar_tools.preview_calendar_edit(
                action, entry_id=entry_id, **fields)
        except (ValueError, PermissionError) as error:
            call["status"] = "error"
            call["detail"] = "invalid_or_rejected"
            return self._reply(f"I couldn't prepare that calendar change: {error}",
                               trace=trace, error=True)
        finally:
            call["elapsed_ms"] = round((time_module.monotonic() - started) * 1000, 1)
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
        when = (_readable_date(occurrence["start_date"])
                if occurrence.get("start_date") else "date unknown")
        if occurrence.get("start_time"):
            when += " " + occurrence["start_time"]
        title = occurrence.get("title") or "Untitled"
        location = occurrence.get("display_location")
        suffix = f" — {location}" if location and location != "Location not published" else ""
        position = occurrence.get("display_occurrence_index")
        prefix = f"row {position}: " if type(position) is int else ""
        return f"{prefix}“{title}” — {when}{suffix}"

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
        # Tests and older in-memory sessions may contain rows without display
        # grouping metadata. Treat each such row as its own single-occurrence
        # card; production rows carry exact metadata from flatten_occurrences.
        candidates = [
            dict(item,
                 display_card_index=item.get("display_card_index") or index,
                 display_card_occurrence_count=item.get("display_card_occurrence_count") or 1)
            for index, item in enumerate(candidates, start=1)
        ]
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

        event_position = _event_position_reference(lower)
        if event_position is not None:
            card_matches = [item for item in filtered
                            if item.get("display_card_index") == event_position]
            if len(card_matches) == 1:
                return card_matches[0], card_matches
            return None, card_matches

        positioned = _position_resolution(filtered, lower)
        if positioned is not None:
            return positioned

        selected, reference_matches = self._reference_match(
            target, filtered, lambda item: item)
        if reference_matches is not None:
            return selected, reference_matches

        if not _reference_parts(target) and session.selected_occurrence_id is not None:
            remembered = [item for item in filtered
                          if item.get("event_id") == session.selected_occurrence_id]
            if len(remembered) == 1:
                return remembered[0], remembered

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

        session.selected_occurrence_id = occurrence["event_id"]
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

    def _result_message(self, query, filters, result, offer, soft_borough=None):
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
        if soft_borough:
            message += (f" Results are ranked to favor {soft_borough} (a "
                        "flexible preference, not a hard filter), so matches "
                        "from other boroughs can appear.")
        notes = _diagnostic_notes(
            result, exclude={offer["diagnostic"]} if offer and offer.get("diagnostic") else ())
        if notes:
            message += " Note: " + "; ".join(notes) + "."
        if not events and not notes:
            message += (" That doesn't mean nothing matching exists in NYC — "
                        "the catalog and checks are bounded.")
        if offer:
            message += " " + offer["question"]
        elif not events:
            message += (" You can ask me to relax a specific requirement — "
                        "for example “relax the borough requirement” — "
                        "for date, time, borough, attendance, travel, or setting.")
        return message

    @staticmethod
    def _reply(message, *, trace=None, needs_clarification=False,
               applied=None, events=None, diagnostics=None, relaxation=None,
               proposal=None, preferences=None, feedback=None,
               travel_weather=None, error=False):
        return {
            "message": clean_reply_text(message),
            "needs_clarification": needs_clarification,
            "applied": applied,
            "events": events or [],
            "diagnostics": diagnostics,
            "relaxation": relaxation,
            "proposal": proposal,
            "preferences": preferences,
            "feedback": feedback,
            "travel_weather": travel_weather,
            "error": error,
            "trace": trace or {"tool_calls": [], "model_calls": 0},
        }
