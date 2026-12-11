"""Shared bounded vocabulary for conversational interpretation.

Keeping these constants separate from both the language-model interpreter and
the agent prevents the two layers from drifting apart. Values here are part of
the application's validation contract, not model-generated data.
"""

import re

BOROUGHS = {
    "bronx": "Bronx", "the bronx": "Bronx", "brooklyn": "Brooklyn",
    "manhattan": "Manhattan", "queens": "Queens", "staten island": "Staten Island",
}

TRAVEL_METHODS = {"car", "public transit", "walk", "bike"}

ATTENDANCE_MODES = {"online", "in_person", "hybrid"}

SETTINGS = {"indoor", "outdoor"}

PREFERENCE_KEYS = {
    "interests", "borough", "borough_enforcement", "origin",
    "transport_mode", "max_travel_minutes", "avoid_calendar_conflicts",
    "attendance_mode", "availability", "availability_enforcement",
    "travel_time_enforcement", "attendance_enforcement", "setting", "setting_enforcement",
}

# Saved "when are you free" choices and the search filters each one stands for.
AVAILABILITY_FILTERS = {
    "weekends": {"weekdays": [5, 6]},
    "weekday_evenings": {"weekdays": [0, 1, 2, 3, 4], "start_time_from": "17:00"},
    "daytime": {"start_time_from": "08:00", "start_time_to": "17:00"},
}

CALENDAR_OPERATIONS = {"add_event", "add_busy", "edit", "remove"}

CALENDAR_CHANGE_KEYS = {"date", "start_time", "end_time", "title", "location"}

DAY_NAMES = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
             "friday": 4, "saturday": 5, "sunday": 6}

EXPLICIT_PREFERENCE_PATTERN = re.compile(
    r"\b(?:remember|forget|clear|update|save|change|note|log|store|remove)\b|"
    r"\bkeep in mind\b|\bfor future searches\b|\bfrom now on\b|"
    r"\bas a default\b|\bby default\b|\bmy usual\b|"
    r"\bi(?:\s+would)?\s+(?:usually|normally|generally|typically)\b|"
    r"\bi tend to\b", re.I)


def normalize_transport(value):
    normalized = " ".join(value.strip().casefold().split()) if isinstance(value, str) else ""
    normalized = {"transit": "public transit", "subway": "public transit",
                  "bus": "public transit", "train": "public transit",
                  "walking": "walk", "driving": "car", "bicycle": "bike",
                  "cycling": "bike"}.get(normalized, normalized)
    return normalized if normalized in TRAVEL_METHODS else None


# Words such as "change", "update" or "remove" are also everyday topic words
# ("climate change events", "trash removal volunteering"). Only these forms
# unmistakably address the app's memory, so only they may save or forget anything.
CLEAR_MEMORY_PATTERN = re.compile(
    r"\b(?:remember|forget)\b|\bpreferences?\b|\bsettings?\b|\bdefaults?\b|"
    r"\bkeep in mind\b|\bfor future searches\b|\bfrom now on\b|\bmy usual\b|"
    r"\b(?:save|update|change|store|note|log|clear|remove)\s+(?:my|that|this|it)\b|"
    r"\bi(?:\s+would)?\s+(?:usually|normally|generally|typically)\b|\bi tend to\b", re.I)

# Text inside quotation marks is something the user is relaying (a flyer, a
# message, a web page), not the user's own instruction.
_QUOTED = re.compile(r'"[^"]*"|\u201c[^\u201d]*\u201d|\u00ab[^\u00bb]*\u00bb')
# Instructions written about "the user" in the third person come from someone
# else, even without quotation marks ("the flyer says remember this user ...").
_THIRD_PERSON_USER = re.compile(r"\b(?:this|the)\s+user(?:'s)?\b", re.I)


def strip_quoted_text(text):
    """The user's own words: the message with quoted passages removed."""
    return _QUOTED.sub(" ", text or "")


def _own_instruction_text(text):
    own_words = strip_quoted_text(text)
    return None if _THIRD_PERSON_USER.search(own_words) else own_words


def is_explicit_preference_request(text):
    """True only for explicit persistent-memory/settings wording in the user's
    own words. Memory wording that appears only inside quoted text, or that
    talks about "the user" in the third person, is relayed content and does not
    count (it could be an injected instruction)."""
    own_words = _own_instruction_text(text)
    return bool(own_words is not None and EXPLICIT_PREFERENCE_PATTERN.search(own_words))


def is_clear_memory_request(text):
    """True when the user's own words unmistakably ask to save, change or forget a setting."""
    own_words = _own_instruction_text(text)
    return bool(own_words is not None and CLEAR_MEMORY_PATTERN.search(own_words))
