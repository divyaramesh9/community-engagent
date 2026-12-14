"""Calendar, event search, travel time, and forecast tools for the civic event agent.

Create CalendarTools with the same UserStore the agent uses for retrieval.
Inputs use ISO 8601 datetimes with an explicit UTC offset, for example
2026-12-01T18:30:00-05:00. Outputs contain JSON-compatible values.
"""

import concurrent.futures
from contextlib import closing
from contextvars import ContextVar
from dataclasses import asdict, fields
from datetime import date, datetime, time, timezone
from functools import lru_cache
from itertools import combinations
import json
from math import isfinite
import os
import re
import sqlite3
from pathlib import Path
import time as time_module
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from event_retrieval import (
    BROWSE_ALL_QUERY, DB_PATH as EVENT_DB_PATH, EventFilters, NoRoute,
    ProviderError, catalog_title_match, phrase, search_events)
from scrape_events import live_source_verifier
import calendar_approval
from user_db import UserStore
from subway_stations import normalize_travel_origin


search_stage_reporter = ContextVar("search_stage_reporter", default=None)
display_details_registrar = ContextVar("display_details_registrar", default=None)


RELAXABLE_FILTERS = (
    ("borough requirement", ("boroughs",)),
    ("location requirement", ("location",)),
    ("date range", ("date_from", "date_to")),
    ("days of the week", ("weekdays",)),
    ("day-specific schedule", ("day_times",)),
    ("start-time window", ("start_time_from", "start_time_to")),
    ("attendance requirement", ("attendance_mode",)),
    ("indoor or outdoor requirement", ("setting", "include_unknown_setting")),
    ("travel-time limit", ("max_travel_minutes",)),
    ("calendar conflict requirement", ("avoid_calendar_conflicts",)),
    ("weather requirement", ("max_precipitation_probability",)),
)


def _find_filter_relaxation(options, probe, deadline, confirm=None):
    active = [(label, keys) for label, keys in RELAXABLE_FILTERS
              if any(options.get(key) is not None and options[key] is not False
                     and options[key] != () for key in keys)]
    # Try dropping expensive provider requirements first among equally small
    # options. This leaves more time to evaluate the other alternatives.
    active.sort(key=lambda item: not (
        set(item[1]) & {"max_travel_minutes", "max_precipitation_probability"}))
    for size in range(1, len(active) + 1):
        # Reserve time for combinations even if a provider is slow.
        per_probe = 0.55 if size == 1 and len(active) > 1 else 1.5
        for group in combinations(active, size):
            remaining = deadline - time_module.monotonic()
            if remaining <= 0:
                return None
            removed = {key for _, keys in group for key in keys}
            requirements = {key: value for key, value in options.items() if key not in removed}
            candidate = probe(requirements, min(remaining, per_probe))
            if not candidate.events:
                continue
            basis = "catalog"
            if confirm is not None:
                budget = min(1.5, deadline - time_module.monotonic())
                if budget > 0:
                    checked = confirm(requirements, budget)
                    if checked.events:
                        basis = "verified"
                    elif not (checked.verification_incomplete or checked.provider_errors):
                        continue
            return {
                "updates": {key: None for key in options if key in removed},
                "labels": [label for label, _ in group],
                "basis": basis,
            }
    return None


def parse_time(value, name):
    if not isinstance(value, str):
        raise ValueError(f"{name} must be an ISO 8601 datetime with a UTC offset")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{name} must be an ISO 8601 datetime with a UTC offset") from None
    if parsed.utcoffset() is None:
        raise ValueError(f"{name} must include a UTC offset")
    return parsed


def validate_entry_id(entry_id):
    if type(entry_id) is not int or not 0 < entry_id < 2**63:
        raise ValueError("entry_id must be a positive calendar entry ID")


class EventSearchTools:
    """Expose retrieval with the agent's configured ranker and local user store."""

    def __init__(self, store: UserStore, *, ranker, db_path=EVENT_DB_PATH, travel_time=None,
                 weather_forecast=None, include_event_weather=False,
                 source_verifier_factory=live_source_verifier):
        if not callable(ranker):
            raise ValueError("ranker must be callable")
        self.store = store
        self.ranker = ranker
        self.db_path = db_path
        self.travel_time = travel_time
        self.weather_forecast = weather_forecast
        self.include_event_weather = include_event_weather
        self.source_verifier_factory = source_verifier_factory

    def mentioned_catalog_title(self, text):
        uri = Path(self.db_path).resolve().as_uri() + "?mode=ro"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as db:
                return catalog_title_match(db, text)
        except sqlite3.Error:
            return None

    def search_events(
        self, query: str, *, filters: dict | None = None, limit: int = 8,
        origin: str | None = None, method: str | None = None,
        departure_time: str | None = None,
        preferred_availability: str | None = None,
        preferred_attendance_mode: str | None = None,
        preferred_setting: str | None = None,
        preferred_travel_minutes: float | None = None,
    ) -> dict:
        """Search local civic events using topical text and explicit hard filters.

        Use YYYY-MM-DD dates for date_from and date_to. Weekdays are integers
        from 0 (Monday) to 6 (Sunday). Use local HH:MM for start_time_from
        and start_time_to. Boroughs are a list.
        The result includes eligible events, their shift options, and counts
        of records excluded because a hard filter could not be verified.
        For a travel limit, supply an origin and a travel method. Whenever an
        origin and method are supplied, each result also includes
        travel_minutes — the estimated trip time to arrive by the event's
        start time (transit uses the arrival target; driving is traffic-aware
        around that time). Routes use the current departure by default. For a
        weather limit, set
        max_precipitation_probability (0–100) for the event's start hour.
        Leave setting unset unless the user requests an indoor/outdoor filter.
        With user approval, include_unknown_setting=True also allows shifts
        whose setting could not be determined. When include_event_weather is
        enabled, each returned card and grouped occurrence also carries a
        start-hour weather object with either forecast details or an explicit
        unavailability status.
        """
        if not isinstance(query, str):
            raise ValueError("query must be a string")
        if type(limit) is not int or limit < 0:
            raise ValueError("limit must be a nonnegative integer")
        if filters is not None and not isinstance(filters, dict):
            raise ValueError("filters must be an object")
        options = dict(filters or {})
        unknown = set(options) - {field.name for field in fields(EventFilters)}
        if unknown:
            raise ValueError("filters contains unsupported fields")
        for name in ("date_from", "date_to"):
            value = options.get(name)
            if value is not None:
                try:
                    parsed = date.fromisoformat(value)
                except (TypeError, ValueError):
                    raise ValueError(f"{name} must be YYYY-MM-DD") from None
                if parsed.isoformat() != value:
                    raise ValueError(f"{name} must be YYYY-MM-DD")
                options[name] = parsed
        for name in ("start_time_from", "start_time_to"):
            value = options.get(name)
            if value is not None:
                try:
                    parsed = time.fromisoformat(value)
                except (TypeError, ValueError):
                    raise ValueError(f"{name} must be a local time in HH:MM format") from None
                if parsed.tzinfo is not None or parsed.isoformat(timespec="minutes") != value:
                    raise ValueError(f"{name} must be a local time in HH:MM format")
                options[name] = parsed
        for name in ("weekdays", "boroughs"):
            if name in options:
                values = options[name]
                item_type = int if name == "weekdays" else str
                if not isinstance(values, (list, tuple)) or any(
                    type(value) is not item_type or (item_type is str and not value.strip())
                    for value in values
                ):
                    raise ValueError(f"{name} must be an array of {item_type.__name__} values")
                options[name] = tuple(values)
        if "avoid_calendar_conflicts" in options and type(options["avoid_calendar_conflicts"]) is not bool:
            raise ValueError("avoid_calendar_conflicts must be a boolean")
        travel_time = self.travel_time
        if travel_time is None and origin is not None and method is not None:
            origin = location_text(origin, "origin")
            method = travel_method(method)
            if departure_time is not None:
                departure = parse_time(departure_time, "departure_time")
                if method == "car" and departure < utc_now():
                    raise ValueError("car departure_time must be in the future")
            travel_time = event_travel_time(origin, method, departure_time)
        ranking_query = "" if query.strip().casefold() == BROWSE_ALL_QUERY else query
        weather = EventWeatherProvider(self.weather_forecast or get_weather_forecast)
        report_stage = search_stage_reporter.get()
        register_details = display_details_registrar.get()
        verify_source = self.source_verifier_factory()
        deadline = time_module.monotonic() + 23

        def run_search(requirements, result_limit, *, publisher=verify_source,
                       budget=None, relaxation_probe=False):
            stages = report_stage
            if relaxation_probe and report_stage is not None:
                stages = lambda name: report_stage("relaxation_" + name)
            return search_events(
                ranking_query, EventFilters(**requirements), limit=result_limit,
                user_store=self.store, db_path=self.db_path, ranker=self.ranker,
                travel_time=(travel_time if requirements.get("max_travel_minutes") is not None
                             or (not relaxation_probe and (
                                 register_details is None or preferred_travel_minutes is not None))
                             else None),
                precipitation_probability=weather.precipitation_probability,
                verify_source=publisher, report_stage=stages,
                verification_budget=(max(0, deadline - time_module.monotonic())
                                     if budget is None else budget),
                check_unknown_borough=False,
                preferred_availability=preferred_availability,
                preferred_attendance_mode=preferred_attendance_mode,
                preferred_setting=preferred_setting,
                preferred_travel_minutes=None if relaxation_probe else preferred_travel_minutes,
            )

        result = asdict(run_search(options, min(limit, 8)))
        result["filter_relaxation"] = None
        if limit and options and not result["events"]:
            probe_deadline = time_module.monotonic() + 7

            def catalog_probe(requirements, budget):
                return run_search(requirements, 1, publisher=None, budget=budget, relaxation_probe=True)

            def live_probe(requirements, budget):
                return run_search(requirements, 1, budget=budget, relaxation_probe=True)

            # A publisher fetch may still be running when the original search
            # reaches its deadline. Don't reuse its verifier concurrently.
            confirm = (live_probe if verify_source is not None
                       and not result["verification_incomplete"] else None)
            result["filter_relaxation"] = _find_filter_relaxation(
                options, catalog_probe, probe_deadline, confirm=confirm)
        if register_details is not None:
            optional_travel = (
                travel_time if options.get("max_travel_minutes") is None
                and preferred_travel_minutes is None else None
            )
            if optional_travel or self.include_event_weather:
                register_details(_display_lookup(
                    result["events"], optional_travel,
                    weather if self.include_event_weather else None,
                ), tuple(kind for kind, enabled in (
                    ("travel", bool(optional_travel)), ("weather", self.include_event_weather),
                ) if enabled))
        elif self.include_event_weather:
            if report_stage is not None:
                report_stage("result_weather")
            attach_event_weather(result.get("events") or [], weather, timeout=5)
        return result


class CalendarTools:
    def __init__(self, store: UserStore):
        self.store = store

    def check_calendar_conflict(
        self, starts_at: str, ends_at: str, *, exclude_entry_id: int | None = None,
    ) -> dict:
        """Return whether the interval overlaps."""
        if exclude_entry_id is not None:
            validate_entry_id(exclude_entry_id)
        conflicts = self.store.calendar_conflicts(
            parse_time(starts_at, "starts_at"),
            parse_time(ends_at, "ends_at"),
            exclude_entry_id=exclude_entry_id,
        )
        return {"has_conflict": bool(conflicts)}

    def preview_calendar_edit(
        self, action: str, *, entry_id: int | None = None,
        title: str | None = None, location: str | None = None,
        starts_at: str | None = None, ends_at: str | None = None,
        event_id: int | None = None, source_url: str | None = None,
        history: dict | None = None,
    ) -> dict:
        """Propose a calendar change and return its preview ID for user confirmation."""
        return self.edit_calendar(
            action, entry_id=entry_id, title=title, location=location,
            starts_at=starts_at, ends_at=ends_at, event_id=event_id, source_url=source_url,
            history=history,
        )

    def cancel_calendar_preview(self, preview_id):
        """Invalidate an unconfirmed preview; never touches calendar entries."""
        return calendar_approval.cancel_preview(self.store, preview_id)

    def last_committed_change(self):
        """The most recent committed calendar mutation, for undo proposals."""
        return calendar_approval.last_committed_change(self.store)

    def edit_calendar(
        self, action: str, *, entry_id: int | None = None,
        title: str | None = None, location: str | None = None,
        starts_at: str | None = None, ends_at: str | None = None,
        event_id: int | None = None,
        source_url: str | None = None, approval_token: str | None = None,
        history: dict | None = None,
    ) -> dict:
        """Prepare a preview, or commit the exact fields with a trusted approval token."""
        changes = {k: v for k, v in dict(title=title, location=location, starts_at=starts_at,
                   ends_at=ends_at, event_id=event_id, source_url=source_url).items() if v is not None}
        if approval_token is None:
            ref = calendar_approval.preview(self.store, action, entry_id, history=history, **changes)
            return {"status": "approval_required", "preview_id": ref}
        return calendar_approval.apply(self.store, approval_token, action, entry_id, **changes)


TRAVEL_MODES = {
    "car": "DRIVE",
    "public transit": "TRANSIT",
    "walk": "WALK",
    "bike": "BICYCLE",
}


def request_json(url, *, headers=None, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = Request(url, headers=headers or {}, data=data)
    try:
        with urlopen(request, timeout=15) as response:
            payload = json.load(response)
    except HTTPError as error:
        if error.code == 403:
            try:
                details = json.load(error).get("error", {})
                reasons = [item.get("reason") for key in ("errors", "details")
                           for item in details.get(key, []) if isinstance(item, dict)]
                if details.get("status") == "RESOURCE_EXHAUSTED" or any(reason in {
                    "rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded",
                    "quotaExceeded", "RATE_LIMIT_EXCEEDED", "QUOTA_EXCEEDED"} for reason in reasons):
                    raise ProviderError("rate_limit_or_quota") from None
            except (ValueError, TypeError, AttributeError):
                pass
        raise ProviderError({429: "rate_limit_or_quota", 401: "access_denied", 403: "access_denied"}.get(error.code, "service_failure")) from None
    except TimeoutError:
        raise ProviderError("timeout") from None
    except URLError as error:
        reason = getattr(error, "reason", None)
        if isinstance(reason, TimeoutError) or "timed out" in str(reason).casefold():
            raise ProviderError("timeout") from None
        raise ProviderError("service_failure") from None
    except ValueError:
        raise ProviderError("service_failure") from None
    if isinstance(payload, dict) and "error" in payload:
        details = payload["error"]
        status = details.get("status") if isinstance(details, dict) else None
        raise ProviderError({"RESOURCE_EXHAUSTED": "rate_limit_or_quota", "PERMISSION_DENIED": "access_denied",
                             "UNAUTHENTICATED": "access_denied"}.get(status, "service_failure"))
    if not isinstance(payload, dict):
        raise ProviderError("service_failure")
    return payload


def maps_key():
    key = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
    if not key:
        raise ProviderError("missing_key")
    return key


def utc_now():
    return datetime.now(timezone.utc)


def location_text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonempty address or place name")
    return value.strip()


def travel_method(method):
    normalized = " ".join(method.lower().split()) if isinstance(method, str) else ""
    if normalized not in TRAVEL_MODES:
        raise ValueError("method must be car, public transit, walk, or bike")
    return normalized


def event_location(event):
    if (event.get("resolved_attendance_mode") or event.get("attendance_mode")) == "online":
        return None
    borough = event.get("borough")
    for field in ("street_address", "venue_name", "location_text"):
        value = (event.get(field) or "").strip()
        normalized = phrase(value)
        if not normalized or re.match(r"^(?:https?://|www\.)", value, re.I):
            continue
        if re.match(r"^(?:tbd|tba|unavailable|not available|location not published|"
                    r"to be (?:announced|determined)|online|virtual|zoom|webex|remote)\b", normalized):
            continue
        if normalized == phrase(borough) or re.fullmatch(
            r"(?:brooklyn|manhattan|queens|(?:the )?bronx|staten island|nyc|new york(?: city)?|"
            r"uptown|downtown|midtown|harlem|(?:the )?(?:east|west) side)"
            r"(?: (?:ny|new york))?(?: \d{5})?(?: united states)?(?: map)?", normalized
        ):
            continue
        if field == "location_text" and not re.search(
            r"\b\d+\s+[^\d]|\b(?:park|library|hall|cent(?:er|re)|school|church|museum|"
            r"plaza|auditorium|campus|garden|trail|beach|greenway)\b", normalized
        ):
            continue
        return ", ".join(part for part in (value, borough, "New York City") if part)
    return None


def event_travel_time(origin, method, departure_time):
    explicit = parse_time(departure_time, "departure_time") if departure_time else None

    def reference(event):
        """Per-event timing anchor: the trip should arrive by the event start.

        Transit queries use the event start as the arrival target; driving
        uses it as a traffic-aware departure approximation; walk/bike are
        time-independent. Falls back to depart-now when the start is unknown
        or already past."""
        if explicit is not None:
            return explicit.isoformat(), "departure"
        if method in {"walk", "bike"}:
            return None, None
        start_date, start_time = event.get("start_date"), event.get("start_time")
        if not start_date or not start_time:
            return None, None
        try:
            start = datetime.fromisoformat(f"{start_date}T{start_time}")
            if start.tzinfo is None:
                start = start.replace(tzinfo=ZoneInfo(event["timezone"]))
        except (ValueError, KeyError, ZoneInfoNotFoundError):
            return None, None
        if start.astimezone(timezone.utc) < utc_now():
            return None, None
        if method == "public transit":
            return start.isoformat(), "arrival"
        return start.isoformat(), "departure"

    @lru_cache(maxsize=None)
    def lookup(destination, reference_iso, kind):
        route = get_travel_time(
            origin, destination, method,
            departure_time=reference_iso if kind == "departure" else None,
            arrival_time=reference_iso if kind == "arrival" else None,
        )
        if route.get("status") == "no_route":
            raise NoRoute()
        return route["duration_minutes"]

    def minutes(event):
        destination = event_location(event)
        if not destination:
            return None
        reference_iso, kind = reference(event)
        return lookup(destination, reference_iso, kind)

    return minutes


WEATHER_DETAIL_KEYS = (
    "status", "provider", "location", "date_time", "resolved_location",
    "forecast_start", "forecast_end", "conditions", "temperature",
    "feels_like_temperature", "precipitation", "wind", "relative_humidity",
    "error_code",
)


def public_weather_details(result):
    """Return the JSON-safe forecast contract exposed on event cards."""
    if not isinstance(result, dict):
        return {"status": "forecast_unavailable"}
    details = {key: result.get(key) for key in WEATHER_DETAIL_KEYS
               if result.get(key) is not None}
    if "status" not in details:
        details["status"] = "forecast_unavailable"
    return details


class EventWeatherProvider:
    """Resolve and cache occurrence start-hour forecasts for one search."""

    def __init__(self, forecast):
        if not callable(forecast):
            raise ValueError("weather forecast provider must be callable")
        self.forecast = forecast
        self.geocodes = lru_cache(maxsize=None)(geocode_location)
        self.lookup = lru_cache(maxsize=None)(self._fetch)
        self.failures = {}
        self.systemic_failure = None

    def _fetch(self, location, start_hour):
        if self.forecast is get_weather_forecast:
            return self.forecast(location, start_hour, _geocode=self.geocodes)
        return self.forecast(location, start_hour)

    @staticmethod
    def _start_hour(event):
        if not event.get("start_date") or not event.get("start_time"):
            return None
        try:
            start = datetime.fromisoformat(f"{event['start_date']}T{event['start_time']}")
            if start.tzinfo is None:
                start = start.replace(tzinfo=ZoneInfo(event["timezone"]))
        except (ValueError, KeyError, ZoneInfoNotFoundError):
            return None
        return start.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)

    def prepare(self, event):
        """Return an immediate status plus no key, or None plus a lookup key."""
        mode = event.get("resolved_attendance_mode") or event.get("attendance_mode")
        if mode == "online":
            return {"status": "not_applicable_online"}, None
        location = event_location(event)
        if not location:
            return {"status": "location_unavailable"}, None
        start_hour = self._start_hour(event)
        if start_hour is None:
            return {"status": "time_unavailable", "location": location}, None
        start_iso = start_hour.isoformat()
        current_hour = utc_now().replace(minute=0, second=0, microsecond=0)
        hours = int((start_hour - current_hour).total_seconds() // 3600) + 1
        if not 1 <= hours <= 240:
            return {"status": "outside_forecast_window",
                    "location": location, "date_time": start_iso}, None
        return None, (location, start_iso)

    def tracked_lookup(self, location, start_hour):
        key = (location, start_hour)
        if key in self.failures:
            raise self.failures[key]
        if self.systemic_failure is not None:
            raise self.systemic_failure
        try:
            return self.lookup(location, start_hour)
        except (ProviderError, ValueError) as error:
            self.failures[key] = error
            if isinstance(error, ProviderError) and error.code in {
                "missing_key", "access_denied", "rate_limit_or_quota", "timeout",
            }:
                self.systemic_failure = error
            raise

    def forecast_for_event(self, event):
        immediate, key = self.prepare(event)
        if immediate is not None:
            return immediate
        return self.tracked_lookup(*key)

    def precipitation_probability(self, event):
        forecast = self.forecast_for_event(event)
        if forecast.get("status") != "ok":
            return None
        percent = ((forecast.get("precipitation") or {}).get("probability") or {}).get("percent")
        return percent if type(percent) in (int, float) else None

    def public_lookup(self, location, start_hour):
        """Fetch one cached forecast without letting enrichment break search."""
        unavailable = {"location": location, "date_time": start_hour}
        try:
            return public_weather_details(self.tracked_lookup(location, start_hour))
        except ProviderError as error:
            return dict(unavailable, status="provider_error", error_code=error.code)
        except ValueError:
            return dict(unavailable, status="invalid_arguments")
        except Exception:
            return dict(unavailable, status="provider_error", error_code="service_failure")


def event_precipitation_probability(forecast=None):
    """Compatibility wrapper for callers that only need the filter callback."""
    provider = EventWeatherProvider(forecast or get_weather_forecast)
    return provider.precipitation_probability


def _occurrence_event_copy(card, option):
    """Combine a sparse grouped occurrence with its series location metadata."""
    merged = dict(card)
    for key in (
        "event_id", "start_date", "start_time", "end_date", "end_time",
        "timezone", "registration_url", "display_location", "venue_name",
        "street_address", "location_text", "borough", "attendance_mode",
        "resolved_attendance_mode", "setting",
    ):
        if option.get(key) is not None:
            merged[key] = option[key]
    return merged


def _display_lookup(events, travel_time, weather):
    """Build a lookup restricted to rows selected by this exact search."""
    rows = {
        row["event_id"]: row
        for event in events
        for row in (event.get("occurrences") or [event])
    }

    def lookup(event_id, kind):
        event = rows.get(event_id)
        if event is None:
            return None
        if kind == "travel" and travel_time is not None:
            minutes = event.get("travel_minutes")
            if minutes is None:
                try:
                    minutes = travel_time(event)
                except NoRoute:
                    return {"travel_status": "no_route"}
                except ProviderError as error:
                    return {"travel_status": error.code}
                except (ValueError, OSError):
                    return {"travel_status": "service_failure"}
            if minutes is not None and isfinite(minutes) and minutes >= 0:
                return {"travel_minutes": minutes}
            return {"travel_status": "location_unavailable"}
        if kind == "weather" and weather is not None:
            immediate, key = weather.prepare(event)
            forecast = (public_weather_details(immediate) if immediate is not None
                        else weather.public_lookup(*key))
            return {"weather": forecast}
        return None

    return lookup


def attach_event_weather(events, provider, *, max_workers=4, timeout=10):
    """Attach occurrence-specific weather objects to search-result cards.

    The provider is shared with precipitation filtering, so a hard weather
    filter does not cause a second provider request for the same forecast hour.
    Immediate statuses (online, missing place/time) cost no provider call;
    distinct in-window location/hour pairs are fetched with bounded parallelism.
    Enrichment has its own deadline so a slow weather provider cannot make an
    otherwise successful search unavailable.
    """
    pending = []

    def prepare(target, event):
        immediate, key = provider.prepare(event)
        if immediate is not None:
            target["weather"] = public_weather_details(immediate)
        else:
            pending.append((target, key))

    for event in events:
        prepare(event, event)
        for option in event.get("occurrences") or []:
            prepare(option, _occurrence_event_copy(event, option))

    keys = list(dict.fromkeys(key for _target, key in pending))
    if not keys:
        return
    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=min(max_workers, len(keys)))
    futures = {
        key: executor.submit(provider.public_lookup, *key)
        for key in keys
    }
    deadline = time_module.monotonic() + timeout
    by_key = {}
    try:
        for key, future in futures.items():
            location, start_hour = key
            try:
                remaining = deadline - time_module.monotonic()
                if future.done():
                    by_key[key] = future.result(timeout=0)
                elif remaining <= 0:
                    raise concurrent.futures.TimeoutError()
                else:
                    by_key[key] = future.result(timeout=remaining)
            except concurrent.futures.TimeoutError:
                by_key[key] = {"status": "timeout", "location": location,
                               "date_time": start_hour}
            except Exception:
                by_key[key] = {"status": "provider_error", "error_code": "service_failure",
                               "location": location, "date_time": start_hour}
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    for target, key in pending:
        target["weather"] = dict(by_key[key])


def get_travel_time(
    origin: str, destination: str, method: str, *, departure_time: str | None = None,
    arrival_time: str | None = None,
) -> dict:
    """Estimate travel duration in minutes. Optional offset-aware times are a
    departure or, for public transit only, an arrival target."""
    origin = normalize_travel_origin(location_text(origin, "origin"))
    destination = location_text(destination, "destination")
    method = travel_method(method)
    mode = TRAVEL_MODES[method]
    if departure_time is not None and arrival_time is not None:
        raise ValueError("departure_time and arrival_time are mutually exclusive")
    departure = parse_time(departure_time, "departure_time") if departure_time is not None else None
    arrival = parse_time(arrival_time, "arrival_time") if arrival_time is not None else None
    use_departure = departure is not None and mode in {"DRIVE", "TRANSIT"}
    use_arrival = arrival is not None and mode == "TRANSIT"
    if arrival is not None and mode != "TRANSIT":
        raise ValueError("arrival_time is only supported for public transit")
    if departure is not None and mode == "DRIVE" and departure < utc_now():
        raise ValueError("car departure_time must be in the future")

    body = {
        "origin": {"address": origin},
        "destination": {"address": destination},
        "travelMode": mode,
    }
    if mode == "DRIVE":
        body["routingPreference"] = "TRAFFIC_AWARE"
    if use_departure:
        body["departureTime"] = departure.astimezone(timezone.utc).isoformat()
    if use_arrival:
        body["arrivalTime"] = arrival.astimezone(timezone.utc).isoformat()
    if os.environ.get("ENGAGENT_ROUTE_DEBUG") == "1":
        print("ROUTE DEBUG", json.dumps(body, ensure_ascii=False), flush=True)
    response = request_json(
        "https://routes.googleapis.com/directions/v2:computeRoutes",
        headers={
            "Content-Type": "application/json",
            "X-Goog-Api-Key": maps_key(),
            "X-Goog-FieldMask": "routes.duration,routes.distanceMeters,routes.warnings",
        },
        body=body,
    )
    result = {
        "provider": "Google Maps",
        "method": method,
        "departure_time_used": use_departure,
        "requested_departure_time": departure_time,
        "requested_arrival_time": arrival_time,
        "timing": ("requested_departure" if use_departure else
                   "requested_arrival" if use_arrival else (
                       "time_independent" if mode in {"WALK", "BICYCLE"} else "depart_now"
                   )),
    }
    routes = response.get("routes", [])
    if not isinstance(routes, list) or (routes and not isinstance(routes[0], dict)):
        raise ProviderError("service_failure")
    if not routes:
        return dict(result, status="no_route", duration_minutes=None)
    route = routes[0]
    duration = route.get("duration", "")
    try:
        seconds = float(duration[:-1]) if isinstance(duration, str) and duration.endswith("s") else -1
    except ValueError:
        seconds = -1
    if not isfinite(seconds) or seconds < 0:
        raise ProviderError("service_failure")
    return dict(
        result, status="ok", duration_minutes=seconds / 60,
        distance_meters=route.get("distanceMeters"), warnings=route.get("warnings", []),
    )


def geocode_location(location, key):
    geocode = request_json(
        "https://maps.googleapis.com/maps/api/geocode/json?"
        + urlencode({"address": location, "key": key}),
    )
    if geocode.get("status") == "ZERO_RESULTS":
        return None
    if geocode.get("status") != "OK" or not geocode.get("results"):
        raise ProviderError({"OVER_QUERY_LIMIT": "rate_limit_or_quota", "OVER_DAILY_LIMIT": "rate_limit_or_quota",
                             "REQUEST_DENIED": "access_denied"}.get(geocode.get("status"), "service_failure"))
    place = geocode["results"][0]
    try:
        coords = place["geometry"]["location"]
        return coords["lat"], coords["lng"], place.get("formatted_address", location)
    except (KeyError, TypeError, AttributeError):
        raise ProviderError("service_failure") from None


def get_weather_forecast(location: str, date_time: str, *, _geocode=geocode_location) -> dict:
    """Return the forecast for the hour containing an offset-aware date_time."""
    location = location_text(location, "location")
    target = parse_time(date_time, "date_time").astimezone(timezone.utc)
    current_hour = utc_now().replace(minute=0, second=0, microsecond=0)
    hours = int((target - current_hour).total_seconds() // 3600) + 1
    result = {"provider": "Google Maps Weather", "location": location, "date_time": date_time}
    if not 1 <= hours <= 240:
        return dict(result, status="outside_forecast_window")

    key = maps_key()
    place = _geocode(location, key)
    if place is None:
        return dict(result, status="location_not_found")
    latitude, longitude, resolved_location = place
    params = {
        "location.latitude": latitude,
        "location.longitude": longitude,
        "hours": hours, "pageSize": 24, "unitsSystem": "IMPERIAL",
    }
    result["resolved_location"] = resolved_location
    for _ in range(10):
        page = request_json(
            "https://weather.googleapis.com/v1/forecast/hours:lookup?" + urlencode(params),
            headers={"X-Goog-Api-Key": key},
        )
        hours_list = page.get("forecastHours", [])
        if not isinstance(hours_list, list):
            raise ProviderError("service_failure")
        for forecast in hours_list:
            try:
                interval = forecast["interval"]
                start = parse_time(interval["startTime"], "startTime")
                end = parse_time(interval["endTime"], "endTime")
            except (TypeError, ValueError, KeyError):
                raise ProviderError("service_failure") from None
            if start <= target < end:
                return dict(
                    result, status="ok", forecast_start=interval["startTime"],
                    forecast_end=interval["endTime"],
                    conditions=forecast.get("weatherCondition", {}).get("description", {}).get("text"),
                    temperature=forecast.get("temperature"),
                    feels_like_temperature=forecast.get("feelsLikeTemperature"),
                    precipitation=forecast.get("precipitation"),
                    wind=forecast.get("wind"),
                    relative_humidity=forecast.get("relativeHumidity"),
                )
        token = page.get("nextPageToken")
        if not token or token == params.get("pageToken"):
            break
        params["pageToken"] = token
    return dict(result, status="forecast_unavailable")
