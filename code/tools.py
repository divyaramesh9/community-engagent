"""Calendar, event search, travel time, and forecast tools for the civic event agent.

Create CalendarTools with the same UserStore the agent uses for retrieval.
Inputs use ISO 8601 datetimes with an explicit UTC offset, for example
2026-12-01T18:30:00-05:00. Outputs contain JSON-compatible values.
"""

from dataclasses import asdict, fields
from datetime import date, datetime, time, timezone
from functools import lru_cache
import json
from math import isfinite
import os
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from event_retrieval import (
    BROWSE_ALL_QUERY, DB_PATH as EVENT_DB_PATH, EventFilters, NoRoute,
    ProviderError, phrase, search_events)
from scrape_events import live_source_verifier
import calendar_approval
from user_db import UserStore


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
                 source_verifier_factory=live_source_verifier):
        if not callable(ranker):
            raise ValueError("ranker must be callable")
        self.store = store
        self.ranker = ranker
        self.db_path = db_path
        self.travel_time = travel_time
        self.source_verifier_factory = source_verifier_factory

    def search_events(
        self, query: str, *, filters: dict | None = None, limit: int = 8,
        origin: str | None = None, method: str | None = None,
        departure_time: str | None = None,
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
        whose setting could not be determined.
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
        return asdict(search_events(
            ranking_query, EventFilters(**options), limit=min(limit, 8),
            user_store=self.store, db_path=self.db_path, ranker=self.ranker,
            travel_time=travel_time,
            precipitation_probability=event_precipitation_probability(),
            verify_source=self.source_verifier_factory(),
        ))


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
    ) -> dict:
        """Propose a calendar change and return its preview ID for user confirmation."""
        return self.edit_calendar(
            action, entry_id=entry_id, title=title, location=location,
            starts_at=starts_at, ends_at=ends_at, event_id=event_id, source_url=source_url,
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
    ) -> dict:
        """Prepare a preview, or commit the exact fields with a trusted approval token."""
        changes = {k: v for k, v in dict(title=title, location=location, starts_at=starts_at,
                   ends_at=ends_at, event_id=event_id, source_url=source_url).items() if v is not None}
        if approval_token is None:
            ref = calendar_approval.preview(self.store, action, entry_id, **changes)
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


def event_precipitation_probability():
    geocodes = lru_cache(maxsize=None)(geocode_location)

    @lru_cache(maxsize=None)
    def lookup(location, start_hour):
        forecast = get_weather_forecast(location, start_hour, _geocode=geocodes)
        if forecast.get("status") != "ok":
            return None
        percent = ((forecast.get("precipitation") or {}).get("probability") or {}).get("percent")
        return percent if type(percent) in (int, float) else None

    def probability(event):
        location = event_location(event)
        if not location or not event["start_time"]:
            return None
        try:
            start = datetime.fromisoformat(f"{event['start_date']}T{event['start_time']}")
            if start.tzinfo is None:
                start = start.replace(tzinfo=ZoneInfo(event["timezone"]))
        except (ValueError, ZoneInfoNotFoundError):
            return None
        start_hour = start.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        return lookup(location, start_hour.isoformat())

    return probability


def get_travel_time(
    origin: str, destination: str, method: str, *, departure_time: str | None = None,
    arrival_time: str | None = None,
) -> dict:
    """Estimate travel duration in minutes. Optional offset-aware times are a
    departure or, for public transit only, an arrival target."""
    origin = location_text(origin, "origin")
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
