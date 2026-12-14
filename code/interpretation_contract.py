"""Validation contract for model-produced interpretations.

The language model may propose structured intent, but this module is the only
place where that intent is normalized and admitted to the trusted backend. It
also centralizes the small persistent-preference schema shared by chat and the
preferences API.
"""

from datetime import date, time
from math import isfinite

from conversation_terms import (ATTENDANCE_MODES, AVAILABILITY_FILTERS, BOROUGHS,
                                CALENDAR_CHANGE_KEYS, CALENDAR_OPERATIONS,
                                PREFERENCE_KEYS, SETTINGS,
                                normalize_transport)
from conversation_text import (_explicit_entry_number,
                               _explicit_event_number, _position_reference)
from event_retrieval import EventFilters
from style_policy import is_appropriate_heading


class InterpretationError(ValueError):
    """The model output failed structural or semantic validation."""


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

FILTER_KEYS = {f for f in EventFilters.__dataclass_fields__}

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


def validate_preference_updates(raw):
    """Validate the documented persistent preference schema.

    Schema: interests=[strings]; borough=NYC borough;
    borough_enforcement="prefer" (flexible default) or "only" (hard filter);
    origin=place text; transport_mode=car/public transit/walk/bike;
    max_travel_minutes=nonnegative number; avoid_calendar_conflicts=boolean;
    attendance_mode="in_person" or "online"; availability=weekends/weekday_evenings/daytime.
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
        elif key in {"borough_enforcement", "availability_enforcement",
                     "travel_time_enforcement", "attendance_enforcement", "setting_enforcement"}:
            _require(isinstance(value, str) and value in {"prefer", "only"},
                     f"{key} must be prefer or only")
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
        elif key == "attendance_mode":
            _require(value in {"in_person", "online"},
                     "attendance_mode must be in_person or online")
            out[key] = value
        elif key == "setting":
            _require(isinstance(value, str) and value in SETTINGS, "setting must be indoor or outdoor")
            out[key] = value
        elif key == "availability":
            _require(value in AVAILABILITY_FILTERS,
                     "availability must be weekends, weekday_evenings, or daytime")
            out[key] = value
    for mode, preference in (
        ("borough_enforcement", "borough"),
        ("availability_enforcement", "availability"),
        ("travel_time_enforcement", "max_travel_minutes"),
        ("attendance_enforcement", "attendance_mode"),
        ("setting_enforcement", "setting"),
    ):
        if mode in out:
            _require(preference in out, f"{mode} requires a {preference} update")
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


HEADING_MAX = 80


def _valid_heading(value):
    """A short display label for a results list. It is shown as plain text and
    never used as a filter, so a malformed one is dropped rather than refused."""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split()).strip(" \"'“”‘’")
    if not text or len(text) > HEADING_MAX or not is_appropriate_heading(text):
        return None
    return text[0].upper() + text[1:]


def _validate_control(raw):
    _require(isinstance(raw, dict), "control must be an object")
    op = raw.get("operation")
    _require(isinstance(op, str), "control operation must be a string")
    fields = {
        "reset_conversation": set(), "undo_calendar": set(), "redo_calendar": set(),
        "confirm_calendar": set(), "cancel": {"workflow"}, "set_tone": {"tone"},
        "select_event": {"target"}, "event_detail": {"target", "event_fact"},
        "continue_calendar": {"target", "end_time", "duration_minutes"},
        "continue_travel_weather": {"target", "origin", "method", "departure_time",
                                    "attendance", "destination", "event_fact"},
        "continue_preference": {"enforcement"},
    }
    _require(op in fields and not (set(raw) - fields[op] - {"operation"}),
             "unsupported control operation or fields")
    out = {"operation": op}
    choices = {
        "workflow": {"calendar", "travel_weather", "preferences", "relaxation", "search", "all"},
        "tone": {"neutral", "concise", "friendly", "formal"},
        "attendance": {"in_person", "remote"},
        "enforcement": {"prefer", "only"},
        "event_fact": {"start", "location", "duration"},
    }
    for key in fields[op] & raw.keys():
        value = raw[key]
        if key == "duration_minutes":
            _require(type(value) in (int, float) and 0 < value <= 1440,
                     "calendar duration must be more than zero and at most one day")
        elif key == "end_time":
            value = _valid_time(value, "calendar end time")
        elif key == "method":
            _require(isinstance(value, str), "travel method must be a string")
            value = normalize_transport(value)
            _require(value is not None, "unsupported travel method")
        else:
            value = _optional_str(value, key)
            _require(bool(value) and len(value) <= 512, f"{key} must be a short string")
            if key in choices:
                _require(value in choices[key], f"unsupported {key}")
        out[key] = value
    _require(op != "set_tone" or "tone" in out, "set_tone requires a tone")
    _require(op != "select_event" or "target" in out, "select_event requires a target")
    _require(op != "event_detail" or "event_fact" in out, "event_detail requires a fact")
    if op == "continue_calendar":
        _require(len(out) == 2, "continue_calendar requires one answer")
    if op == "continue_travel_weather":
        _require(len(out) > 1, "continue_travel_weather requires an answer")
        for key in ("target", "attendance", "destination", "event_fact"):
            _require(key not in out or len(out) == 2, f"{key} must be the only answer")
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
               "travel_weather", "tasks", "heading", "control", "interest_mode"}
    _require(not (set(raw) - allowed), "interpretation has unsupported fields")
    action = raw.get("action")
    _require(isinstance(action, str) and action in {
        "search", "clarify", "message", "preferences", "calendar", "feedback",
        "travel_weather", "multi", "control"},
             "unsupported action")
    if action == "control":
        _require(set(raw) == {"action", "control"}, "control actions take only a control object")
        return {"action": "control", "control": _validate_control(raw.get("control"))}
    _require("control" not in raw, "control field requires action=control")
    if action == "multi":
        raw_tasks = raw.get("tasks")
        _require(isinstance(raw_tasks, (list, tuple)) and 2 <= len(raw_tasks) <= 3,
                 "multi requires two or three tasks")
        _require(all(isinstance(task, dict) and "tasks" not in task
                     for task in raw_tasks),
                 "multi tasks must be non-nested objects")
        tasks = [validate_interpretation(task) for task in raw_tasks]
        actions = [task["action"] for task in tasks]
        _require(not ({"multi", "control"} & set(actions)), "multi cannot contain multi or control tasks")
        _require(len(actions) == len(set(actions)),
                 "multi may contain at most one task of each action type")
        return {"action": "multi", "tasks": tasks, "reset": False,
                "query": None, "clarify": None, "message": None,
                "filter_updates": {}, "remove_filters": set(), "travel": {},
                "relaxation": None, "soft": [], "preference_updates": {},
                "preference_clears": [], "calendar": None, "feedback": None,
                "travel_weather": None, "heading": None}
    _require(raw.get("tasks") is None, "tasks require action=multi")
    out = {"action": action, "reset": bool(raw.get("reset", False)),
           "query": _optional_str(raw.get("query"), "query"),
           "clarify": _optional_str(raw.get("clarify"), "clarify"),
           "message": _optional_str(raw.get("message"), "message"),
           "filter_updates": {}, "remove_filters": set(), "travel": {},
           "relaxation": raw.get("relaxation"), "soft": [],
           "heading": _valid_heading(raw.get("heading"))}
    relaxation = out["relaxation"]
    _require(relaxation is None or (isinstance(relaxation, str) and relaxation in {"accept", "decline"}),
             "relaxation must be accept or decline")
    if relaxation == "accept":
        _require(action == "search", "accepting a relaxation requires action=search")
    elif relaxation == "decline":
        _require(action in {"search", "message"}, "declining a relaxation requires search or message")
    if action == "clarify":
        _require(out["clarify"], "clarify action requires a clarification question")
    if action == "message":
        _require(out["message"], "message action requires message text")

    updates = raw.get("filter_updates") or {}
    _require(isinstance(updates, dict), "filter_updates must be an object")
    for name, value in updates.items():
        _require(name in FILTER_VALIDATORS, f"unsupported filter: {name}")
        _require(value is not None,
                 f"use remove_filters to clear {name}")
        out["filter_updates"][name] = FILTER_VALIDATORS[name](value)

    removals = raw.get("remove_filters") or []
    _require(isinstance(removals, (list, tuple))
             and all(isinstance(n, str) for n in removals),
             "remove_filters must be an array of filter names")
    for name in removals:
        _require(name in FILTER_KEYS or name == "all",
                 f"cannot remove unsupported filter: {name}")
    if "all" in removals:
        _require(action == "search" and len(removals) == 1,
                 'use remove_filters=["all"] by itself for a search')
        out["reset"] = False
        out["remove_filters"] = FILTER_KEYS - out["filter_updates"].keys()
    else:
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
    interest_mode = raw.get("interest_mode", "append")
    _require(isinstance(interest_mode, str) and interest_mode in {"append", "replace"},
             "interest_mode must be append or replace")
    if action == "preferences":
        out["interest_mode"] = interest_mode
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
    interest_hint). See the preference-key table in docs/api.md.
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
    if (prefs.get("travel_time_enforcement") != "prefer"
            and type(minutes) in (int, float) and isfinite(minutes) and minutes >= 0):
        filters["max_travel_minutes"] = minutes
    if prefs.get("avoid_calendar_conflicts") is True:
        filters["avoid_calendar_conflicts"] = True
    if (prefs.get("attendance_enforcement") != "prefer"
            and prefs.get("attendance_mode") in {"in_person", "online"}):
        filters["attendance_mode"] = prefs["attendance_mode"]
    if prefs.get("setting_enforcement") == "only" and prefs.get("setting") in SETTINGS:
        filters["setting"] = prefs["setting"]
    if prefs.get("availability_enforcement") != "prefer":
        for name, value in AVAILABILITY_FILTERS.get(prefs.get("availability"), {}).items():
            filters[name] = list(value) if isinstance(value, list) else value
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
