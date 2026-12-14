"""Standalone travel/weather workflow mixed into the conversational agent.

This module owns occurrence-specific travel and weather clarification,
provider-bound execution, partial-failure handling, and factual formatting. It
never mutates search filters, preferences, feedback, or calendar entries.
"""

import concurrent.futures
from datetime import date, datetime, time, timedelta
from math import isfinite
import os
import re
import time as time_module
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from conversation_terms import DAY_NAMES
from conversation_text import _plain_lower
from event_retrieval import NY, ProviderError
from interpretation_contract import preference_defaults
from response_formatting import _readable_date
from tools import event_location, get_travel_time, get_weather_forecast


class TravelWeatherWorkflow:
    """Travel/weather behavior for Agent; the host supplies shared state and replies."""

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
                    "candidates": [dict(item) for item in matches],
                }
                return self._reply(self._shift_choices(matches), trace=trace, needs_clarification=True)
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

    def _pending_event_fact_response(self, session, pending, text, trace, *, fact=None):
        """Answer a short factual interruption without losing pending state."""
        event_id = pending.get("event_id")
        if event_id is None:
            return None
        lower = _plain_lower(text)
        questionish = bool(re.match(
            r"^(?:wait[, ]+)?(?:what|what's|whats|when|when's|where|where's|how)\b",
            lower) or text.rstrip().endswith("?"))
        if fact is None and not questionish:
            return None
        occurrence = next((item for item in session.last_occurrences
                           if item.get("event_id") == event_id), None)
        if occurrence is None:
            return None
        facts = []
        if fact == "start" or (fact is None and re.search(r"\b(?:what time|when|start|starts|starting)\b", lower)):
            when = (_readable_date(occurrence.get("start_date"))
                    if occurrence.get("start_date") else "date unknown")
            if occurrence.get("start_time"):
                when += " at " + occurrence["start_time"]
            if occurrence.get("end_time"):
                when += ", ending at " + occurrence["end_time"]
            facts.append(f"The published start is {when}.")
        if fact == "location" or (fact is None and re.search(r"\b(?:where|location|venue|address)\b", lower)):
            facts.append("The published location is "
                         + (occurrence.get("display_location")
                            or occurrence.get("street_address") or occurrence.get("venue_name")
                            or occurrence.get("location_text") or "not published") + ".")
        if fact == "duration" or (fact is None and re.search(r"\b(?:how long|duration|last)\b", lower)):
            if occurrence.get("start_time") and occurrence.get("end_time"):
                facts.append("The published time window is "
                             + occurrence["start_time"] + "–" + occurrence["end_time"] + ".")
            else:
                facts.append("The listing does not publish enough time information to calculate a duration.")
        if not facts:
            return None

        if not pending.get("state"):
            return self._reply(" ".join(facts), trace=trace)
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

    def _answer_pending_travel_weather(self, session, text, trace, *, answer=None):
        pending = session.pending_travel_weather
        if pending is None:
            return None
        trace["workflow"] = "travel_weather"
        lower = " ".join(text.casefold().split())
        if answer is None and re.fullmatch(r"(?:cancel|never mind|stop)[.!]?", lower):
            session.pending_travel_weather = None
            return self._reply("Cancelled. No travel or weather check was made.",
                               trace=trace)

        if answer is None or "event_fact" in answer:
            interruption = self._pending_event_fact_response(
                session, pending, text, trace, fact=(answer or {}).get("event_fact"))
            if interruption is not None or answer is not None:
                return interruption

        state = pending.get("state")
        if state == "choose_occurrence":
            if answer is not None and "target" not in answer:
                return None
            pool = self._pending_occurrence_pool(session, pending)
            occurrence, matches = self._shift_answer(session, text, pool)
            if occurrence is None:
                if matches:
                    pending["candidate_ids"] = [item["event_id"] for item in matches]
                    pending["candidates"] = [dict(item) for item in matches]
                    session.pending_travel_weather = pending
                    return self._reply(self._shift_choices(matches), trace=trace, needs_clarification=True)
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
            if answer is not None:
                attendance = answer.get("attendance")
                if attendance is None:
                    return None
            elif re.search(r"\bin person\b|\bon[- ]site\b|\bphysical(?:ly)?\b", lower):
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
            value = (answer or {}).get("destination") if answer is not None else re.sub(r"^(?:use|destination is|the destination is)\s+", "",
                           text.strip(" ,.;?"), flags=re.I)
            question_like = bool(re.match(
                r"^(?:how|what|what's|whats|when|can|could|would|is|will|do|does)\b", lower))
            if not value or (answer is None and (
                    question_like or re.search(r"\b(?:unknown|not sure|no idea)\b", lower))):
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
            extracted = (self._extract_travel_inputs(text) if answer is None else
                         {key: answer[key] for key in ("origin", "method", "departure_time")
                          if key in answer})
            if answer is not None and not extracted:
                return None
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
        if not travel_input_question:
            # Keep only reusable lookup inputs. Recompute the destination and time for the new row.
            session.last_event_fact = None
            session.detail_options = []
            session.detail_card_target = ""
            session.selected_occurrence_id = occurrence["event_id"]
            session.last_lookup = {key: request[key] for key in
                                   ("travel", "weather", "origin", "method", "departure_time", "attendance")
                                   if key in request}
            session.last_lookup["event_id"] = occurrence["event_id"]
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
            "temperature", "precipitation", "resolved_location", "error_code")
            if result.get(key) is not None}
