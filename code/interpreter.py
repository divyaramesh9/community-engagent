"""Interpreters that turn one user message into a structured search intent.

GeminiInterpreter is the real interpreter when GEMINI_API_KEY is configured.
RuleInterpreter is a deterministic no-key fallback with intentionally narrower
coverage. Both return raw interpretation dicts validated by
interpretation_contract.validate_interpretation; neither executes code, SQL, or
tool calls.
"""

from gemini_interpreter import (INTERPRETATION_SCHEMA, SYSTEM_PROMPT,
                                GeminiInterpreter)
from rule_interpreter import (BOROUGH_WORDS, WEEKDAYS, RuleInterpreter,
                              normalize_user_text)

__all__ = [
    "BOROUGH_WORDS", "GeminiInterpreter", "INTERPRETATION_SCHEMA",
    "RuleInterpreter", "SYSTEM_PROMPT", "WEEKDAYS", "default_interpreter",
    "normalize_user_text",
]


def default_interpreter(now=None):
    """Gemini when a key is configured, else the offline rule interpreter."""
    import os
    if os.environ.get("GEMINI_API_KEY", "").strip():
        return GeminiInterpreter()
    return RuleInterpreter(now)
