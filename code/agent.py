"""Stage 1 conversational agent for the NYC civic event catalog.

The agent interprets one user turn at a time into a validated structured
request, merges approved preferences from the UserStore, calls
EventSearchTools.search_events (the only registered tool), and formats a
grounded response. The language model only produces an interpretation;
all validation, filter merging, tool invocation, and result formatting
happen here. The model never sees publisher content, never picks tools,
and never receives database or calendar access.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, time
import json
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
    pending_clarification: dict | None = None
    pending_relaxation: dict | None = None
    last_event_ids: list = field(default_factory=list)
    history: list = field(default_factory=list)  # [{"user":..., "assistant":...}]

    def snapshot(self):
        """State shared with the interpreter. Contains no publisher content."""
        return {
            "query": self.query,
            "filters": self.filters,
            "travel": self.travel,
            "soft_preferences": self.soft_preferences,
            "pending_clarification": self.pending_clarification,
            "pending_relaxation": self.pending_relaxation,
            "last_event_ids": self.last_event_ids,
        }


def _require(condition, message):
    if not condition:
        raise InterpretationError(message)


def _optional_str(value, name, *, allow_empty=False):
    if value is None:
        return None
    _require(isinstance(value, str) and (allow_empty or value.strip()),
             f"{name} must be a nonempty string")
    return value.strip()


def _canonical_borough(value):
    _require(isinstance(value, str), "boroughs must be strings")
    name = BOROUGHS.get(" ".join(value.strip().casefold().split()))
    _require(name is not None,
             f"borough must be one of Bronx, Brooklyn, Manhattan, Queens, Staten Island")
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


FILTER_VALIDATORS = {
    "date_from": lambda v: _valid_date(v, "date_from"),
    "date_to": lambda v: _valid_date(v, "date_to"),
    "weekdays": _valid_weekdays,
    "start_time_from": lambda v: _valid_time(v, "start_time_from"),
    "start_time_to": lambda v: _valid_time(v, "start_time_to"),
    "boroughs": lambda v: tuple(_canonical_borough(b) for b in v)
        if isinstance(v, (list, tuple)) and v
        else _require(False, "boroughs must be a nonempty array"),
    "location": lambda v: _optional_str(v, "location"),
    "attendance_mode": lambda v: (
        v if _optional_str(v, "attendance_mode") in ATTENDANCE_MODES
        else _require(False, "attendance_mode must be online, in_person, or hybrid")),
    "setting": lambda v: (
        v if _optional_str(v, "setting") in SETTINGS
        else _require(False, "setting must be indoor or outdoor")),
    "include_unknown_setting": lambda v: (
        v if type(v) is bool
        else _require(False, "include_unknown_setting must be a boolean")),
    "avoid_calendar_conflicts": lambda v: (
        v if type(v) is bool
        else _require(False, "avoid_calendar_conflicts must be a boolean")),
    "max_travel_minutes": lambda v: _valid_number(v, "max_travel_minutes"),
    "max_precipitation_probability": lambda v: _valid_number(
        v, "max_precipitation_probability", maximum=100),
}


def validate_interpretation(raw):
    """Validate and normalize the interpreter's structured output.

    Returns a dict with action, reset, query, filter_updates, remove_filters,
    travel, relaxation, clarify, message, and soft keys. Rejects anything the
    search contract does not support so no invented filter reaches the tool.
    """
    _require(isinstance(raw, dict), "interpretation must be an object")
    allowed = {"action", "reset", "query", "filter_updates", "remove_filters",
               "travel", "relaxation", "clarify", "message", "soft"}
    _require(not (set(raw) - allowed), "interpretation has unsupported fields")
    action = raw.get("action")
    _require(action in {"search", "clarify", "message"},
             "action must be search, clarify, or message")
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
                    normalized = " ".join(value.strip().casefold().split())
                    normalized = {"transit": "public transit",
                                  "subway": "public transit",
                                  "bus": "public transit",
                                  "walking": "walk",
                                  "driving": "car",
                                  "bike": "bike", "bicycle": "bike",
                                  "cycling": "bike"}.get(normalized, normalized)
                    _require(normalized in TRAVEL_METHODS,
                             "method must be car, public transit, walk, or bike")
                    value = normalized
                out["travel"][name] = value.strip()

    soft = raw.get("soft") or []
    _require(isinstance(soft, (list, tuple))
             and all(isinstance(s, str) and s.strip() for s in soft),
             "soft must be an array of strings")
    out["soft"] = [s.strip() for s in soft]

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
        if canon:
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
        normalized = " ".join(method.strip().casefold().split())
        normalized = {"transit": "public transit", "walking": "walk",
                      "driving": "car", "cycling": "bike"}.get(normalized, normalized)
        if normalized in TRAVEL_METHODS:
            travel["method"] = normalized
    interests = prefs.get("interests")
    hint = ", ".join(i.strip() for i in interests
                     if isinstance(i, str) and i.strip()) if isinstance(interests, list) else None
    return filters, travel, hint or None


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


def event_card(event):
    """Build a factual card directly from the search tool result."""
    setting = event.get("setting")
    urls, registration = _safe_links(event)
    card = {
        "event_id": event.get("event_id"),
        "title": event.get("title"),
        "description": event.get("description"),
        "organizer": event.get("organizer"),
        "event_type": event.get("event_type"),
        "borough": event.get("borough"),
        "display_location": event.get("display_location") or "Location not published",
        "resolved_attendance_mode": event.get("resolved_attendance_mode"),
        "setting": setting,
        "setting_label": (
            {"indoor": "Indoor", "outdoor": "Outdoor"}.get(setting)
            or "Indoor/outdoor setting unverified"),
        "start_date": event.get("start_date"),
        "start_time": event.get("start_time"),
        "end_date": event.get("end_date"),
        "end_time": event.get("end_time"),
        "timezone": event.get("timezone"),
        "source_urls": urls,
        "registration_url": registration,
        "travel_minutes": event.get("travel_minutes"),
        "precipitation_probability": event.get("precipitation_probability"),
        "occurrence_count": event.get("occurrence_count"),
        "occurrences": [],
    }
    for option in event.get("occurrences") or []:
        opt_urls, opt_registration = _safe_links(option)
        card["occurrences"].append({
            "event_id": option.get("event_id"),
            "start_date": option.get("start_date"),
            "start_time": option.get("start_time"),
            "end_date": option.get("end_date"),
            "end_time": option.get("end_time"),
            "timezone": option.get("timezone"),
            "display_location": option.get("display_location") or "Location not published",
            "resolved_attendance_mode": option.get("resolved_attendance_mode"),
            "setting": option.get("setting"),
            "setting_label": (
                {"indoor": "Indoor", "outdoor": "Outdoor"}.get(option.get("setting"))
                or "Indoor/outdoor setting unverified"),
            "source_urls": opt_urls,
            "registration_url": opt_registration,
            "travel_minutes": option.get("travel_minutes"),
            "precipitation_probability": option.get("precipitation_probability"),
        })
    return card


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
    notes = []
    if unknown.get("setting"):
        notes.append("some relevant listings don't say whether they're "
                     "indoors or outdoors")
    if unknown.get("borough"):
        notes.append("some listings don't publish a borough, so they "
                     "couldn't be checked against your borough requirement")
    if unknown.get("attendance_mode"):
        notes.append("some listings don't specify how to attend")
    if unknown.get("location"):
        notes.append("some listings don't publish a usable location")
    if unknown.get("start_time"):
        notes.append("some listings don't publish a start time")
    if unknown.get("calendar_conflict"):
        notes.append("availability couldn't be checked for some shifts")
    if unknown.get("source_status"):
        notes.append("some occurrences couldn't be verified against the "
                     "publisher's current listing")
    if unknown.get("travel_time"):
        notes.append("travel time couldn't be estimated for some options "
                     "(a missing venue, address, or provider error leaves it unknown)")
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

    def __init__(self, search_tools, store, interpreter, *, now=None,
                 model_calls=MAX_MODEL_CALLS):
        """search_tools exposes search_events(query, *, filters, limit, origin,
        method). interpreter is a callable taking a context dict and returning
        the raw interpretation object. now() returns the current NYC-local
        datetime and is injectable for tests."""
        self.search_tools = search_tools
        self.store = store
        self.interpreter = interpreter
        self.now = now or (lambda: datetime.now(NY))
        self.model_calls = max(1, model_calls)

    def new_session(self):
        return Session()

    # -- turn handling -----------------------------------------------------

    def handle(self, session, text):
        text = (text or "").strip()
        if not text:
            return self._reply(session, "Tell me what kind of civic or "
                               "community activity you're looking for.",
                               needs_clarification=True)
        trace = {"tool_calls": [], "model_calls": 0}
        try:
            response = self._dispatch(session, text, trace)
        except (InterpreterUnavailable, InterpretationError) as error:
            response = self._reply(session, str(error), trace=trace, error=True)
        session.history.append({"user": text, "assistant": response["message"]})
        del session.history[:-MAX_HISTORY * 2]
        return response

    def _dispatch(self, session, text, trace):
        interp = self._interpret(session, text, trace)

        if session.pending_relaxation and interp["relaxation"]:
            return self._handle_relaxation(session, interp, trace)
        session.pending_relaxation = None

        # Apply state updates before deciding the action so a clarification
        # still preserves any constraints the user just supplied.
        if interp["reset"]:
            session.filters, session.query, session.travel = {}, None, {}
        for name in interp["remove_filters"]:
            session.filters.pop(name, None)
        session.filters.update(interp["filter_updates"])
        if interp["query"]:
            session.query = interp["query"]
        session.travel.update(interp["travel"])
        if interp["soft"]:
            session.soft_preferences.extend(
                s for s in interp["soft"] if s not in session.soft_preferences)

        if interp["action"] == "clarify":
            session.pending_clarification = {"question": interp["clarify"]}
            return self._reply(session, interp["clarify"], trace=trace,
                               needs_clarification=True)
        if interp["action"] == "message":
            session.pending_clarification = None
            return self._reply(session, interp["message"], trace=trace)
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
        for attempt in range(self.model_calls):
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
            trace["interpretation"] = {k: v for k, v in interp.items()
                                       if v not in (None, {}, [], set(), False)}
            trace["interpretation"] = {
                k: (sorted(v) if isinstance(v, set) else v)
                for k, v in trace["interpretation"].items()}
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
        defaults, travel, interests = preference_defaults(self._preferences())
        filters = dict(defaults)
        filters.update(session.filters)
        travel = {**travel, **session.travel}
        query = session.query or interests or ""
        return query, filters, travel

    def _search(self, session, trace):
        query, filters, travel = self._effective(session)
        if not query.strip():
            question = ("What kind of civic or community activity are you "
                        "interested in — for example park cleanups, community "
                        "board meetings, or food pantry volunteering?")
            session.pending_clarification = {"question": question}
            return self._reply(session, question, trace=trace,
                               needs_clarification=True)

        if filters.get("include_unknown_setting") and not filters.get("setting"):
            filters.pop("include_unknown_setting")
        if (filters.get("date_from") and filters.get("date_to")
                and filters["date_from"] > filters["date_to"]):
            return self._reply(
                session, "Your date range ended up inverted — what dates "
                "should I use instead?", trace=trace, needs_clarification=True)
        if (filters.get("start_time_from") and filters.get("start_time_to")
                and filters["start_time_from"] > filters["start_time_to"]):
            return self._reply(
                session, "Your start-time window ended up inverted — what "
                "times should I use instead?", trace=trace,
                needs_clarification=True)
        missing_travel = (filters.get("max_travel_minutes") is not None
                          and not (travel.get("origin") and travel.get("method")))
        if missing_travel:
            question = ("To apply a travel-time limit I need your starting "
                        "point and how you'd travel (car, public transit, "
                        "walk, or bike). Where would you leave from, and how?")
            session.pending_clarification = {"question": question}
            return self._reply(session, question, trace=trace,
                               needs_clarification=True)
        session.pending_clarification = None

        applied = {"query": query, "filters": json.loads(json.dumps(filters)),
                   "origin": travel.get("origin"), "method": travel.get("method")}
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
                session,
                f"That search request was rejected ({error}). "
                "Your filters are unchanged — try rephrasing.",
                trace=trace, error=True, applied=applied)
        except Exception:
            call["status"] = "error"
            call["detail"] = "search_unavailable"
            return self._reply(
                session,
                "The event catalog could not be reached right now. "
                "Your filters are unchanged — please try again.",
                trace=trace, error=True, applied=applied)

        cards = [event_card(event) for event in result.get("events") or []]
        session.last_event_ids = [
            option["event_id"] for card in cards
            for option in (card["occurrences"] or [card])
        ]
        offer = _relaxation_offer(filters, result)
        message = self._result_message(query, filters, result, offer)
        if offer:
            session.pending_relaxation = {"updates": offer["updates"],
                                          "question": offer["question"]}
        return self._reply(
            session, message, trace=trace, applied=applied, events=cards,
            diagnostics={
                "eligible_count": result.get("eligible_count"),
                "unverified_counts": result.get("unverified_counts") or {},
                "provider_errors": result.get("provider_errors") or [],
                "no_route_count": result.get("no_route_count") or 0,
                "provider_skipped_counts": result.get("provider_skipped_counts") or {},
            },
            relaxation={"question": offer["question"]} if offer else None,
        )

    def _handle_relaxation(self, session, interp, trace):
        pending = session.pending_relaxation
        session.pending_relaxation = None
        if interp["relaxation"] == "decline":
            return self._reply(
                session, "No problem — I'll keep your original requirements.",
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

    def _reply(self, session, message, *, trace=None, needs_clarification=False,
               applied=None, events=None, diagnostics=None, relaxation=None,
               error=False):
        return {
            "message": message,
            "needs_clarification": needs_clarification,
            "applied": applied,
            "events": events or [],
            "diagnostics": diagnostics,
            "relaxation": relaxation,
            "error": error,
            "trace": trace or {"tool_calls": [], "model_calls": 0},
        }
