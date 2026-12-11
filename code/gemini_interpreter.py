"""Gemini-backed natural-language interpreter.

The prompt is data in interpreter_prompt.txt. This module owns only the bounded
generateContent transport and JSON extraction; validate_interpretation remains
the trusted validation boundary.
"""

import json
from pathlib import Path
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import gemini_keys
import gemini_models
from gemini_client import (DEFAULT_MODEL, MODELS_URL, TEMPORARY_HTTP_ERRORS,
                           extract_response_json)
from style_policy import STYLE_POLICY

INTERPRETATION_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "action": {"type": "STRING", "enum": ["search", "clarify", "message", "preferences", "calendar", "feedback", "travel_weather", "multi", "control"]},
        "tasks": {"type": "ARRAY", "items": {"type": "OBJECT"}},
        "control": {"type": "OBJECT"},
        "interest_mode": {"type": "STRING", "enum": ["append", "replace"]},
        "reset": {"type": "BOOLEAN"},
        "query": {"type": "STRING"},
        "filter_updates": {
            "type": "OBJECT",
            "properties": {
                "date_from": {"type": "STRING"},
                "date_to": {"type": "STRING"},
                "weekdays": {"type": "ARRAY", "items": {"type": "INTEGER"}},
                "start_time_from": {"type": "STRING"},
                "start_time_to": {"type": "STRING"},
                "boroughs": {"type": "ARRAY", "items": {"type": "STRING"}},
                "location": {"type": "STRING"},
                "attendance_mode": {"type": "STRING",
                                    "enum": ["online", "in_person", "hybrid"]},
                "setting": {"type": "STRING", "enum": ["indoor", "outdoor"]},
                "include_unknown_setting": {"type": "BOOLEAN"},
                "avoid_calendar_conflicts": {"type": "BOOLEAN"},
                "max_travel_minutes": {"type": "NUMBER"},
                "max_precipitation_probability": {"type": "NUMBER"},
            },
        },
        "remove_filters": {"type": "ARRAY", "items": {"type": "STRING"}},
        "travel": {
            "type": "OBJECT",
            "properties": {
                "origin": {"type": "STRING"},
                "method": {"type": "STRING"},
            },
        },
        "relaxation": {"type": "STRING", "enum": ["accept", "decline"]},
        "clarify": {"type": "STRING"},
        "message": {"type": "STRING"},
        "soft": {"type": "ARRAY", "items": {"type": "STRING"}},
        "preference_updates": {"type": "OBJECT"},
        "preference_clears": {"type": "ARRAY", "items": {"type": "STRING"}},
        "calendar": {"type": "OBJECT"},
        "feedback": {"type": "OBJECT"},
        "travel_weather": {"type": "OBJECT"},
    },
    "required": ["action"],
}

SYSTEM_PROMPT = (Path(__file__).resolve().parent / "interpreter_prompt.txt"
                 ).read_text(encoding="utf-8").replace("__STYLE_POLICY__", STYLE_POLICY)


class GeminiInterpreter:
    """One bounded generateContent call returning the interpretation."""

    def __init__(self, key=None, model=None, *, timeout=30, fallback=None, router=None):
        """model: pin one model; otherwise the GEMINI_INTERPRETER_MODELS list
        (or legacy GEMINI_INTERPRETER_MODEL, or DEFAULT_MODEL) is used with
        automatic fallback across models (see gemini_models.py).

        fallback: an interpreter (normally RuleInterpreter) used for one call
        when no model can answer (all overloaded, rate-limited, unreachable, or
        malformed output). Without it, the error propagates and the agent
        replies that the model is unavailable, as before.
        """
        # An explicit key pins this interpreter to one key (no rotation,
        # backward compatible with existing callers that pass a key
        # string). Otherwise this interpreter draws from the shared,
        # process-wide key pool, so it works with any of
        # GEMINI_API_KEY_<n> / GEMINI_API_KEYS / legacy GEMINI_API_KEY, and
        # picks up key rotation transparently. Only raise eagerly if there
        # is truly no key configured anywhere.
        self._explicit_key = key.strip() if isinstance(key, str) and key.strip() else None
        if self._explicit_key is None and not gemini_keys.discover_keys():
            raise ValueError(
                "No Gemini API key is configured "
                "(set GEMINI_API_KEY, GEMINI_API_KEY_<n>, or GEMINI_API_KEYS)")
        self.models = [model] if model else gemini_models.discover_models()
        self.model = self.models[0]
        self.router = router or gemini_models.ModelRouter(
            self.models, explicit_key=self._explicit_key)
        self.fallback = fallback
        self.timeout = timeout
        self._local = threading.local()

    @property
    def last_reader(self):
        """Who answered this thread's latest call: "gemini:<model>" or "rule_fallback"."""
        return getattr(self._local, "reader", None)

    @property
    def last_fallback_cause(self):
        """Exception type that triggered the fallback on this thread's latest call."""
        return getattr(self._local, "cause", None)

    def key_usage(self):
        """Requests per key label across every model's pool (labels only)."""
        return self.router.key_usage()

    def __call__(self, context):
        # NOTE: no responseSchema. Constrained decoding on current Gemini
        # models degenerates with mostly-optional object schemas — the
        # sampler takes the schema-valid shortcut of emitting only trivial
        # fields and closing the object, dropping query/filter_updates even
        # for strong models (verified with debug_interpreter.py --matrix).
        # responseMimeType keeps the output JSON; validate_interpretation
        # and the corrective retry enforce the contract instead.
        payload = {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"parts": [{"text": json.dumps(
                context, ensure_ascii=False, default=str)}]}],
            "generationConfig": {
                "temperature": 0,
                "responseMimeType": "application/json",
                "maxOutputTokens": 8192,
            },
        }
        body = json.dumps(payload).encode()

        def send(model, resolved_key):
            request = Request(
                f"{MODELS_URL}/{model}:generateContent", data=body,
                headers={"Content-Type": "application/json",
                         "x-goog-api-key": resolved_key},
            )
            with urlopen(request, timeout=self.timeout) as response:
                return json.load(response)

        # Model-call accounting: key rotation (429/401/403/invalid key) and
        # model fallback (overloaded/404) both happen inside this one call and
        # are transport-level; neither counts against Agent.MAX_MODEL_CALLS,
        # which counts how many times agent.py invokes self.interpreter(context).
        # If nothing can answer and no fallback is configured, the error
        # propagates and agent.py turns it into its "unavailable" reply.
        self._local.reader = None
        self._local.cause = None
        try:
            result = self.router.call(send)
            interpretation = extract_response_json(result)
        except Exception as error:
            if self.fallback is None:
                raise
            # Degraded mode for this one call: the rule reader answers. Its
            # output goes through the same validation and safety checks.
            self._local.reader = "rule_fallback"
            self._local.cause = type(error).__name__
            return self.fallback(context)
        self._local.reader = f"gemini:{self.router.last_model}"
        return interpretation
