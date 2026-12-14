"""Conversational agent orchestration for the NYC civic event catalog.

The agent interprets one user turn at a time, merges approved preferences from
the UserStore, invokes bounded backend tools, and formats grounded responses.
Validation lives in interpretation_contract.py; travel/weather, preference,
feedback, and calendar-preview workflows live in the focused agent_* modules.
The model never sees publisher content, private calendar rows, approval
tokens, or database access. Calendar proposals stop at backend previews; only
the trusted UI confirmation path can commit them.
"""

import concurrent.futures
from contextvars import copy_context
from dataclasses import dataclass, field
from datetime import date, datetime
from difflib import SequenceMatcher
import json
import re
import sqlite3
import time as time_module
import uuid

from agent_calendar import CalendarWorkflow
from agent_preferences import PreferenceFeedbackWorkflow
from agent_travel_weather import TravelWeatherWorkflow
from conversation_terms import AVAILABILITY_FILTERS, BOROUGHS, PREFERENCE_KEYS, SETTINGS
from conversation_text import (_borough_exclusions, _compact_reference,
                               _corrected_borough_fragment,
                               _event_position_reference,
                               _explicit_borough_requirements,
                               _explicit_citywide_request,
                               _explicit_event_number, _explicit_id_resolution,
                               _filter_reference_times, _generic_browse_request,
                               _informational_calendar_question,
                               _mentions_borough, _plain_lower,
                               _position_reference, _position_resolution,
                               _reference_parts,
                               _start_over_request, _stemmed_tokens,
                               _undo_calendar_request)
import day_times
from event_retrieval import BROWSE_ALL_QUERY, NY, phrase
from interpretation_contract import (InterpretationError, preference_defaults,
                                     validate_interpretation,
                                     validate_preference_updates)
from rule_interpreter import MONTH_DAY, SLASH_DATE, RuleInterpreter, explicit_filter_removal
from response_formatting import (_diagnostic_notes, _filters_text,
                                 _readable_date, _redacted_interpretation_value,
                                 _relaxation_offer, _soft_borough_from_texts,
                                 event_card, flatten_occurrences, results_heading)
from style_policy import (CHAT_APPROVAL_MESSAGE, NEVER_MIND_MESSAGE, START_OVER_MESSAGE,
                          clean_reply_text, is_tone_override_request,
                          is_appropriate_heading)
from tools import get_travel_time, get_weather_forecast, search_stage_reporter

MAX_MODEL_CALLS = 2  # one interpretation plus a single corrective retry
# NOTE: this counts only distinct interpretation *attempts* made by this
# agent for one user turn (the loop in _interpret() below). It does NOT
# count Gemini key rotation or transient-HTTP retries performed underneath
# a single attempt (see gemini_keys.call_with_rotation and the retry loops
# in gemini_client.py / gemini_interpreter.py) — those are transport-level
# and invisible here. If every configured key is exhausted,
# gemini_keys.NoKeyAvailable propagates out of self.interpreter(context)
# like any other interpreter failure and is caught by the existing
# `except Exception` below, which converts it to InterpreterUnavailable; no
# special-casing is needed for it.
MAX_HISTORY = 10
LIMITED_MODE_NOTE = ("(Limited mode: the language model is busy, so a simpler backup "
                     "reader handled this message and may misread complex requests.)")

# --- Deterministic backstops for facts in the user's own words ---------------
# Added after live Gemini evaluation showed the model sometimes guessed or
# mis-mapped values the user stated plainly.
_DAY_NUMBERS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
                "friday": 4, "saturday": 5, "sunday": 6}
_DAY_NAME = re.compile(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)s?\b", re.I)
_NEGATION = re.compile(
    r"\b(?:not|no longer|except|other than|instead of|rather than|anymore|any more|cannot)\b"
    r"|n['\u2019]t\b", re.I)
_REPLACEMENT_WORDS = re.compile(
    r"\b(?:instead|following|next|how about|what about|try|move it to|switch to)\b", re.I)
_VAGUE_TIME = re.compile(
    r"\b(?:after work|after (?:i|we) (?:get off|finish|leave) work|after school|(?:not |nothing )?too late|(?:not |nothing )?too early|"
    r"later in the day|sometime later)\b", re.I)
_CLOCK_TIME = re.compile(
    r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b|\b\d{1,2}:\d{2}\b|\b(?:noon|midnight)\b", re.I)
_ENTERTAINMENT = re.compile(
    r"\b(?:bar|bars|trivia|concerts?|nightlife|night ?clubs?|clubbing|parties|party|"
    r"movies?|films?|comedy shows?|happy hours?|raves?|sports games?|dj sets?)\b", re.I)
_CIVIC_WORDS = re.compile(
    r"\b(?:volunteer\w*|clean\w*|civic|community|meetings?|board|hearings?|town halls?|"
    r"forums?|workshops?|mutual aid|pantr\w*|food bank|tutor\w*|garden\w*|"
    r"fundrais\w*|benefit|charity|advocacy|voter|rally|protest)\b", re.I)
OUT_OF_SCOPE_ENTERTAINMENT = (
    "I can only help with NYC civic and community engagement events, such as "
    "volunteering, public meetings, cleanups, and workshops, so I can't look up "
    "nightlife or entertainment. Would you like me to look for community events instead?")
_EITHER_BOROUGH = re.compile(r"\beither borough\b", re.I)
_TRAVEL_ORIGIN = re.compile(
    r"\b(?:from|starting from|leaving from)\s+(.+?)"
    r"(?=\s+(?:by|via|using|within|this|next|on|in)\b|[,;.!?]|$)", re.I)
_ASKS_FOR_INFO = re.compile(
    r"\bwhich (?:event|one|occurrence|day|borough|time|of these|of them)\b"
    r"|\bplease (?:specify|clarify|provide|tell me|let me know (?:which|what|where|when))\b"
    r"|\bcould you (?:please )?(?:clarify|specify|provide|tell me|let me know)\b"
    r"|\bcan you (?:please )?(?:clarify|specify|tell me)\b", re.I)
_JUST_AN_OFFER = re.compile(
    r"\b(?:anything else|would you like me to|do you want me to|can i help|shall i|"
    r"let me know if|how can i (?:help|assist)|what can i (?:help|do))\b", re.I)
# A trailing question only counts as a clarification when it asks for a missing
# detail. Open invitations such as "What are you looking for today?" after a
# greeting stay ordinary messages.
_MISSING_DETAIL = re.compile(
    r"\b(?:which|where|what time|what day|when|starting|location|origin|specify|"
    r"clarify|proceed|what would you like to (?:do|know))\b", re.I)
_ASKS_WHICH_EVENT = re.compile(
    r"\bwhich (?:event|one|occurrence)\b|\bwhat event\b|\brefer(?:ring)? to\b", re.I)
_TRAVEL_WORDS = re.compile(
    r"\b(?:how long|get there|getting there|commute|travel|subway|train|bus|bike|walk|"
    r"drive|far)\b", re.I)
_WEATHER_WORDS = re.compile(r"\b(?:weather|rain|snow|cold|hot|forecast|temperature)\b", re.I)
_REFERENCE_WORDS = re.compile(
    r"\b(?:there|it|that|this|that one|the (?:first|second|third|last) (?:one|event))\b", re.I)
_TRANSPORT_WORDS = (("subway", "public transit"), ("train", "public transit"),
                    ("bus", "public transit"), ("transit", "public transit"),
                    ("bike", "bike"), ("walk", "walk"), ("drive", "car"), ("car", "car"))
VAGUE_TIME_QUESTION = ("What time works for you? For example, \u201cafter 6 pm\u201d "
                       "or \u201cbefore 8 pm\u201d.")
REJECTED_DAY_QUESTION = "Which day would work instead?"
EITHER_BOROUGH_QUESTION = "Which boroughs should I include?"
_LOCAL_WORDS = re.compile(r"\b(?:local|nearby|near me|close by|around here|in my area)\b", re.I)
LOCAL_QUESTION = ("Where are you starting from, or which borough or neighborhood "
                  "should I look in?")


def _named_displayed_event(session, text):
    """The one displayed occurrence whose title the user's short reply names."""
    words = re.sub(r"[^a-z0-9 ]", " ", (text or "").casefold()).split()
    if words[:1] == ["the"]:
        words = words[1:]
    if not words or len(words) > 8:
        return None
    phrase = " ".join(words)
    matches = {}
    for row in session.last_occurrences or []:
        title = " ".join(re.sub(r"[^a-z0-9 ]", " ", (row.get("title") or "").casefold()).split())
        if title and (phrase == title or phrase in title or title in phrase):
            matches.setdefault(title, row)
    return next(iter(matches.values())) if len(matches) == 1 else None


def _title_named_in(session, text):
    """The one displayed occurrence whose full title appears in the message."""
    plain = " ".join(re.sub(r"[^a-z0-9 ]", " ", (text or "").casefold()).split())
    matches = {}
    for row in session.last_occurrences or []:
        title = " ".join(re.sub(r"[^a-z0-9 ]", " ", (row.get("title") or "").casefold()).split())
        if title and f" {title} " in f" {plain} ":
            matches.setdefault(title, row)
    return next(iter(matches.values())) if len(matches) == 1 else None


def _replacement_weekdays(text):
    """An explicit 'any day except X' defines a fresh set of eligible days."""
    match = re.search(r"\b(?:any|every|all) days?\b[^,;.!?]*?\b"
                      r"(?:except(?: for)?|aside from|other than|but)\s+"
                      r"([a-z /,&]+?)[.!?]*$", text.strip().casefold())
    if not match:
        return None
    names = re.split(r"\s*(?:,\s*(?:and\s+)?|/|&|\band\b|\bor\b)\s*", match[1])
    excluded = set()
    for name in names:
        token = name.strip().rstrip("s")
        day = next((n for full, n in _DAY_NUMBERS.items()
                    if len(token) >= 3 and full.startswith(token)), None)
        if day is None:
            return None
        excluded.add(day)
    return tuple(sorted(set(range(7)) - excluded))


def _mentioned_weekdays(text):
    return {number for day, number in _DAY_NUMBERS.items()
            if re.search(r"\b(?:" + day + "|" + day[:3] + r")s?\b", text or "", re.I)}


_DATE_CUE = re.compile(
    r"(?:today|tomorrow|tonight|yesterday|weeks?|months?|years?|"
    r"holidays?|christmas|thanksgiving|halloween|easter|hanukkah|passover|"
    r"january|february|march|april|may|june|july|august|september|"
    r"october|november|december|spring|summer|fall|winter|autumn|"
    r"\d{1,2}(?:st|nd|rd|th)|20\d{2})|"
    r"(?:this|next|coming|following|upcoming)\s+(?:long\s+)?(?:weekend|wknd)",
    re.IGNORECASE,
)


def _preserve_recurring_weekends(text, interp, preferences):
    updates = interp["filter_updates"]
    removals = interp["remove_filters"]
    if interp["relaxation"]:
        return
    if (_mentioned_weekdays(text) or _DATE_CUE.search(text)
            or MONTH_DAY.search(text) or SLASH_DATE.search(text)):
        return

    recurring = re.search(r"(?:any|every|all) weekend[s]?", text, re.IGNORECASE)
    if recurring and not _NEGATION.search(text):
        updates.pop("date_from", None)
        updates.pop("date_to", None)
        updates["weekdays"] = (5, 6)
        removals.update(("date_from", "date_to"))
        removals.discard("weekdays")
        interp["heading"] = None
        return

    if (not preferences or preferences.get("availability") != "weekends"
            or not (updates.get("date_from") and updates.get("date_to"))):
        return
    start = date.fromisoformat(updates["date_from"])
    end = date.fromisoformat(updates["date_to"])
    if start.weekday() == 5 and (end - start).days == 1:
        # The model turned a saved recurring preference into a dated search.
        updates.pop("date_from")
        updates.pop("date_to")
        if set(updates.get("weekdays", ())) == {5, 6}:
            updates.pop("weekdays")
        removals.difference_update(("date_from", "date_to", "weekdays"))
        interp["heading"] = None


def _asks_user_for_info(message):
    """A model 'message' that actually asks the user for missing information."""
    message = (message or "").strip()
    if not message:
        return False
    if _ASKS_FOR_INFO.search(message):
        return True
    return (message.endswith("?") and bool(_MISSING_DETAIL.search(message))
            and not _JUST_AN_OFFER.search(message))
# How long occurrences from superseded searches stay referenceable. A user who
# saw a list and returns a few messages later to act on it can still refer to
# those rows by title or explicit ID. Free-form ordinal/position references stay
# scoped to the currently displayed results; a pending disambiguation can use a
# stable row label only because the backend explicitly offered that row.
EARLIER_OCCURRENCE_TURNS = 10
EARLIER_OCCURRENCE_CAP = 48

__all__ = [
    "Agent", "InterpretationError", "InterpreterUnavailable", "Session",
    "ToolTimeout", "event_card", "flatten_occurrences", "preference_defaults",
    "validate_interpretation", "validate_preference_updates", "PREFERENCE_KEYS",
]


# Today's picks: up to five saved interests, each ranked on its own, plus a broad civic mix.
PICKS_LIMIT = 24
PICKS_MAX_INTERESTS = 5
PICKS_BROAD_TOPICS = ("volunteer opportunities", "community meetings", "workshops")
DEFAULT_TRAVEL_METHOD = "public transit"
# Saved filters an empty search may offer to drop, most limiting first.
SAVED_FILTER_LABELS = (
    (("boroughs",), "borough"),
    (("attendance_mode",), "online or in-person choice"),
    (("setting",), "indoor or outdoor choice"),
    (("weekdays", "start_time_from", "start_time_to"), "free-time window"),
    (("max_travel_minutes",), "travel-time limit"),
    (("avoid_calendar_conflicts",), "rule to skip calendar overlaps"),
)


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
    # Rows from superseded result lists, stamped with the turn they were last
    # displayed. They keep title/ID references resolvable for a few turns after
    # a newer search replaces the visible mapping.
    earlier_occurrences: list = field(default_factory=list)
    last_lookup: dict | None = None  # session-only, never included in model context
    detail_options: list = field(default_factory=list)
    last_event_fact: str | None = None
    detail_card_target: str = ""
    selected_occurrence_id: int | None = None  # exact row most recently chosen in conversation/UI
    pending_calendar: dict | None = None   # unresolved proposal state; no private details in snapshot
    pending_preview: dict | None = None    # preview_id/action only; never an approval token
    recent_calendar_id: int | None = None
    pending_preference: dict | None = None # ambiguous persistent update awaiting prefer/only clarification
    pending_travel_weather: dict | None = None  # unresolved standalone lookup; no provider payloads
    history: list = field(default_factory=list)  # [{"user":..., "assistant":...}]
    turn_index: int = 0
    filter_provenance: dict = field(default_factory=dict)  # filter -> {source, turn}
    heading: str | None = None  # the interpreter's label for the current results, if it gave one
    tone: str = "neutral"

    def snapshot(self):
        """State shared with the interpreter. Contains no publisher content."""
        return {
            "query": self.query,
            "heading": self.heading,
            "tone": self.tone,
            "filters": self.filters,
            "travel": self.travel,
            "soft_preferences": self.soft_preferences,
            "citywide": self.citywide,
            "disabled_defaults": sorted(self.disabled_defaults),
            "filter_provenance": self.filter_provenance,
            "pending_clarification": self.pending_clarification,
            "pending_relaxation": self.pending_relaxation,
            "has_pending_calendar_preview": self.pending_preview is not None,
            "recent_confirmed_calendar_entry": self.recent_calendar_id is not None,
            "pending_preference_state": (
                self.pending_preference.get("state") if self.pending_preference else None),
            "last_event_count": len(self.last_event_ids),
            # Whether an event is currently selected (no publisher content):
            # lets the model pass "that"/"there"/"it" through as the target.
            "last_event_fact": self.last_event_fact,
            "has_selected_event": self.selected_occurrence_id is not None,
            "pending_calendar_state": (
                self.pending_calendar.get("state") if self.pending_calendar else None),
            "pending_travel_weather_state": (
                self.pending_travel_weather.get("state") if self.pending_travel_weather else None),
        }


class Agent(TravelWeatherWorkflow, PreferenceFeedbackWorkflow, CalendarWorkflow):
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
        self.offline_rules = isinstance(interpreter, RuleInterpreter)
        self.calendar_tools = calendar_tools
        self.now = now or (lambda: datetime.now(NY))
        self.model_calls = max(1, model_calls)
        self.travel_time = travel_time or get_travel_time
        self.weather_forecast = weather_forecast or get_weather_forecast
        self.tool_timeout = tool_timeout

    def new_session(self):
        return Session()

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
        if trace.get("degraded") and not response.get("error"):
            # Tell the user this turn was read by the backup reader.
            response["message"] = f"{response['message']}\n\n{LIMITED_MODE_NOTE}"
            response["degraded"] = True
        if trace.get("controls"):
            response["controls"] = trace["controls"]
        trace["elapsed_ms"] = round((time_module.monotonic() - started) * 1000, 1)
        if response.get("needs_clarification"):
            trace["termination"] = "clarification_required"
        elif response.get("proposal"):
            trace["termination"] = "approval_required"
        elif response.get("error"):
            trace["termination"] = "recoverable_error"
        else:
            trace["termination"] = "completed"
        # Keep publisher descriptions out of subsequent interpreter prompts.
        history_reply = ("Displayed a summary of the requested event."
                         if trace.get("workflow") == "event_summary" else response["message"])
        session.history.append({"user": text, "assistant": history_reply})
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
        session.recent_calendar_id = None
        session.query = None
        session.heading = None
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
        session.earlier_occurrences = []
        session.selected_occurrence_id = None
        session.detail_options = []
        session.last_lookup = None
        session.last_event_fact = None
        session.detail_card_target = ""
        session.history = []
        session.tone = "neutral"

    followup_version = "cards-v7"

    def _describe_card(self, session, rows, trace):
        row = rows[0]
        trace["workflow"] = "event_summary"
        session.selected_occurrence_id = row["event_id"] if len(rows) == 1 else None
        session.last_lookup = None
        session.last_event_fact = None
        session.detail_options = [r["event_id"] for r in rows] if len(rows) > 1 else []
        lines = [row.get("title") or "Untitled event"]
        if row.get("organizer"):
            lines.append("Hosted by " + row["organizer"])
        description = " ".join((row.get("description") or "").split())
        lines.append((description if len(description) <= 360 else
                      description[:357].rsplit(" ", 1)[0] + "…") or "No description is listed.")
        if len(rows) > 1:
            lines.append(self._shift_choices(rows, omit_title=True))
        else:
            if row.get("display_location"):
                lines.append(row["display_location"])
            lines.append(self._shift_time(row))
        return self._reply("\n".join(lines), trace=trace)

    def _card_followup(self, session, words, trace):
        rows = session.last_occurrences
        if not rows:
            return None

        def position(value):
            return int(value) if value.isdigit() else _event_position_reference(value + " event")

        def card(index):
            return [r for i, r in enumerate(rows, 1) if (r.get("display_card_index") or i) == index]

        pending = [r for r in rows if r["event_id"] in session.detail_options]
        # A slot number is local to the most recently selected card.
        correction = re.sub(r"^(?:sorry[, ]+|actually[, ]+|i mean[t]? |what about |how about |and )+", "", words)
        correction = re.sub(r"[, ]+(?:actually|instead|please)$", "", correction)
        choice = re.fullmatch(
            r"(?:(?:the )?(\w+) (?:event|one|card|listing)[, ]+)?"
            r"(?:the )?(?:(option|slot|shift) |#)?(\w+)(?: (time(?: ?slot)?|shift|option|slot|one))?", correction)
        selected_row = next((r for r in rows if r["event_id"] == session.selected_occurrence_id), None)
        if choice and position(choice[3]) is not None:
            explicit_slot = choice[2] or (choice[4] and choice[4] != "one")
            options = card(position(choice[1])) if choice[1] else pending
            # After a pick, keep numeric corrections scoped to that recurring card.
            # Explicit event ordinals still use the global card list.
            numeric = choice[3].isdigit() and not choice[4]
            if not options and selected_row and (explicit_slot or numeric):
                index = selected_row.get("display_card_index")
                siblings = card(index) if index else []
                if len(siblings) > 1:
                    options = siblings
            if options:
                number = position(choice[3])
                if not 1 <= number <= len(options):
                    return self._reply(self._shift_choices(options), trace=trace, needs_clarification=True)
                row = options[number-1]
                session.selected_occurrence_id = row["event_id"]
                session.detail_options = []
                session.detail_card_target = ""
                previous = session.last_lookup
                if previous and selected_row and previous["event_id"] == selected_row["event_id"] and not choice[1]:
                    request = dict(previous, event_id=row["event_id"])
                    reply = self._handle_travel_weather(session, request, "", trace)
                    reply["message"] = clean_reply_text(self._shift_time(row) + "\n" + reply["message"])
                    return reply
                if session.last_event_fact and not choice[1]:
                    return self._execute_control(session, dict(operation="event_detail",
                        event_fact=session.last_event_fact), trace)
                return self._describe_card(session, [row], trace)

        if re.fullmatch(r"(?:(?:can|could|would) you |please )?(?:tell me more|more details|more info|"
                        r"what (?:would i|will i|do i) do there|what does it involve)(?: please)?", words):
            words = "tell me more about it"
        overview = re.fullmatch(
            r"(?:(?:can|could|would) you |please )?(?:tell me (?:more )?about|describe|what is|what's|"
            r"give me (?:a )?(?:summary of|details (?:on|about))) "
            r"(?:the )?(?:(?!this |that )(\w+) (\w+)|((?:it|that|this)(?: one| event)?|event))(?: about)?", words)
        if not overview:
            return None
        if overview[1] and not overview[3]:
            number = position(overview[1])
            if number is None or not (overview[2] in {"one","result","listing","card"} or
                                      day_times.close_word(overview[2], "event")):
                return None
            selected = card(number)
        else:
            selected = [r for r in rows if r["event_id"] == session.selected_occurrence_id]
            if not selected:
                selected = pending or (rows if len(card(1)) == len(rows) else [])
        if not selected:
            return self._reply("Which displayed event do you mean?", trace=trace, needs_clarification=True)
        session.detail_card_target = (f"event {number}" if overview[1] else session.detail_card_target) if len(selected) > 1 else ""
        return self._describe_card(session, selected, trace)

    def _apply_schedule(self, session, text, trace, pending, rules):
        update = validate_interpretation({"action": "search", "remove_filters": [
            "weekdays", "start_time_from", "start_time_to"]})
        combined = list(pending.get("other_rules", []))
        for rule in rules:
            if rule not in combined:
                combined.append(rule)
        update["filter_updates"]["day_times"] = combined
        if pending.get("other_rules"):
            span = dict(session.filters)
            day_times.cover_days(span, update["filter_updates"]["day_times"])
            if span.get("date_to") != session.filters.get("date_to"):
                update["filter_updates"]["date_to"] = span["date_to"]
        self._apply_search_state(session, text, update)
        if pending.get("ask_travel_next"):
            kind = pending["ask_travel_next"]
            question = ("Where will you be starting from for this search?" if kind == "nearby_origin"
                        else "How many minutes are you willing to travel?")
            session.pending_clarification = {"kind": kind, "question": question}
            return self._reply(question, trace=trace, needs_clarification=True)
        session.pending_clarification = None
        return self._search(session, trace)

    def _dispatch(self, session, text, trace):
        # Normalize common daypart typos before both interpretation and validation.
        text = day_times.normalize_periods(day_times.normalize_comparisons(text))
        # Answer common card questions directly, including during unrelated workflows.
        words = _plain_lower(text).strip(" ?!.")
        schedule = session.filters.get("day_times") or []
        schedule_question = (re.match(r"^(?:what|which)\b", words)
                             and re.search(r"\bfilters?\b", words)
                             and any(day_times.close_word(word, "time") for word in words.split())
                             and not re.search(r"\b(?:change|add|remove|drop|set|instead)\b", words))
        if schedule and schedule_question:
            span = " to ".join(dict.fromkeys(str(session.filters[k]) for k in ("date_from", "date_to")
                                             if session.filters.get(k)))
            return self._reply((span + " · " if span else "") + day_times.describe(schedule) + ".", trace=trace)
        addition = day_times.schedule_addition(words, _DAY_NUMBERS) if schedule else None
        if (schedule and not session.pending_clarification and not addition
                and re.search(r"\b(?:add|include|also|too|as well|plus)\b", words)
                and re.search(r"\bor\b", words)
                and not re.search(r"\b(?:too early|too late|after work|travel|weather|near|except|exclude)\b", words)
                and not _mentions_borough(words)
                and not re.search(r"\b(?:instead|replace|only|remove|except|calendar|not)\b", words)):
            alternatives = day_times.day_rules(words, _mentioned_weekdays)
            if alternatives:
                return self._apply_schedule(session, text, trace, {"other_rules": list(schedule)}, alternatives)
        if addition and not session.pending_clarification:
            name, value = addition
            day = _DAY_NUMBERS[name]
            if not value and any(day in rule["days"] for rule in schedule):
                question = f"{name.title()} is already included. What other time should I add?"
                session.pending_clarification = dict(kind="time_cutoff", question=question,
                    days=[day], field="start", op="from", other_rules=list(schedule), added_day=True)
                return self._reply(question, trace=trace, needs_clarification=True)
            if value:
                op = value.split()[0]
                op = op if op in {"after", "before", "by", "from"} else "from"
                slot = dict(kind="time_cutoff", days=[day], field="start", op=op,
                            other_rules=list(schedule), added_day=True)
                bare = re.fullmatch(r"(?:after|before|by|from) (1[0-2]|[1-9])(?::([0-5]\d))?", value)
                if not bare:
                    rules, _ = day_times.answer_cutoffs(value, [slot], _mentioned_weekdays)
                    if rules:
                        return self._apply_schedule(session, text, trace, slot, rules)
                question = f"What time on {name.title()}? Please include AM or PM."
                if bare:
                    slot["hour"] = value.split()[1]
                    question = f"Do you mean {slot['hour']} AM or PM on {name.title()}?"
                session.pending_clarification = dict(slot, question=question)
                return self._reply(question, trace=trace, needs_clarification=True)
            bounds = {(rule["field"], rule["op"]) for rule in schedule if rule["op"] != "any"}
            if len(bounds) != 1 or any(op in {"morning", "afternoon", "evening"} for _, op in bounds):
                question = f"What time works on {name.title()}? Morning, afternoon, evening, or anytime?"
                session.pending_clarification = dict(kind="time_cutoff", question=question,
                    days=[day], field="start", op="from", other_rules=list(schedule), added_day=True)
                return self._reply(question, trace=trace, needs_clarification=True)
            if len(bounds) == 1:
                field, op = bounds.pop()
                latest = op in {"before", "by"}
                label = "latest" if latest else "earliest"
                question = (f"What's the {label} {field} time for {name.title()}, "
                            "or is any time fine?")
                session.pending_clarification = dict(
                    kind="time_cutoff", question=question, days=[day], field=field,
                    op="by" if latest else "from", other_rules=list(schedule), added_day=True)
                return self._reply(question, trace=trace, needs_clarification=True)
        if not (session.pending_calendar or session.pending_travel_weather or session.pending_clarification):
            detail = self._card_followup(session, words, trace)
            if detail is not None:
                return detail
        pending_trip = session.pending_travel_weather or {}
        if re.fullmatch(r"(?:(?:option|row) *|#)?\d+", words):
            if pending_trip.get("state") == "choose_occurrence":
                return self._answer_pending_travel_weather(session, words, trace, answer={"target":words})
            if (session.pending_calendar or {}).get("state") == "choose_event":
                return self._answer_pending_calendar(session, words, trace, answer={"target":words})
        if pending_trip.get("state") == "attendance" and words in {
                "remote", "remotely", "online", "virtual", "in person", "on site"}:
            return self._answer_pending_travel_weather(session, words, trace)
        if session.last_occurrences and not pending_trip and not session.pending_clarification:
            reference = re.fullmatch(
                r"(?:(?:what about|how about|back to|go back to|i meant|sorry[,]? i meant) )?"
                r"(?:the )?(\w+) (?:event|result|listing|card|one)(?: instead)?", words)
            trip = re.fullmatch(r"how long (?:does it take |would it take (?:me )?)?to get to (.+)", words)
            name = (trip[1] if trip else words).removeprefix("the ")
            titles = [row for row in session.last_occurrences if name and
                      _plain_lower(row.get("title") or "").strip(" ?!.").removeprefix("the ") == name]
            target = reference[1] + " event" if reference else ""
            if titles and trip:
                return self._handle_travel_weather(session, {"target": titles[0]["title"],
                    "travel": True, **({"event_id": titles[0]["event_id"]} if len(titles) == 1 else {})},
                    text, trace)
            if (titles and session.selected_occurrence_id is not None) or (
                    reference and _event_position_reference(target) is not None):
                target = titles[0]["title"] if titles else target
                if session.last_event_fact:
                    return self._execute_control(session, dict(operation="event_detail",
                        target=target, event_fact=session.last_event_fact), trace)
                return self._execute_control(session, dict(operation="select_event", target=target), trace)
        timed = re.fullmatch(r"(?:what time|when) does (?:the )?(\w+) (?:event|one|listing|card) start(?: again)?", words)
        if timed and session.last_occurrences and _event_position_reference(timed[1] + " event") is not None:
            return self._execute_control(session, dict(operation="event_detail",
                target=timed[1] + " event", event_fact="start"), trace)
        correction = re.fullmatch(
            r"(?:(?:sorry|actually)[, ]+)?(?:i (?:meant|mean) )?(?:the )?"
            r"(\w+) (?:event|result|listing|card|one)(?: instead)?", words)
        if session.last_event_fact and correction:
            target = correction[1] + " event"
            if _event_position_reference(target) is not None:
                return self._execute_control(session, {"operation": "event_detail", "target": target,
                                                       "event_fact": session.last_event_fact}, trace)
        restatement = re.fullmatch(
            r"(?:i (?:was asking|asked) about|i meant) (?:the |its )?"
            r"(start time|location|address|duration)", words)
        if session.last_event_fact and restatement:
            fact = {"start time": "start", "address": "location"}.get(restatement[1], restatement[1])
            return self._execute_control(session, {"operation": "event_detail", "event_fact": fact}, trace)
        location = re.fullmatch(
            r"(?:where is|where's) (it|the event|the \w+ event)(?: located)?"
            r"(?:[?,. ]+and (how long (?:would|will|does) it take(?: me)? to get there))?", words)
        start = re.fullmatch(r"(?:wait,? )?what time does (?:the event|it)(?: i just added to my calendar)? start(?: again)?", words)
        if location and location[1] not in {"it", "the event"} and not _event_position_reference(location[1]):
            location = None
        if session.last_occurrences and (location or start):
            target = location[1] if location and _event_position_reference(location[1]) else ""
            detail = self._execute_control(session, {"operation": "event_detail", "target": target,
                                                     "event_fact": "location" if location else "start"}, trace)
            if location and location[2]:
                request = {"target": target or "that", "travel": True}
                trip = self._handle_travel_weather(session, request, request["target"], trace)
                return self._combine_responses([detail, trip], trace)
            return detail
        pending = session.pending_clarification or {}
        if pending.get("kind") == "nearby_origin":
            if words in {"cancel", "never mind", "stop"}:
                session.pending_clarification = None
                return self._reply("Cancelled the nearby search.", trace=trace)
            if not day_times.travel_minutes(words):
                place = re.sub(
                    r"^(?:(?:she|he)(?:['’]?s| is)|they(?:['’]re| are)|(?:my|her|his|their) address is)"
                    r"\s+(?:(?:right )?(?:near|by|at)\s+)?", "", text.strip(), flags=re.I)
                travel = self._extract_travel_inputs(place)
                if travel.get("origin"):
                    session.travel.update(travel)
                    if session.filters.get("max_travel_minutes") is not None:
                        session.pending_clarification = None
                        return self._search(session, trace)
                    question = "How many minutes are you willing to travel?"
                    session.pending_clarification = {"kind": "travel_limit", "question": question}
                    return self._reply(question, trace=trace, needs_clarification=True)
            return self._reply("Where are you starting from?", trace=trace, needs_clarification=True)
        if pending.get("kind") == "time_cutoff":
            slot = {key: pending.get(key) for key in ("question", "op", "field", "days", "hour")}
            slot["question"] = pending.get("base_question", slot["question"])
            slot["days"] = slot["days"] or list(session.filters.get("weekdays") or [])
            remaining = pending.get("remaining", [])
            answer = text
            if pending.get("added_day") and words in {"never mind", "cancel", "stop"}:
                session.pending_clarification = None
                return self._reply("Cancelled the addition. Your schedule is unchanged.", trace=trace)
            if pending.get("added_day") and len(slot["days"]) == 1 and not _mentioned_weekdays(text):
                if re.search(r"\bor\b", words):
                    answer = list(_DAY_NUMBERS)[slot["days"][0]] + " " + words
                bare = re.fullmatch(r"(after|before|by|from) (1[0-2]|[1-9])(?::([0-5]\d))?", words)
                if bare:
                    pending.update(op=bare[1], hour=words.split()[1])
                    return self._reply("Do you mean AM or PM?", trace=trace, needs_clarification=True)
            rules = day_times.day_rules(answer, _mentioned_weekdays, pending["op"], pending["field"]) if not remaining else []
            if pending.get("added_day") and not rules and re.search(r"\bor\b", words):
                return self._reply("What are the two time windows? Please include AM or PM.",
                                   trace=trace, needs_clarification=True)
            if not rules:
                rules, remaining = day_times.answer_cutoffs(text, [slot, *remaining], _mentioned_weekdays)
            if rules and remaining:
                next_slot, *remaining = remaining
                question = day_times.cutoff_question(next_slot)
                session.pending_clarification = {**pending, **next_slot, "base_question": next_slot["question"],
                                                 "remaining": remaining,
                                                 "other_rules": pending.get("other_rules", []) + rules}
                return self._reply(question, trace=trace, needs_clarification=True)
            if rules:
                return self._apply_schedule(session, text, trace, pending, rules)
            if re.fullmatch(r"(?:at |by )?\d{1,2}", words):
                pending["hour"] = re.search(r"\d+", words)[0]
                return self._reply("Do you mean AM or PM?", trace=trace, needs_clarification=True)
            if pending.get("added_day") and words not in {"cancel", "start over", "never mind"}:
                return self._reply(pending["question"], trace=trace, needs_clarification=True)
        refinement = self._refinement_followup(session, text, trace)
        if refinement is not None:
            return refinement
        if self.offline_rules:
            return self._dispatch_offline(session, text, trace)
        interp = self._interpret(session, text, trace)
        if interp["action"] == "multi":
            return self._execute_multi(session, text, interp["tasks"], trace)
        return self._execute_interpretation(session, text, interp, trace)

    def _refinement_followup(self, session, text, trace):
        if not (session.query or session.last_occurrences or session.filters):
            return None
        words = _plain_lower(text).replace("’", "'").strip(" .!?")
        pending = session.pending_clarification or {}
        if pending.get("kind") == "replacement_day":
            days = _mentioned_weekdays(words)
            if words in {"any other day", "any other day is fine", "any other day is okay"}:
                return self._search(session, trace)
            if len(days) == 1 and _DAY_NAME.fullmatch(words):
                return self._execute_interpretation(session, text, validate_interpretation({
                    "action": "search", "filter_updates": {"weekdays": sorted(days)}
                }), trace)
        if pending.get("kind") == "travel_limit":
            minutes = re.fullmatch(r"(?:under |within |about )?(\d{1,3})(?:\s*min(?:ute)?s?)?", words)
            if minutes:
                update = {"max_travel_minutes": int(minutes[1])}
                return self._execute_interpretation(session, text, validate_interpretation(
                    {"action": "search", "reset": False, "filter_updates": update}), trace)
        if re.fullmatch(r"(?:(?:those|these|they|that|it)(?: are| is|'re|'s)? )?"
                        r"(?:a (?:bit|little) (?:too )?|too )far(?: away)?", words):
            question = "How many minutes would you like to travel at most?"
            session.pending_clarification = {"kind": "travel_limit", "question": question}
            return self._reply(question, trace=trace, needs_clarification=True)

        days = _mentioned_weekdays(words)
        if len(days) == 1 and re.fullmatch(
                r"(?:actually[ ,]+)?(?:i (?:don't|do not) think )?(?:this )?"
                r"(?:mon|tues|wednes|thurs|fri|satur|sun)day "
                r"(?:doesn't work|does not work|won't work|works)(?: for me)?(?: anymore)?", words
        ) and re.search(r"don't|do not|doesn't|does not|won't", words):
            allowed = sorted(set(range(7)) - days)
            removals = []
            start = session.filters.get("date_from")
            if start and start == session.filters.get("date_to") and date.fromisoformat(start).weekday() in days:
                removals = ["date_from", "date_to"]
            interp = validate_interpretation({
                "action": "clarify", "clarify": "Which day works better, or is any other day okay?",
                "filter_updates": {"weekdays": sorted(set(session.filters.get("weekdays") or allowed)
                                                     - days) or allowed},
                "remove_filters": removals,
            })
            response = self._execute_interpretation(session, text, interp, trace)
            session.pending_clarification["kind"] = "replacement_day"
            return response
        return None

    def _dispatch_offline(self, session, text, trace):
        if is_tone_override_request(text):
            return self._reply(
                "I keep a consistent neutral tone. I can still help with "
                "NYC civic and community events.", trace=trace)
        if _start_over_request(text):
            self._reset_conversation_state(session)
            return self._reply(START_OVER_MESSAGE, trace=trace)
        if _undo_calendar_request(text):
            return self._handle_undo(session, trace)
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
        removal = explicit_filter_removal(text)
        if removal:
            interp = validate_interpretation(removal)
            if not self._effective_query(session, interp):
                interp["action"] = "clarify"
                interp["clarify"] = "What kind of event should I look for with those filters relaxed?"
            return self._execute_interpretation(session, text, interp, trace)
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
            session.heading = None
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
        # The results heading follows the conversation: a new one from the
        # interpreter replaces the old; any other change to the search drops a
        # stale one so the backend describes the search afresh.
        if interp.get("heading"):
            session.heading = interp["heading"]
        elif interp["query"] or interp["filter_updates"] or interp["remove_filters"]:
            session.heading = None
        session.travel.update(interp["travel"])
        if interp["soft"]:
            if _soft_borough_from_texts(interp["soft"]):
                session.soft_preferences = [
                    item for item in session.soft_preferences
                    if not _soft_borough_from_texts([item])]
            session.soft_preferences.extend(
                s for s in interp["soft"] if s not in session.soft_preferences)
        if self.offline_rules and _explicit_citywide_request(text):
            session.citywide = True
            session.filters.pop("boroughs", None)
            session.filter_provenance.pop("boroughs", None)
        elif "boroughs" in interp["filter_updates"] or (
                self.offline_rules and _mentions_borough(text)):
            session.citywide = False
        if _soft_borough_from_texts(interp["soft"]):
            session.disabled_defaults.discard("boroughs")

    def _execute_interpretation(self, session, text, interp, trace):
        # An unfamiliar additive request must not turn a per-day schedule into
        # one shared clock window. Leave the previous search intact on ambiguity.
        if (session.filters.get("day_times") and not session.pending_clarification
                and interp["action"] in {"search", "clarify"} and _mentioned_weekdays(text)
                and re.search(r"\b(?:add|include|also|too|plus|as well|in addition)\b", text, re.I)
                and not re.search(r"\b(?:instead|replace|only|remove|drop|except|calendar|not)\b", text, re.I)):
            days = sorted(_mentioned_weekdays(text))
            if len(days) == 1:
                name = list(_DAY_NUMBERS)[days[0]].title()
                question = f"I kept your current schedule. What time should I add on {name}?"
                session.pending_clarification = dict(kind="time_cutoff", question=question,
                    days=days, field="start", op="from", added_day=True,
                    other_rules=list(session.filters["day_times"]))
            else:
                question = "I kept your current schedule. Please add one day at a time, like “add Friday afternoon”."
            return self._reply(question, trace=trace, needs_clarification=True)
        if interp["action"] == "control":
            return self._execute_control(session, interp["control"], trace)
        if (self.offline_rules and interp["action"] in {"calendar", "clarify", "message"}
                and _informational_calendar_question(text)):
            return self._reply(
                "No calendar change happens unless I prepare an exact "
                "preview and you use the trusted Confirm control. If you "
                "want me to prepare that change, ask for it directly.",
                trace=trace)
        if interp["action"] == "preferences":
            trace["workflow"] = "preferences"
            if self.offline_rules:
                return self._handle_preferences(session, text, interp, trace)
            return self._propose_semantic_preferences(session, interp, trace)
        if interp["action"] == "calendar":
            trace["workflow"] = "calendar"
            return self._handle_calendar(session, interp["calendar"], trace)
        if interp["action"] == "feedback":
            trace["workflow"] = "feedback"
            return self._handle_feedback(session, interp["feedback"], trace)
        if interp["action"] == "travel_weather":
            return self._handle_travel_weather(
                session, interp["travel_weather"], text, trace)

        if interp["relaxation"]:
            if session.pending_relaxation:
                return self._handle_relaxation(session, interp, trace)
            return self._reply("There is no pending filter suggestion to answer.",
                               trace=trace, needs_clarification=True)
        if not self.offline_rules and interp["action"] == "message":
            return self._reply(interp["message"], trace=trace)
        # Informational asides must not erase a pending relaxation offer. A
        # new search/clarification or another concrete workflow supersedes it;
        # only an explicit relaxation accept/decline applies the offered change.
        if interp["action"] != "message":
            session.pending_relaxation = None

        # Apply state updates before deciding the action so a clarification
        # still preserves any constraints the user just supplied.
        if interp["action"] == "search":
            weekdays = _replacement_weekdays(text)
            if weekdays:
                interp["filter_updates"]["weekdays"] = weekdays
                interp["remove_filters"].discard("weekdays")
        self._apply_search_state(session, text, interp)

        if interp["action"] == "clarify":
            session.pending_clarification = {**(interp.get("time_cutoff") or {}), "question": interp["clarify"]}
            return self._reply(interp["clarify"], trace=trace,
                               needs_clarification=True)
        if interp["action"] == "message":
            session.pending_clarification = None
            return self._reply(interp["message"], trace=trace)
        return self._search(session, trace)

    def _execute_control(self, session, command, trace):
        operation = command["operation"]
        if operation == "reset_conversation":
            self._reset_conversation_state(session)
            trace["controls"] = {"reset": True}
            return self._reply(START_OVER_MESSAGE, trace=trace)
        if operation in {"undo_calendar", "redo_calendar"}:
            return self._handle_undo(session, trace, redo=operation == "redo_calendar")
        if operation == "confirm_calendar":
            if not session.pending_preview:
                return self._reply("There is no calendar preview waiting for confirmation.",
                                   trace=trace)
            return self._reply(CHAT_APPROVAL_MESSAGE, trace=trace, needs_clarification=True)
        if operation == "event_detail":
            target = command.get("target", "")
            pending = session.pending_travel_weather or {}
            if not target and session.detail_card_target:
                target = session.detail_card_target
            reference = {"target": target}
            if not target and pending.get("event_id") is not None:
                reference["event_id"] = pending["event_id"]
            row, matches = self._resolve_occurrence(session, reference,
                                                    candidates=session.last_occurrences)
            fact = command["event_fact"]
            session.last_lookup = None
            session.last_event_fact = fact
            session.detail_card_target = ""
            if row is None and matches:
                row = next((item for item in matches if item["event_id"] ==
                            session.selected_occurrence_id), None)
                if row is None and fact == "location":
                    cards = {item.get("display_card_index") for item in matches}
                    if len(cards) == 1 and None not in cards:
                        session.detail_card_target = target
                        places = {}
                        for item in matches:
                            place = (item.get("display_location") or item.get("street_address")
                                     or item.get("venue_name") or item.get("location_text"))
                            if place:
                                places.setdefault(" ".join(place.casefold().split()), place)
                        title = matches[0].get("title") or "This event"
                        if places:
                            return self._reply(f"{title} takes place at " + "; ".join(places.values())
                                               + ".", trace=trace)
                        return self._reply(f"{title} has no published location.", trace=trace)
            if row is None and matches and target:
                session.detail_options = [r["event_id"] for r in matches]
                session.detail_card_target = target
                session.selected_occurrence_id = None
                return self._reply(self._shift_choices(matches), trace=trace, needs_clarification=True)
            if row is None:
                session.detail_card_target = target
                return self._reply("Which event and time on the results list do you mean?",
                                   trace=trace, needs_clarification=True)
            session.detail_options = []
            if not session.detail_card_target:
                session.selected_occurrence_id = row["event_id"]
            context = pending if row["event_id"] == pending.get("event_id") else {"event_id": row["event_id"]}
            return self._pending_event_fact_response(session, context, "", trace, fact=fact)
        if operation == "select_event":
            occurrence, _ = self._resolve_occurrence(session, {"target": command["target"]})
            if occurrence is None:
                return self._reply("Which displayed event or time did you mean?",
                                   trace=trace, needs_clarification=True)
            session.selected_occurrence_id = occurrence["event_id"]
            session.pending_clarification = None
            return self._reply("What would you like to know about that event?",
                               trace=trace, needs_clarification=True)
        if operation == "set_tone":
            session.tone = command["tone"]
            return self._reply(f"I'll use a {session.tone} tone for conversational replies.",
                               trace=trace)
        if operation == "cancel":
            if (command.get("workflow") == "calendar" and session.recent_calendar_id
                    and not (session.pending_calendar or session.pending_preview)):
                return self._reply(
                    "That entry is already on your calendar. Would you like me to prepare its removal?",
                    trace=trace, needs_clarification=True)
            return self._cancel_pending(session, command.get("workflow"), trace)
        if operation == "continue_calendar":
            reply = self._answer_pending_calendar(session, command.get("target", ""), trace,
                                                  answer=command)
        elif operation == "continue_travel_weather":
            reply = self._answer_pending_travel_weather(session, command.get("target", ""),
                                                        trace, answer=command)
        else:
            reply = self._continue_semantic_preferences(session, command, trace)
        if reply is not None:
            return reply
        return self._reply("That doesn't answer a pending question. What would you like to do?",
                           trace=trace, needs_clarification=True)

    def _cancel_pending(self, session, workflow, trace):
        fields = {
            "calendar": ("pending_calendar", "pending_preview"),
            "travel_weather": ("pending_travel_weather",),
            "preferences": ("pending_preference",),
            "relaxation": ("pending_relaxation",),
            "search": ("pending_clarification",),
        }
        active = [name for name, names in fields.items()
                  if any(getattr(session, field) for field in names)]
        if ("preferences" in active and "search" in active
                and session.pending_clarification.get("question") == session.pending_preference.get("question")):
            active.remove("search")
        if workflow is None and len(active) > 1:
            return self._reply("Which pending action should I cancel?", trace=trace,
                               needs_clarification=True)
        targets = active if workflow in (None, "all") else [workflow]
        if "calendar" in targets and session.pending_preview:
            self.calendar_tools.cancel_calendar_preview(session.pending_preview["preview_id"])
            trace["controls"] = {"calendar_cancelled": True}
        if "preferences" in targets and session.pending_preference and (
                session.pending_preference.get("question") ==
                (session.pending_clarification or {}).get("question")):
            session.pending_clarification = None
        for name in targets:
            for field in fields[name]:
                setattr(session, field, None)
        return self._reply("Cancelled the pending request." if set(targets) & set(active)
                           else NEVER_MIND_MESSAGE, trace=trace)

    def _context(self, session, text):
        now = self.now()
        preferences = self._preferences()
        _, active_filters, _, _ = self._effective(session, preferences)
        snapshot = session.snapshot()
        snapshot["active_filters"] = active_filters
        snapshot["active_filter_sources"] = self._filter_sources(session, active_filters)
        if not self.offline_rules and self.calendar_tools is not None:
            history_tip = getattr(self.calendar_tools, "last_committed_change", None)
            latest = history_tip() if history_tip is not None else None
            undone = bool(latest and (latest.get("history") or {}).get("operation") == "undo")
            snapshot["calendar_can_undo"] = bool(latest and not undone)
            snapshot["calendar_can_redo"] = undone
        return {
            "now_nyc": now.isoformat(timespec="seconds"),
            "today": now.date().isoformat(),
            "weekday": now.strftime("%A"),
            "session": snapshot,
            "preferences": preferences,
            "history": session.history[-MAX_HISTORY:],
            "user": text,
        }

    @staticmethod
    def _enforce_explicit_search_intent(session, text, interp, preferences=None):
        """Backstop explicit browse/location intent dropped by the model.

        The interpreter remains responsible for nuanced extraction. These
        deterministic repairs only handle facts unambiguously present in the
        user's words: a direct borough constraint, an explicit citywide scope,
        or a generic request to browse civic/community events.

        Further backstops (from the live evaluation): a model reply that asks
        the user something is treated as a clarification; weekday names are
        taken from the user's words; vague times, a rejected day with no
        replacement, and "either borough" are asked about instead of guessed;
        an explicit "from <place>" supplies the travel origin.
        """
        if (interp["action"] in {"search", "message"} and session.pending_clarification
                and not interp.get("filter_updates") and not interp.get("reset")):
            named = _named_displayed_event(session, text)
            if named is not None:
                # Answering "which event?" with an event's name is a choice
                # among the shown results, not a new search or a claimed action.
                session.selected_occurrence_id = named["event_id"]
                interp["action"] = "clarify"
                interp["clarify"] = (f"What would you like to know about {named['title']}: "
                                     "travel time, weather, or adding it to your calendar?")
                interp["query"] = None
                interp["message"] = None
                return interp
        if interp["action"] == "message" and _asks_user_for_info(interp.get("message")):
            interp["action"] = "clarify"
            interp["clarify"] = interp["message"]
            interp["message"] = None
        if interp["action"] not in {"search", "clarify"}:
            return interp
        if (interp["action"] == "clarify"
                and _ASKS_WHICH_EVENT.search(interp.get("clarify") or "")
                and (_REFERENCE_WORDS.search(text) or _title_named_in(session, text))
                and (_TRAVEL_WORDS.search(text) or _WEATHER_WORDS.search(text))
                and (session.last_occurrences or session.selected_occurrence_id is not None)):
            # The model asked "which event?" about a travel/weather question on
            # shown results. The backend resolves "there"/"it" from the
            # selection and asks itself only if the reference is ambiguous.
            lower = text.casefold()
            request = {"travel": bool(_TRAVEL_WORDS.search(text)),
                       "weather": bool(_WEATHER_WORDS.search(text)),
                       "target": text}
            for word, method in _TRANSPORT_WORDS:
                if re.search(rf"\b{word}\b", lower):
                    request["method"] = method
                    break
            return validate_interpretation({"action": "travel_weather",
                                            "travel_weather": request})
        if (interp["action"] == "search" and _ENTERTAINMENT.search(text)
                and not _CIVIC_WORDS.search(text)):
            # Scope guard: pure nightlife/entertainment is not a civic search.
            interp.update(action="message", message=OUT_OF_SCOPE_ENTERTAINMENT,
                          filter_updates={}, remove_filters=set())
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
        if interp["action"] == "search":
            _preserve_recurring_weekends(text, interp, preferences)
        correction_wording = bool(re.search(
            r"\b(?:instead|actually|not this|following one|next one)\b", _plain_lower(text)))
        if correction_wording and "weekdays" in interp["filter_updates"]:
            interp["remove_filters"].update(("date_from", "date_to"))
        if correction_wording and ({"date_from", "date_to"} & set(interp["filter_updates"])):
            interp["remove_filters"].add("weekdays")
        updates = interp["filter_updates"]
        days = _mentioned_weekdays(text)
        negated = bool(_NEGATION.search(text))
        if days and not negated and "weekdays" in updates and set(updates["weekdays"] or ()) != days:
            # e.g. "show meetings Sunday" mapped to weekdays [0] (Monday).
            updates["weekdays"] = tuple(sorted(days))
        if interp["action"] == "search":
            new_days = set(updates.get("weekdays") or ())
            is_exclusion = len(new_days) >= 5 and not new_days & days
            if (len(days) == 1 and negated and not _REPLACEMENT_WORDS.search(text)
                    and not is_exclusion):
                # "Saturday doesn't work anymore": drop it and ask, don't guess.
                updates.pop("weekdays", None)
                interp["remove_filters"].add("weekdays")
                interp["action"], interp["clarify"] = "clarify", REJECTED_DAY_QUESTION
            elif _VAGUE_TIME.search(text) and not _CLOCK_TIME.search(text):
                # "after work" / "nothing too late": the user gave no time.
                updates.pop("start_time_from", None)
                updates.pop("start_time_to", None)
                interp["action"], interp["clarify"] = "clarify", VAGUE_TIME_QUESTION
            elif (_LOCAL_WORDS.search(text) and not _mentions_borough(text)
                  and not updates.get("boroughs") and not updates.get("location")
                  and not session.filters.get("boroughs") and not session.filters.get("location")
                  and not (interp.get("travel") or {}).get("origin")
                  and not session.travel.get("origin")):
                # "something local" with no place: ask where, don't search citywide.
                interp["action"], interp["clarify"] = "clarify", LOCAL_QUESTION
            elif _EITHER_BOROUGH.search(text) and not _mentions_borough(text):
                updates.pop("boroughs", None)
                interp["action"], interp["clarify"] = "clarify", EITHER_BOROUGH_QUESTION
        travel_limit = updates.get("max_travel_minutes") or session.filters.get("max_travel_minutes")
        if (interp["action"] == "search" and travel_limit
                and not (interp.get("travel") or {}).get("origin")
                and not session.travel.get("origin")):
            origin = _TRAVEL_ORIGIN.search(text)
            if origin and origin.group(1).strip(" ,.;?"):
                interp.setdefault("travel", {})["origin"] = origin.group(1).strip(" ,.;?")
        saved_method = (preferences or {}).get("transport_mode")
        if (interp["action"] == "search" and travel_limit and saved_method
                and not (interp.get("travel") or {}).get("method")
                and not session.travel.get("method")):
            # A saved "I usually take transit" applies to a later travel limit.
            interp.setdefault("travel", {})["method"] = saved_method
        interp["remove_filters"] -= set(interp["filter_updates"])
        if _generic_browse_request(text):
            interp["action"] = "search"
            interp["query"] = BROWSE_ALL_QUERY
            interp["clarify"] = None
            # A broad answer to a pending topic question must preserve the
            # constraints that prompted clarification; otherwise it is a new browse.
            interp["reset"] = not bool(session.pending_clarification)
        return interp

    @staticmethod
    def _ground_search_constraints(session, text, interp, preferences, today=None):
        if interp["action"] in {"search", "clarify"}:
            updates = interp["filter_updates"]
            if interp["action"] == "search" and not interp.get("relaxation"):
                # A borough-only edit cannot change the topic, schedule or travel limit.
                fragment = re.sub(r"[, ]+(?:but )?keep everything else(?: the same)?[.!?]*$",
                                  "", text.strip(), flags=re.I)
                borough = _corrected_borough_fragment(fragment)
                if borough and session.query and not session.pending_clarification:
                    interp.update(reset=False, query=session.query, travel={}, soft=[], heading=None)
                    interp["remove_filters"].clear()
                    updates.clear()
                    updates["boroughs"] = (borough,)
                settings = set(re.findall(r"\b(indoor|outdoor)s?\b", text.lower()))
                if len(settings) == 1 and not interp.get("soft") and not re.search(
                        r"\b(?:prefer\w*|ideally|if possible|if available|nice|flexible|fine|okay|ok|any setting|no longer|rather|optional|either|or|not|no|avoid|"
                        r"without|remove|drop|clear|forget|exclude|skip|don't|dont|doesn't|anywhere)\b",
                        _plain_lower(text)):
                    updates["setting"] = settings.pop()
                    interp["remove_filters"].discard("setting")
            existing = {} if interp["reset"] else session.filters
            wants_saved = bool(re.search(r"\b(?:usual|saved|profile)\b", text, re.I))
            requested_minutes = updates.get("max_travel_minutes")
            durations = day_times.travel_minutes(text)
            proximity_text = re.sub(r"\b(?:clsoe|colse|lcose|cloes)\b", "close", text, flags=re.I)
            proximity = re.search(
                r"\b(?:nearby|close by|(?:near(?:er)?|clos(?:e|er)) (?:to )?"
                r"(?:me|us|here|there|her|him|them|my|our|his|their)\b|"
                r"(?:really|very|pretty) (?:near|close)|"
                r"(?:short|quick|easy) (?:trip|commute|ride|walk))\b", proximity_text, re.I)
            alternate_reference = proximity and re.search(
                r"\b(?:near(?:er)?|clos(?:e|er)) (?:to )?(?:her|him|them|there|my|our|his|their)\b"
                r"|\bafter (?:work|(?:i|we) (?:get off|finish|leave) work)\b", proximity_text, re.I)
            saved_origin = preferences.get("origin")
            explicit_origin = _TRAVEL_ORIGIN.search(text) if proximity or durations or requested_minutes else None
            changes_origin = bool(re.search(
                r"\b(?:different|another|somewhere else)\b.{0,40}\b(?:start|depart|leave|leaving|location|address|point)\b"
                r"|\b(?:starting|leaving|departing|from)\s+(?:somewhere else|a different (?:place|address|location|starting point))\b",
                text, re.I))
            if changes_origin:
                explicit_origin = None
            if explicit_origin:
                interp["travel"]["origin"] = explicit_origin[1].strip()
            known_origin = (interp["travel"].get("origin") or
                            (None if interp["reset"] else session.travel.get("origin")) or saved_origin)
            place = updates.get("location") if not alternate_reference else None
            if (place and re.search(r"\b(?:near|close to)\s+" + re.escape(place) + r"\b",
                                    proximity_text, re.I)):
                proximity = True
                known_origin = interp["travel"]["origin"] = place
                updates.pop("location")
                interp["remove_filters"].add("location")
            unsupported_trip = (requested_minutes is not None and requested_minutes not in durations
                                and requested_minutes != existing.get("max_travel_minutes")
                                and not (wants_saved and requested_minutes == preferences.get("max_travel_minutes")))
            needs_distance = unsupported_trip or (proximity and not durations and not wants_saved)
            if needs_distance:
                updates.pop("max_travel_minutes", None)
                interp["remove_filters"].add("max_travel_minutes")
            needs_origin = (changes_origin or alternate_reference) and not explicit_origin and not place
            if needs_origin:
                # In a proximity search, an address or landmark is a routing origin.
                # The catalog's location filter only matches words in listing fields.
                updates.pop("location", None)
                interp["remove_filters"].add("location")
                known_origin = None
                interp["travel"].pop("origin", None)
            if needs_origin and not (
                    day_times.unresolved_time(proximity_text, _mentioned_weekdays, _VAGUE_TIME)):

                interp["travel"].pop("origin", None)
                interp["action"] = "clarify"
                interp["clarify"] = "Where will you be starting from for this search?"
                interp["time_cutoff"] = {"kind": "nearby_origin"}
                interp["query"] = interp["query"] or session.query or BROWSE_ALL_QUERY
                return
            unsupported = day_times.unsupported_bounds(text, updates, existing)
            relative = None if _mentioned_weekdays(text) else day_times.relative_window_day(text, today)
            def window_days(part):
                if relative and re.search(r"\b(?:today|tomorrow)\b", part, re.I):
                    return {relative.weekday()}
                return _mentioned_weekdays(part)

            missing_time = day_times.unresolved_time(text, window_days, _VAGUE_TIME)
            rules = day_times.day_rules(text, window_days)
            if relative and (rules or missing_time):
                updates["date_from"] = updates["date_to"] = relative.isoformat()
                interp["remove_filters"].difference_update({"date_from", "date_to"})
                updates.pop("weekdays", None)
                interp["remove_filters"].add("weekdays")
            period = day_times.period_bounds(text)
            if period and not missing_time:
                for key in ("start_time_from", "start_time_to"):
                    updates.pop(key, None)
                    interp["remove_filters"].add(key)
                updates.update(period)
                interp["remove_filters"].difference_update(period)
                unsupported = []
                if (interp["action"] == "clarify" and
                        re.search(r"\b(?:what time|which time|start time|time range|time window|how early|how late)\b",
                                  interp.get("clarify") or "", re.I)):
                    interp["action"] = "search"
                    interp["clarify"] = None
                    if not updates.get("date_from") and _mentioned_weekdays(text):
                        updates["weekdays"] = sorted(_mentioned_weekdays(text))
            if unsupported and not missing_time:
                latest = unsupported[0] == "start_time_to"
                question = "What is the latest start time?" if latest else "What is the earliest start time?"
                missing_time = question, dict(kind="time_cutoff", op="by" if latest else "from",
                                              field="start", days=sorted(_mentioned_weekdays(text)))
            if rules:
                if not re.search(r"\d{1,2}(?:st|nd|rd|th)\b|\d{4}-\d\d-\d\d", text, re.I):
                    day_times.cover_days(updates, rules)
                for name in ("weekdays", "start_time_from", "start_time_to"):
                    updates.pop(name, None)
                    interp["remove_filters"].add(name)
                updates["day_times"] = rules
                interp["action"] = "search"
                interp["clarify"] = None
                interp["query"] = interp["query"] or session.query or BROWSE_ALL_QUERY
                if needs_distance:
                    interp["action"] = "clarify"
                    interp["clarify"] = "How many minutes are you willing to travel?"
                    interp["time_cutoff"] = {"kind": "travel_limit"}
            elif (len(day_times.clocks(text)) >= 2 and len(_mentioned_weekdays(text)) >= 2
                  and re.search(r"\b(?:or|and)\b", text, re.I)):
                for name in ("weekdays", "start_time_from", "start_time_to"):
                    updates.pop(name, None)
                interp["action"] = "clarify"
                interp["clarify"] = "Which days go with each time window?"
            elif missing_time:
                question, interp["time_cutoff"] = missing_time
                interp["time_cutoff"]["base_question"] = interp["time_cutoff"].get("question", question)
                if needs_origin or needs_distance:
                    interp["time_cutoff"]["ask_travel_next"] = (
                        "nearby_origin" if needs_origin else "travel_limit")
                for name in ("start_time_from", "start_time_to", "day_times"):
                    updates.pop(name, None)
                    interp["remove_filters"].add(name)
                days = sorted(_mentioned_weekdays(text))
                if days:
                    updates["weekdays"] = days
                interp["action"], interp["clarify"] = "clarify", question
                if not (interp["query"] or session.query):
                    topic = re.search(r"(?:some |any |what )?([\w -]+?) events?\b", text, re.I)
                    words = re.sub(r"^(?:what (?:are|is) |show me |find me |find |some |any )+", "",
                                   topic[1].lower()).strip() if topic else ""
                    interp["query"] = words if words and words not in {"what", "what are"} else BROWSE_ALL_QUERY
            elif needs_distance or _LOCAL_WORDS.search(text) or _EITHER_BOROUGH.search(text):
                proposed = [*(updates.get("boroughs") or ()), updates.get("location"),
                            interp["travel"].get("origin")]
                named_place = any(value and str(value).casefold() in text.casefold()
                                  for value in proposed)
                known_place = (session.travel.get("origin") or preferences.get("origin")
                               or session.filters.get("location") or session.filters.get("boroughs"))
                if needs_distance:
                    if not named_place:
                        for key in ("boroughs", "location"):
                            updates.pop(key, None)
                        interp["travel"].pop("origin", None)
                    interp["action"] = "clarify"
                    interp["clarify"] = "What is the maximum number of minutes you want to travel?"
                    if not known_origin:
                        interp["clarify"] = "Where are you starting from?"
                        interp["time_cutoff"] = {"kind": "nearby_origin"}
                    else:
                        interp["time_cutoff"] = {"kind": "travel_limit"}
                    if not (interp["query"] or session.query):
                        topic = re.search(r"\b(?:any|some|find|show me)\s+([\w -]+?)\s+events?\b", text, re.I)
                        interp["query"] = topic[1].strip() if topic else BROWSE_ALL_QUERY
                    return
                either = bool(_EITHER_BOROUGH.search(text) and not _mentions_borough(text))
                if not named_place and (either or not known_place) and not _mentions_borough(text):
                    updates.pop("location", None)
                    updates.pop("boroughs", None)
                    interp["travel"].pop("origin", None)
                    interp["action"] = "clarify"
                    interp["clarify"] = EITHER_BOROUGH_QUESTION if either else LOCAL_QUESTION
            elif {"weekdays", "start_time_from", "start_time_to"} & (set(updates) | interp["remove_filters"]):
                interp["remove_filters"].add("day_times")

    def _interpret(self, session, text, trace):
        context = self._context(session, text)
        title_lookup = getattr(self.search_tools, "mentioned_catalog_title", None)
        title = title_lookup(text) if title_lookup and not self.offline_rules else None
        if title:
            context["matched_catalog_title"] = title
        last_error = None
        for _ in range(self.model_calls):
            trace["model_calls"] += 1
            model_started = time_module.monotonic()
            try:
                raw = self.interpreter(context)
                reader = getattr(self.interpreter, "last_reader", None)
                if reader:
                    trace.setdefault("readers", []).append(reader)
                    if reader == "rule_fallback":
                        trace["degraded"] = True
                        trace["fallback_cause"] = getattr(
                            self.interpreter, "last_fallback_cause", None)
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
                known_prefs = dict(context.get("preferences") or {})
                for task in checks:
                    if task["action"] == "preferences":
                        known_prefs.update(task.get("preference_updates") or {})
                for task in checks:
                    if self.offline_rules:
                        task = self._enforce_explicit_search_intent(
                            session, text, task, preferences=known_prefs)
                    self._ground_search_constraints(session, text, task, known_prefs, context["today"])
                    if title and phrase(text) == title and task["action"] == "message":
                        raise InterpretationError(
                            "The entire message matches a civic catalog listing title. "
                            "Use search with the exact title as the query.")
                    if (title and task["action"] == "search" and not task.get("relaxation")
                            and (phrase(text) == title or task.get("query") == title)):
                        task["query"] = title
                    if (task["action"] == "search" and not task.get("relaxation")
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
        progress = ("prepare_search", started, {})

        def report_stage(stage):
            nonlocal progress
            active, since, elapsed = progress
            now = time_module.monotonic()
            progress = (stage, now, {**elapsed, active: elapsed.get(active, 0) + now - since})

        def run_search():
            token = search_stage_reporter.set(report_stage)
            try:
                return callback()
            finally:
                search_stage_reporter.reset(token)

        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        future = executor.submit(copy_context().run, run_search if name == "search_events" else callback)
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
            if name == "search_events":
                active, since, elapsed = progress
                elapsed = dict(elapsed)
                elapsed[active] = elapsed.get(active, 0) + time_module.monotonic() - since
                call["last_stage"] = active
                call["stage_ms"] = {stage: round(seconds * 1000, 1)
                                    for stage, seconds in elapsed.items()}
            executor.shutdown(wait=False, cancel_futures=True)
        return result

    def _effective(self, session, prefs=None):
        if prefs is None:
            prefs = self._preferences()
        defaults, travel, interests = preference_defaults(prefs)
        filters = {key: value for key, value in defaults.items()
                   if key not in session.disabled_defaults}
        # A search's schedule replaces the saved schedule as a group, so a
        # request for mornings cannot inherit an evening lower bound.
        schedule_keys = {"day_times", "weekdays", "date_from", "date_to", "start_time_from", "start_time_to"}
        saved_schedule = AVAILABILITY_FILTERS.get(prefs.get("availability"), {})
        explicit_schedule = bool(schedule_keys.intersection(session.filters))
        if explicit_schedule:
            for name in saved_schedule:
                filters.pop(name, None)
        if (session.citywide or session.filters.get("location")
                or _soft_borough_from_texts(session.soft_preferences)):
            filters.pop("boroughs", None)
        if session.filters.get("attendance_mode") == "online":
            for name in ("boroughs", "location", "setting"):
                filters.pop(name, None)
        if session.filters.get("attendance_mode", filters.get("attendance_mode")) == "online":
            filters.pop("setting", None)
        filters.update(session.filters)
        travel = {**travel, **session.travel}
        ranking = {}
        if (prefs.get("attendance_enforcement") == "prefer"
                and prefs.get("attendance_mode") in {"in_person", "online"}
                and "attendance_mode" not in (session.filters.keys() | session.disabled_defaults)):
            ranking["preferred_attendance_mode"] = prefs["attendance_mode"]
        if (prefs.get("setting_enforcement") == "prefer"
                and prefs.get("setting") in SETTINGS
                and filters.get("attendance_mode") != "online"
                and "setting" not in (session.filters.keys() | session.disabled_defaults)):
            ranking["preferred_setting"] = prefs["setting"]
        if (saved_schedule and not explicit_schedule
                and not session.disabled_defaults.intersection(saved_schedule)
                and prefs.get("availability_enforcement") == "prefer"):
            ranking["preferred_availability"] = prefs["availability"]
        if (prefs.get("travel_time_enforcement") == "prefer"
                and "max_travel_minutes" not in (session.filters.keys() | session.disabled_defaults)
                and prefs.get("max_travel_minutes") is not None and travel.get("origin")):
            travel["method"] = travel.get("method") or DEFAULT_TRAVEL_METHOD
            ranking["preferred_travel_minutes"] = prefs["max_travel_minutes"]
        if ranking:
            travel["ranking"] = ranking
        # A saved travel limit (not one asked for in this conversation) must never
        # stall every search: without a starting point it cannot apply, and without
        # a saved way to travel it assumes public transit.
        if (filters.get("max_travel_minutes") is not None
                and "max_travel_minutes" not in session.filters):
            if not travel.get("origin"):
                filters.pop("max_travel_minutes")
            elif not travel.get("method"):
                travel["method"] = DEFAULT_TRAVEL_METHOD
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
        if (soft_borough and filters.get("attendance_mode") != "online"
                and not filters.get("boroughs") and not session.citywide
                and "boroughs" not in session.disabled_defaults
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
        heading = session.heading if is_appropriate_heading(session.heading) else None
        applied["heading"] = heading or results_heading(
            query, filters, soft_borough=soft_borough, today=self.now().date())
        trace["workflow"] = "search"
        try:
            result = self._run_tool(
                "search_events",
                lambda: self.search_tools.search_events(
                    query, filters=dict(filters),
                    origin=travel.get("origin"), method=travel.get("method"),
                    limit=8, **travel.get("ranking", {}),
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
        session.detail_options = []
        session.last_lookup = None
        session.last_event_fact = None
        session.detail_card_target = ""
        if previous_ids != session.last_event_ids:
            session.selected_occurrence_id = None
            self._stash_superseded_occurrences(session)
        session.last_occurrences = flatten_occurrences(cards)
        offer = None
        if not cards:
            saved = {name for name, meta in applied["filter_sources"].items()
                     if meta["source"] == "saved_preference"}
            if "filter_relaxation" in result or not result.get("verification_incomplete"):
                offer = _relaxation_offer(filters, result, saved_filters=saved)
            if (offer is None and "filter_relaxation" not in result
                    and not result.get("verification_incomplete")):
                offer = self._saved_filter_offer(session, filters)
        display_query = query
        if soft_borough and query.endswith(f" in {soft_borough}"):
            display_query = query[: -len(f" in {soft_borough}")]
        message = self._result_message(
            display_query, filters, result, offer, soft_borough=soft_borough,
            search_preference=bool(_soft_borough_from_texts(session.soft_preferences)),
        )
        if offer:
            session.pending_relaxation = {"updates": offer["updates"],
                                          "question": offer["question"]}
        return self._reply(
            message, trace=trace, applied=applied, events=cards,
            diagnostics={
                "eligible_count": result.get("eligible_count"),
                "verification_incomplete": bool(result.get("verification_incomplete")),
                "unverified_counts": result.get("unverified_counts") or {},
                "provider_errors": result.get("provider_errors") or [],
                "no_route_count": result.get("no_route_count") or 0,
                "provider_skipped_counts": result.get("provider_skipped_counts") or {},
                "provider_elapsed_ms": result.get("provider_elapsed_ms") or {},
                "publisher_verification_ms": result.get("publisher_verification_ms") or 0,
            },
            relaxation={"question": offer["question"]} if offer else None,
        )

    @staticmethod
    def _stash_superseded_occurrences(session):
        """Retain rows of a replaced result list for later title/ID references.

        Rows keep their public shift data and gain a shown-turn stamp; entries
        age out after EARLIER_OCCURRENCE_TURNS turns so the pool stays bounded
        and genuinely recent. Rows still visible in the new results are not
        duplicated into the pool.
        """
        if not session.last_occurrences:
            return
        turn = session.turn_index
        surviving = []
        seen = set()
        for item in session.last_occurrences:
            key = (item.get("event_id"), item.get("start_date"), item.get("start_time"))
            if key in seen:
                continue
            seen.add(key)
            surviving.append(dict(item, shown_turn=turn))
        pool = surviving + [
            dict(item) for item in session.earlier_occurrences
            if (item.get("event_id"), item.get("start_date"), item.get("start_time")) not in seen
        ]
        session.earlier_occurrences = [
            item for item in pool
            if turn - (item.get("shown_turn") or turn) <= EARLIER_OCCURRENCE_TURNS
        ][:EARLIER_OCCURRENCE_CAP]

    @staticmethod
    def _pending_occurrence_pool(session, pending):
        """Return the exact rows offered in an occurrence clarification.

        Matches can come from recently superseded result lists, so rebuilding
        the pool only from ``last_occurrences`` can make every offered option
        impossible to select. New pending states store a public-row snapshot;
        the ID-based fallback keeps older in-memory sessions usable.
        """
        stored = pending.get("candidates")
        if isinstance(stored, list):
            return [dict(item) for item in stored if isinstance(item, dict)]
        allowed = set(pending.get("candidate_ids") or [])
        pool = []
        seen = set()
        for rows, earlier in ((session.last_occurrences, False),
                              (session.earlier_occurrences, True)):
            for item in rows:
                if item.get("event_id") not in allowed:
                    continue
                key = (item.get("event_id"), item.get("start_date"), item.get("start_time"))
                if key in seen:
                    continue
                seen.add(key)
                pool.append(dict(item, from_earlier_search=True) if earlier else item)
        return pool

    @staticmethod
    def _shift_time(row):
        def clock(value):
            if not value:
                return ""
            try:
                return datetime.strptime(value[:5], "%H:%M").strftime("%I:%M %p").lstrip("0")
            except ValueError:
                return value
        day = row.get("start_date") or "Date unknown"
        try:
            day = date.fromisoformat(day).strftime("%a, %b %d, %Y").replace(" 0", " ")
        except ValueError:
            pass
        start, end = clock(row.get("start_time")), clock(row.get("end_time"))
        return day + (" · " + start if start else "") + (" – " + end if end else "")

    def _shift_choices(self, matches, *, omit_title=False):
        lines = ["Which time? Reply with an option number or a date and time."]
        last = None
        for i, row in enumerate(matches[:5], 1):
            label = (None if omit_title else row.get("title"), row.get("display_location"), row.get("from_earlier_search"))
            if label != last:
                lines.append(("Earlier search · " if label[2] else "") + " · ".join(dict.fromkeys(filter(None, label[:2]))))
                last = label
            lines.append(f"{i}) {self._shift_time(row)}")
        if len(matches) > 5:
            lines.append(f"{len(matches)-5} more times available. Give a date to narrow the list.")
        return "\n".join(lines)

    def _shift_answer(self, session, text, pool):
        number = re.fullmatch(r"(?:option *|#)?(\d+)", text.strip(" .?!").lower())
        if number:
            index = int(number[1])
            if 1 <= index <= min(5, len(pool)):
                return pool[index-1], [pool[index-1]]
            return None, pool
        return self._resolve_occurrence(session, {"target": text}, candidates=pool)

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
        earlier = "(earlier search) " if occurrence.get("from_earlier_search") else ""
        return f"{earlier}{prefix}“{title}” — {when}{suffix}"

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
        pool = list(session.last_occurrences if candidates is None else candidates)
        resolved = self._resolve_occurrence_in(session, calendar, pool)
        selected, matches = resolved
        if selected is not None or matches or candidates is not None:
            return resolved
        # Nothing in the current results matched at all. Before giving up,
        # offer the rows of recently superseded result lists: a user who saw
        # events earlier in the conversation can still act on them by title
        # or explicit ID a few messages later.
        return self._resolve_earlier_occurrence(session, calendar)

    def _resolve_earlier_occurrence(self, session, calendar):
        target = (calendar.get("target") or "").strip()
        lower = " ".join(target.casefold().replace(".", "").split())
        unmatched = (None, [])
        if not session.earlier_occurrences:
            return unmatched
        # Ordinal/position references only make sense against the currently
        # displayed list, so they never reach back into earlier results.
        if (_position_reference(lower) is not None
                or _event_position_reference(lower) is not None):
            return unmatched
        explicit_id = (calendar.get("event_id") is not None
                       or _explicit_event_number(target) is not None)
        if not explicit_id and not _reference_parts(target):
            return unmatched
        pool = [dict(item, from_earlier_search=True)
                for item in session.earlier_occurrences]
        explicit = _explicit_id_resolution(
            pool, target, calendar.get("event_id"),
            _explicit_event_number, "event_id")
        if explicit is not None:
            selected, matches = explicit
            return selected, (matches if selected is not None else [])
        filtered, _generic = _filter_reference_times(
            pool, lower,
            weekday=lambda item: (date.fromisoformat(item["start_date"]).weekday()
                                  if item.get("start_date") else None),
            day=lambda item: item.get("start_date"),
            start_time=lambda item: item.get("start_time"),
        )
        selected, matches = self._reference_match(target, filtered, lambda item: item)
        if selected is not None:
            return selected, matches
        # Several earlier rows can share the referenced words; offering them
        # is more useful than reporting no match, and each is labeled as
        # coming from an earlier search.
        if matches:
            return None, matches
        return unmatched

    def _resolve_occurrence_in(self, session, calendar, candidates):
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

    def _handle_relaxation(self, session, interp, trace):
        pending = session.pending_relaxation
        session.pending_relaxation = None
        if interp["relaxation"] == "decline":
            return self._reply(
                "No problem — I'll keep your original requirements.",
                trace=trace)
        # Only the exact updates proposed earlier are applied. A removed filter
        # stays off for this conversation even when it came from a saved
        # preference; the saved preference itself is left unchanged.
        session.heading = None
        for name, value in pending["updates"].items():
            if value is None:
                session.filters.pop(name, None)
                session.disabled_defaults.add(name)
            else:
                session.filters[name] = value
        return self._search(session, trace)

    def _saved_filter_offer(self, session, filters):
        """When saved preferences leave a search empty, offer to drop one for now.

        The most limiting saved filter is named first; the offer only ever
        removes it for this conversation, never from the saved profile.
        """
        sources = self._filter_sources(session, filters)
        saved = {name for name, meta in sources.items() if meta["source"] == "saved_preference"}
        for names, label in SAVED_FILTER_LABELS:
            hit = [name for name in names if name in saved]
            if hit:
                return {"updates": {name: None for name in hit}, "diagnostic": None,
                        "question": f"Nothing matched with your saved {label}. Search without "
                                    "it this time? Your saved preferences stay as they are."}
        return None

    def recommend_picks(self, *, limit=PICKS_LIMIT):
        """Suggestions built straight from the saved profile, for Today's picks.

        This never goes through the interpreter, so an interest such as
        "climate change" or "online voting" is only ever a topic, and it never
        touches any conversation's state. Each interest is ranked as its own
        topic alongside a broad civic mix; events the person dismissed are left out.
        """
        trace = {"tool_calls": [], "model_calls": 0, "workflow": "picks"}
        prefs = self._preferences()
        interests = []
        for item in prefs.get("interests") or []:
            if isinstance(item, str):
                topic = " ".join(item.replace(",", " ").split())
                if topic and topic.casefold() not in {t.casefold() for t in interests}:
                    interests.append(topic)
        topics = interests[:PICKS_MAX_INTERESTS]
        topics += [t for t in PICKS_BROAD_TOPICS if t.casefold() not in {x.casefold() for x in topics}]
        session = Session(query=", ".join(topics))
        query, filters, travel, soft_borough = self._effective(session)
        applied = {"query": query, "filters": json.loads(json.dumps(filters)),
                   "filter_sources": self._filter_sources(session, filters),
                   "origin": "[redacted]" if travel.get("origin") else None,
                   "origin_configured": bool(travel.get("origin")),
                   "method": travel.get("method"), "soft_preferences": [],
                   "heading": "Picked for you"}
        try:
            result = self._run_tool(
                "search_events",
                lambda: self.search_tools.search_events(
                    query, filters=dict(filters), origin=travel.get("origin"),
                    method=travel.get("method"), limit=limit, **travel.get("ranking", {})),
                trace)
        except Exception:
            return self._reply("Today's picks couldn't load right now.", trace=trace,
                               error=True, applied=applied)
        try:
            dismissed = set(self.store.dismissal_counts())
        except Exception:
            dismissed = set()
        cards = []
        for card in (event_card(event) for event in result.get("events") or []):
            options = [option for option in (card["occurrences"] or [card])
                       if option.get("event_id") not in dismissed]
            if not options:
                continue
            if card["occurrences"]:
                card = dict(card, occurrences=options, occurrence_count=len(options))
            cards.append(card)
        message = (f"{len(cards)} picks for you." if cards else
                   "Nothing new matches your saved preferences right now.")
        return self._reply(message, trace=trace, applied=applied, events=cards)

    def _result_message(self, query, filters, result, offer, soft_borough=None,
                        *, search_preference=False):
        events = result.get("events") or []
        scope = _filters_text(filters)
        where = f" {scope}" if scope else ""
        if events:
            noun = "event" if len(events) == 1 else "events"
            message = f"I found {len(events)} matching {noun}{where}."
            if soft_borough:
                preference = "preferences for this search" if search_preference else "profile preferences"
                message += f" Results are ranked to favor your {preference}."
        else:
            message = f"I couldn't find any matching events{where}."
        if result.get("verification_incomplete"):
            if events:
                message += " I reached the time limit for checking more listings."
            else:
                message = ("I ran out of time checking listings"
                           f"{where} before I could confirm a match.")
            return message
        notes = _diagnostic_notes(
            result, exclude={offer["diagnostic"]} if offer and offer.get("diagnostic") else ())
        if notes:
            message += " Note: " + "; ".join(notes) + "."
        if not events and not notes:
            message = f"I couldn't find any matching events in the catalog{where}."
        if offer:
            message += " " + offer["question"]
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
