"""Check each Gemini key with one tiny request and print what Google answers.

    eval_audit/.venv/bin/python eval_audit/check_gemini.py
    eval_audit/.venv/bin/python eval_audit/check_gemini.py --list-models
    eval_audit/.venv/bin/python eval_audit/check_gemini.py --model <name>
    eval_audit/.venv/bin/python eval_audit/check_gemini.py --probe

--probe finds which models your key (and plan) can actually use right now:
it lists the text models the key can see (free), then sends ONE tiny request
to each likely candidate (at most 8 requests) and suggests a
GEMINI_INTERPRETER_MODELS line for .env.

Uses at most one request per key. Never prints key text: keys are shown as
"key #1", and Google's error messages are scrubbed of any key before printing.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "code"))

import gemini_keys  # noqa: E402
from gemini_client import DEFAULT_MODEL, MODELS_URL, list_models  # noqa: E402


def env_names(path: Path) -> list[str]:
    """Variable names in .env that mention GEMINI (names only, never values)."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    names = []
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name = line.split("=", 1)[0].replace("export ", "").strip()
        if "GEMINI" in name.upper():
            names.append(name)
    return names


def scrub(text: str, keys: list[str]) -> str:
    for key in keys:
        text = text.replace(key, "[key]")
    return re.sub(r"AIza[0-9A-Za-z_\-]{20,}", "[key]", text)


SKIP_WORDS = ("embedding", "tts", "image", "audio", "live", "vision", "aqa", "learnlm",
              "imagen", "veo", "gemma", "robotics", "computer-use", "native")


def model_names(key: str) -> list[str]:
    """Text-generation models visible to this key (listing uses no generation quota)."""
    names, params = [], {"pageSize": 100}
    while True:
        request = Request(MODELS_URL + "?" + urlencode(params), headers={"x-goog-api-key": key})
        with urlopen(request, timeout=30) as response:
            page = json.load(response)
        for model in page.get("models", []):
            if "generateContent" in model.get("supportedGenerationMethods", []):
                names.append(model["name"].removeprefix("models/"))
        if not page.get("nextPageToken"):
            return names
        params["pageToken"] = page["nextPageToken"]


def candidates(names: list[str], limit: int = 8) -> list[str]:
    """Likely interpreter models: flash/pro text models, stable before preview."""
    picked = [n for n in names
              if ("flash" in n or "pro" in n) and not any(w in n for w in SKIP_WORDS)]
    picked.sort(key=lambda n: ("preview" in n or "exp" in n, "pro" in n, n))
    return picked[:limit]


def try_model(model: str, key: str, keys: list[str]) -> tuple[bool, str]:
    body = json.dumps({
        "contents": [{"parts": [{"text": "Reply with the single word: ok"}]}],
        "generationConfig": {"temperature": 0, "maxOutputTokens": 5},
    }).encode()
    request = Request(f"{MODELS_URL}/{model}:generateContent", data=body, headers={
        "Content-Type": "application/json", "x-goog-api-key": key})
    try:
        with urlopen(request, timeout=30) as response:
            return True, f"OK (HTTP {response.status})"
    except HTTPError as error:
        try:
            detail = json.loads(error.read().decode("utf-8", "replace")).get("error", {})
        except Exception:
            detail = {}
        message = scrub(str(detail.get("message", ""))[:160], keys)
        return False, f"HTTP {error.code} {detail.get('status', '')}: {message}"
    except URLError as error:
        return False, f"could not connect: {scrub(str(error.reason), keys)}"
    except (TimeoutError, OSError) as error:
        # A read timeout (slow or overloaded model) is a result, not a crash.
        return False, f"no answer in 30s ({type(error).__name__}); model busy, try later"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Check Gemini keys and models.")
    parser.add_argument("--model", help="test this model instead of the configured one")
    parser.add_argument("--list-models", action="store_true",
                        help="list models the first key can call (no generation quota used)")
    parser.add_argument("--probe", action="store_true",
                        help="test up to 8 likely models with one tiny request each")
    args = parser.parse_args(argv)
    env_path = REPO / ".env"
    names = env_names(env_path)
    gemini_keys.load_env_file(env_path)
    keys = gemini_keys.discover_keys()
    model = (args.model or os.environ.get("GEMINI_INTERPRETER_MODEL", "").strip()
             or DEFAULT_MODEL)

    print(f".env found: {env_path.exists()}")
    print(f"Gemini-related names in .env: {names or 'none'}")
    recognized = [n for n in names if re.fullmatch(r"GEMINI_API_KEY(_\d+)?|GEMINI_API_KEYS", n)]
    ignored = [n for n in names if n not in recognized
               and n not in {"GEMINI_INTERPRETER_MODEL", "GEMINI_INTERPRETER_MODELS"}]
    if ignored:
        print(f"  NOT recognized as keys (rename to GEMINI_API_KEY_<n>): {ignored}")
    print(f"Distinct keys found: {len(keys)}")
    print(f"Model: {model}")
    if not keys:
        return 2
    if args.probe:
        try:
            names = model_names(keys[0])
        except HTTPError as error:
            print(f"Could not list models: HTTP {error.code}")
            return 1
        print(f"\nText models visible to key #1: {len(names)}")
        working = []
        current = [m.strip() for m in os.environ.get("GEMINI_INTERPRETER_MODELS", "").split(",")
                   if m.strip()] or [model]
        to_try = list(dict.fromkeys([*current, *candidates(names)]))[:8]
        for name in to_try:
            ok, detail = try_model(name, keys[0], keys)
            print(f"  {name}: {detail}")
            if ok:
                working.append(name)
        if working and len(keys) > 1:
            print(f"\nEach key with {working[0]} (one tiny request per key):")
            for number, key in enumerate(keys, start=1):
                ok, detail = try_model(working[0], key, keys)
                print(f"  key #{number}: {detail}")
        if working:
            primary = model if model in working else working[0]
            order = [primary] + [m for m in working if m != primary][:2]
            if model not in working:
                order = [model] + order   # keep the preferred model first; it is retried after cooldowns
            print("\nSuggested .env line (first = preferred; the others are backups):")
            print(f"GEMINI_INTERPRETER_MODELS={','.join(dict.fromkeys(order))}")
        else:
            print("\nNo model answered right now. Try again later.")
        print("Free tier: a model can be listed but have no free quota; only a real "
              "request (above) shows that. Your per-model limits are on AI Studio's rate-limit page.")
        return 0
    if args.list_models:
        print("\nModels this key can call with generateContent:")
        try:
            list_models(keys[0])
        except HTTPError as error:
            print(f"  could not list models: HTTP {error.code}")
        return 0

    body = json.dumps({
        "contents": [{"parts": [{"text": "Reply with the single word: ok"}]}],
        "generationConfig": {"temperature": 0, "maxOutputTokens": 5},
    }).encode()
    url = f"{MODELS_URL}/{model}:generateContent"
    for number, key in enumerate(keys, 1):
        request = Request(url, data=body, headers={
            "Content-Type": "application/json", "x-goog-api-key": key})
        try:
            with urlopen(request, timeout=30) as response:
                print(f"key #{number}: OK (HTTP {response.status})")
        except HTTPError as error:
            try:
                detail = json.loads(error.read().decode("utf-8", "replace")).get("error", {})
            except Exception:
                detail = {}
            status = detail.get("status", "")
            message = scrub(str(detail.get("message", ""))[:300], keys)
            print(f"key #{number}: HTTP {error.code} {status}\n    {message}")
        except URLError as error:
            print(f"key #{number}: could not connect: {scrub(str(error.reason), keys)}")
    print("\nWhat the codes usually mean:")
    print("  400 INVALID_ARGUMENT 'API key not valid'  -> the key text is wrong")
    print("  403 PERMISSION_DENIED                     -> API not enabled for that project / key restricted")
    print("  404 NOT_FOUND                             -> this model name isn't available to the key")
    print("  429 RESOURCE_EXHAUSTED                    -> quota or rate limit used up for that project")
    print("  500/503 INTERNAL/UNAVAILABLE              -> Google is overloaded; try again or another model")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
