"""Debug tool: show the raw Gemini response for one interpreter turn.

Run from the repository root with GEMINI_API_KEY set:

    python3 code/debug_interpreter.py [--model MODEL_ID] [--list-models]
        [--matrix]

Prints the exact interpretation payload, then the API's raw response:
finish reason, token usage (including thinking tokens), every response
part, and the parsed interpretation. Use --list-models to print the
generateContent-capable models available to the configured key. Use
--matrix to test schema on/off x temperature 0/1 in one run — this
isolates whether constrained decoding or greedy decoding is behind
degenerate minimal outputs.
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gemini_client import DEFAULT_MODEL, MODELS_URL, list_models
from gemini_keys import discover_keys, load_env_file
from interpreter import INTERPRETATION_SCHEMA, SYSTEM_PROMPT


def call(key, model, generation_config, message, *, label=None):
    """One generateContent call with the real interpreter prompt/context."""
    context = {
        "now_nyc": "2026-11-27T15:00:00-05:00",
        "today": "2026-11-27",
        "weekday": "Friday",
        "session": {"query": None, "filters": {}, "travel": {},
                    "soft_preferences": [], "pending_clarification": None,
                    "pending_relaxation": None, "last_event_count": 0},
        "preferences": {},
        "history": [],
        "user": message,
    }
    payload = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"parts": [{"text": json.dumps(context, ensure_ascii=False, default=str)}]}],
        "generationConfig": generation_config,
    }
    if label:
        print(f"\n{'=' * 60}\n{label}\n{'=' * 60}")
    request = Request(
        f"{MODELS_URL}/{model}:generateContent",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
    )
    result = None
    for attempt, delay in enumerate((2, 5, None), start=1):
        try:
            with urlopen(request, timeout=90) as response:
                result = json.load(response)
            break
        except HTTPError as error:
            body = error.read().decode(errors="replace")
            print(f"\nHTTP {error.code} (attempt {attempt}/3):")
            try:
                print(json.dumps(json.loads(body), indent=2)[:2000])
            except ValueError:
                print(body[:2000])
            if error.code not in {408, 500, 502, 503, 504} or delay is None:
                return None
            print(f"retrying after {delay}s...")
            time.sleep(delay)
        except (TimeoutError, URLError) as error:
            print(f"\n{type(error).__name__}: {error} (attempt {attempt}/3)")
            if delay is None:
                return None
            print(f"retrying after {delay}s...")
            time.sleep(delay)

    candidate = (result.get("candidates") or [{}])[0]
    usage = result.get("usageMetadata") or {}
    print("finishReason:", candidate.get("finishReason"),
          "| tokens: prompt", usage.get("promptTokenCount"),
          "thoughts", usage.get("thoughtsTokenCount"),
          "output", usage.get("candidatesTokenCount"))
    parts = candidate.get("content", {}).get("parts", [])
    for i, part in enumerate(parts):
        print(f"  part[{i}] thought={part.get('thought', False)} "
              f"text={part.get('text', '')!r}")
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    try:
        print("parsed:", json.dumps(json.loads(text)))
    except ValueError as error:
        print(f"  INVALID JSON: {error}")
    if result.get("promptFeedback"):
        print("promptFeedback:", json.dumps(result["promptFeedback"]))
    return text


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=os.environ.get(
        "GEMINI_INTERPRETER_MODEL", DEFAULT_MODEL))
    parser.add_argument("--list-models", action="store_true")
    parser.add_argument("--message", default="park cleanups in brooklyn this weekend")
    parser.add_argument("--matrix", action="store_true",
                        help="test schema on/off x temperature 0/1 in one run")
    args = parser.parse_args()

    keys = discover_keys()
    if not keys:
        parser.error("set GEMINI_API_KEY, GEMINI_API_KEY_<n>, or GEMINI_API_KEYS first")
    key = keys[0]  # this debug tool makes one-off raw calls; no rotation

    if args.list_models:
        list_models(key)
        return

    print(f"model: {args.model}")
    print(f"user message: {args.message!r}")

    base = {"responseMimeType": "application/json", "maxOutputTokens": 8192}
    if args.matrix:
        for use_schema in (True, False):
            for temp in (0, 1):
                config = dict(base, temperature=temp)
                if use_schema:
                    config["responseSchema"] = INTERPRETATION_SCHEMA
                call(key, args.model, config, args.message,
                     label=f"schema={'ON' if use_schema else 'OFF'} "
                           f"temperature={temp}")
        return

    call(key, args.model, dict(base, temperature=0), args.message)


if __name__ == "__main__":
    load_env_file(Path(__file__).resolve().parents[1] / ".env")
    main()
