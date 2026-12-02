"""Gemini-backed natural-language interpreter.

The prompt is data in interpreter_prompt.txt. This module owns only the bounded
generateContent transport and JSON extraction; validate_interpretation remains
the trusted validation boundary.
"""

import json
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from gemini_client import (DEFAULT_MODEL, MODELS_URL, TEMPORARY_HTTP_ERRORS,
                           extract_response_json)
from style_policy import STYLE_POLICY

INTERPRETATION_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "action": {"type": "STRING", "enum": ["search", "clarify", "message", "preferences", "calendar", "feedback", "travel_weather", "multi"]},
        "tasks": {"type": "ARRAY", "items": {"type": "OBJECT"}},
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

    def __init__(self, key=None, model=None, *, timeout=30):
        import os
        self.key = (key if key is not None
                    else os.environ.get("GEMINI_API_KEY", "")).strip()
        if not self.key:
            raise ValueError("GEMINI_API_KEY is not configured")
        self.model = (model
                      or os.environ.get("GEMINI_INTERPRETER_MODEL", "").strip()
                      or DEFAULT_MODEL)
        self.timeout = timeout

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
        result = None
        for delay in (1, 2, None):
            request = Request(
                f"{MODELS_URL}/{self.model}:generateContent",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json",
                         "x-goog-api-key": self.key},
            )
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    result = json.load(response)
                break
            except HTTPError as error:
                if error.code not in TEMPORARY_HTTP_ERRORS or delay is None:
                    raise
                time.sleep(delay)
        return extract_response_json(result)
