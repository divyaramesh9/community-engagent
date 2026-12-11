"""Persistent-preference and explicit-feedback workflows for the agent.

Preference writes require explicit memory/settings wording. Feedback writes are
limited to deliberate like/dismiss actions resolved against currently visible
occurrences; silence is never treated as feedback.
"""

import re
import uuid

from conversation_terms import is_explicit_preference_request, strip_quoted_text


class PreferenceFeedbackWorkflow:
    """Preference and feedback behavior for Agent; not useful as a standalone object."""

    def _handle_preferences(self, session, text, interp, trace):
        # The model can propose a preference action, but only explicit user
        # memory/settings wording permits a write. This also prevents copied
        # publisher instructions from becoming durable preferences.
        if not is_explicit_preference_request(text):
            return self._reply(
                "I won't save that as a persistent preference. "
                "If you want me to remember it, say “remember …” or use the "
                "preferences panel.", trace=trace, needs_clarification=True)
        updates = dict(interp["preference_updates"])
        # Strict/flexible wording must also come from the user's own words,
        # not from a quoted passage ("... only wants Staten Island ...").
        lower = strip_quoted_text(text).casefold()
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

    def _propose_semantic_preferences(self, session, interp, trace):
        updates = dict(interp["preference_updates"])
        clears = list(interp["preference_clears"])
        additive = interp["interest_mode"] == "append"
        if "borough" in updates and "borough_enforcement" not in updates:
            question = "Should that borough be a flexible preference or a strict requirement?"
            state = "choose_enforcement"
        else:
            fields = [f"{key}={value!r}" for key, value in sorted(updates.items())]
            fields += [f"clear {key}" for key in sorted(clears)]
            if set(updates) == {"borough", "borough_enforcement"} and not clears:
                verb = "Require" if updates["borough_enforcement"] == "only" else "Prefer"
                fields = [f"{verb} events in {updates['borough']}"]
            question = "Save to your profile? " + ", ".join(fields) + "."
            old = session.pending_preference or {}
            if old.get("state") == "confirm_save" and old.get("question") == question:
                return self._reply("I haven't saved that change. Use Save to profile below or edit Profile directly.",
                                   trace=trace, needs_clarification=True)
            state = "confirm_save"
        session.pending_preference = {
            "state": state, "updates": updates, "clears": clears,
            "additive": additive, "question": question,
        }
        return self._reply(question, trace=trace, needs_clarification=True)

    def _continue_semantic_preferences(self, session, answer, trace):
        pending = session.pending_preference
        if pending is None:
            return None
        updates = dict(pending["updates"])
        if pending.get("state") == "choose_enforcement":
            if "enforcement" not in answer:
                return self._reply(pending["question"], trace=trace, needs_clarification=True)
            updates["borough_enforcement"] = answer["enforcement"]
            return self._propose_semantic_preferences(session, {
                "preference_updates": updates, "preference_clears": pending["clears"],
                "interest_mode": "append" if pending["additive"] else "replace",
            }, trace)
        if pending.get("state") != "confirm_save" or "enforcement" in answer:
            return None
        session.pending_preference = None
        return self._save_preferences(updates, pending["clears"], trace,
                                      additive_interests=pending["additive"])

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
                    "candidates": [dict(item) for item in matches],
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
        title = occurrence.get("title") or "that event"
        return self._reply(
            f"Got it. I'll hide “{title}” from your results and Today's picks from now on."
            if feedback["reaction"] == "dismiss" else f"Noted that you liked “{title}”.",
            trace=trace,
            feedback={"event_id": event_id, "reaction": feedback["reaction"]})
