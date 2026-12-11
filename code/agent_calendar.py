"""Conversational calendar-proposal workflow for the agent.

Every path in this module stops at an exact backend preview. Approval tokens
and mutation commits remain outside the model/tool boundary and are handled by
the trusted server confirmation endpoint.
"""

from datetime import date, datetime, time, timedelta
import re
import time as time_module
from zoneinfo import ZoneInfo

import calendar_approval

from conversation_text import (_explicit_entry_number,
                               _explicit_id_resolution,
                               _filter_reference_times, _position_resolution)
from event_retrieval import NY
from style_policy import CHAT_APPROVAL_MESSAGE


class CalendarWorkflow:
    """Calendar-preview behavior for Agent; it relies on the host for shared resolution."""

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

    def _answer_pending_calendar(self, session, text, trace, *, answer=None):
        lower = " ".join(text.casefold().split())
        pending = session.pending_calendar
        if answer is None and re.fullmatch(r"(?:cancel|never mind|stop)[.!]?", lower) and (pending or session.pending_preview):
            preview = session.pending_preview or {}
            if preview.get("preview_id") and self.calendar_tools is not None:
                self.calendar_tools.cancel_calendar_preview(preview["preview_id"])
            session.pending_calendar = None
            session.pending_preview = None
            return self._reply("Cancelled. Your calendar is unchanged.",
                               trace=trace)
        if pending is None:
            if (answer is None and session.pending_preview and not session.pending_relaxation
                    and re.fullmatch(r"(?:yes|yeah|yep|ok(?:ay)?|sure|confirm)[.!]?", lower)):
                return self._reply(CHAT_APPROVAL_MESSAGE,
                                   trace=trace, needs_clarification=True)
            return None

        state = pending.get("state")
        if answer is not None and state in {"choose_event", "choose_entry"} and "target" not in answer:
            return None
        if state == "choose_event":
            pool = self._pending_occurrence_pool(session, pending)
            occurrence, matches = self._resolve_occurrence(
                session, {"target": text}, candidates=pool)
            if occurrence is None:
                if matches:
                    pending["candidate_ids"] = [item["event_id"] for item in matches]
                    pending["candidates"] = [dict(item) for item in matches]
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
            if answer is None:
                end = self._end_time_answer(text, start)
            elif "duration_minutes" in answer:
                end = start + timedelta(minutes=answer["duration_minutes"])
            elif "end_time" in answer:
                end = datetime.combine(start.date(), time.fromisoformat(answer["end_time"]),
                                       tzinfo=start.tzinfo)
            else:
                return None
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
        except calendar_approval.DuplicateEntry:
            call["status"] = "error"
            call["detail"] = "duplicate_entry"
            return self._reply(
                "That's already on your calendar for the same day and time, so I didn't add it again.",
                trace=trace)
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
            warning = " Heads up: this overlaps something already on your calendar."
        elif conflict is None and action != "remove":
            warning = " I couldn't check your calendar for overlaps, so I'm not treating it as free."
        else:
            warning = ""
        message = ("Here's the exact change. Press Confirm to save it or Cancel to drop it; "
                   "typing “yes” here won't change your calendar." + warning)
        return self._reply(
            message, trace=trace,
            proposal={"status": "approval_required", "preview_id": preview_id,
                      "action": action, "conflict": conflict},
        )

    def _propose_event_add(self, session, calendar, trace, known=None, *, custom_end=None):
        if known is not None:
            # A row the server itself showed this browser (another chat, or
            # Today's picks); it carries the same verified fields as a result row.
            occurrence, matches = dict(known), [known]
        elif not session.last_occurrences:
            return self._reply(
                "Search first and choose a specific shift; I don't "
                "have a verified event occurrence to add yet.",
                trace=trace, needs_clarification=True)
        else:
            occurrence, matches = self._resolve_occurrence(session, calendar)
        if occurrence is None:
            if matches:
                session.pending_calendar = {
                    "state": "choose_event", "calendar": calendar,
                    "candidate_ids": [item["event_id"] for item in matches],
                    "candidates": [dict(item) for item in matches],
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
        def note_earlier_reference(response):
            if occurrence.get("from_earlier_search") and response.get("message"):
                response["message"] = (
                    "That shift is from your earlier search results, not the "
                    "current list. " + response["message"])
            return response

        def ask_for_end_time(message):
            session.pending_calendar = {
                "state": "need_end_time", "action": "add", "fields": fields,
            }
            return self._reply(message, trace=trace,
                               needs_clarification=True)

        end_message = ("That shift doesn't publish an end time. What concrete "
                       "end time should I use (for example “5 pm”), or say cancel?")
        end_day = occurrence.get("end_date") or occurrence["start_date"]
        try:
            end = datetime.combine(
                date.fromisoformat(end_day),
                time.fromisoformat(occurrence.get("end_time") or ""), tzinfo=zone)
        except ValueError:
            end = None
            if occurrence.get("end_time"):
                end_message = ("That shift's published end time is invalid or missing. "
                               "What concrete end time should I use?")
        if end is not None and end <= start:
            end_message = ("That shift's published end time is not after its start. "
                           "What concrete end time should I use instead?")
        if end is None or end <= start:
            if custom_end is None:
                response = ask_for_end_time(end_message)
                response["needs_end_time"] = True
                return response
            try:
                end = datetime.strptime(custom_end, "%Y-%m-%dT%H:%M").replace(tzinfo=zone)
                if end <= start:
                    raise ValueError
            except (ValueError, TypeError):
                response = self._reply("Enter an end date and time after the start.",
                                       trace=trace, needs_clarification=True)
                response["needs_end_time"] = True
                return response
        fields["ends_at"] = end.isoformat()
        return note_earlier_reference(self._preview(session, trace, "add", **fields))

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
        return (filtered[0] if len(filtered) == 1 else None), filtered

    def _resolve_entry_or_ask(self, session, calendar, trace):
        if calendar.get("target") == "@recent":
            entry = next((e for e in self.store.list_calendar_entries()
                          if e["entry_id"] == session.recent_calendar_id), None)
            if entry is None:
                return None, self._reply("Which calendar entry and date do you mean?",
                                         trace=trace, needs_clarification=True)
            return entry, None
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

    def propose_event_occurrence(self, session, event_id, occurrence=None, *, custom_end=None):
        """Trusted UI shortcut: propose adding one already-displayed shift.

        occurrence is the server's own copy of a row shown elsewhere in this
        browser session; it is never taken from the browser.
        """
        trace = {"tool_calls": [], "model_calls": 0}
        return self._propose_event_add(
            session, {"operation": "add_event", "event_id": event_id}, trace,
            known=occurrence if occurrence and occurrence.get("event_id") == event_id else None,
            custom_end=custom_end)

    def propose_calendar_form(self, session, operation, entry_id=None, **fields):
        """Use the same preview and undo rules for the calendar dialog."""
        trace = {"tool_calls": [], "model_calls": 0}
        if operation in {"undo", "redo"}:
            return self._handle_undo(session, trace, redo=operation == "redo")
        if operation == "remove":
            return self.propose_entry_removal(session, entry_id)
        if operation not in {"add", "edit"}:
            raise ValueError("Unknown calendar action")
        return self._preview(session, trace, operation, entry_id=entry_id, **fields)

    def propose_entry_removal(self, session, entry_id):
        """Trusted UI shortcut: propose removing one saved entry; still needs the preview's Confirm."""
        trace = {"tool_calls": [], "model_calls": 0}
        return self._preview(session, trace, "remove", entry_id=entry_id)

    def _handle_undo(self, session, trace, *, redo=False):
        """Preview undo of the latest change, or redo of the latest undo."""
        trace["workflow"] = "calendar"
        if self.calendar_tools is None:
            return self._reply(
                "Calendar proposals are not configured in this run.",
                trace=trace, error=True)
        mutation = self.calendar_tools.last_committed_change()
        undone = bool(mutation and (mutation.get("history") or {}).get("operation") == "undo")
        if redo and not undone:
            return self._reply("There is no calendar undo to redo.", trace=trace)
        if not redo and undone:
            return self._reply("The last change is already undone. You can redo it.",
                               trace=trace)
        if not mutation:
            return self._reply(
                "There is no committed calendar change to undo. Changes are "
                "undoable only after you confirm them in the preview panel.",
                trace=trace, needs_clarification=True)
        action = mutation.get("action")
        before = mutation.get("before") or {}
        entry_id = mutation.get("entry_id")
        if action == "add":
            inverse, fields = "remove", {}
        elif action == "remove":
            inverse = "add"
            entry_id = None
            fields = {key: before.get(key) for key in
                      ("title", "location", "starts_at", "ends_at", "event_id", "source_url")}
        elif action == "edit":
            inverse = "edit"
            fields = {key: before[key] for key in ("title", "starts_at", "ends_at")
                      if before.get(key) is not None}
            # Edit changes drop None values, so a missing original location is
            # restored by explicitly clearing it with a blank value.
            fields["location"] = before.get("location") or ""
        else:
            return self._reply(
                "There is no committed calendar change to undo.",
                trace=trace, needs_clarification=True)
        if inverse in {"edit", "remove"} and not any(
                entry.get("entry_id") == entry_id
                for entry in self.store.list_calendar_entries()):
            return self._reply(
                "The entry that change affected is no longer on your "
                "calendar, so there is nothing to undo it against.",
                trace=trace, needs_clarification=True)
        history = {"operation": "redo" if redo else "undo", "revision": mutation["revision"]}
        return self._preview(session, trace, inverse, entry_id=entry_id,
                             history=history, **fields)
