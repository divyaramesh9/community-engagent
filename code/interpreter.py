"""Interpreters that turn one user message into a structured search intent.

GeminiInterpreter is the real interpreter when at least one Gemini API key is
configured (GEMINI_API_KEY_<n>, GEMINI_API_KEYS, or legacy GEMINI_API_KEY —
see gemini_keys.discover_keys()). RuleInterpreter is a deterministic no-key
fallback with intentionally narrower coverage. Both return raw interpretation
dicts validated by interpretation_contract.validate_interpretation; neither
executes code, SQL, or tool calls.
"""

import gemini_keys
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
    """Gemini when at least one Gemini API key is configured (in any of the
    supported env var forms), with the rule interpreter as its per-message
    fallback; else the offline rule interpreter alone."""
    if gemini_keys.discover_keys():
        # When no Gemini model can answer, the rule reader handles that one
        # message (limited mode) instead of the agent replying "unavailable".
        return GeminiInterpreter(fallback=RuleInterpreter(now))
    return RuleInterpreter(now)
