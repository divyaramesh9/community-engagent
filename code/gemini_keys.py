"""Gemini API key discovery, .env loading, and multi-key rotation.

Stdlib only (no python-dotenv or any other dependency).

Keys are never logged or exposed. Every public surface here (``status()``,
exceptions, print statements) only ever shows stable ``"key #N"`` labels or
counts, never key text.

Key failover performed by ``call_with_rotation`` is a *transport-level*
retry: it swaps which API key is used to resend the *same* HTTP request. It
must never be confused with, or counted against, the model-call budget in
``agent.py`` (``Agent.MAX_MODEL_CALLS``) — that budget counts distinct
*interpretation attempts* the agent makes of the user's turn, not how many
times a single attempt's HTTP request was retried against different keys.
See the comment on ``MAX_MODEL_CALLS`` in agent.py for the other half of
this contract.
"""
import os
import re
import threading
import time as _time
from urllib.error import HTTPError

_NUMBERED_RE = re.compile(r"^GEMINI_API_KEY_(\d+)$")


class NoKeyAvailable(RuntimeError):
    """Raised when every configured Gemini API key is disabled or cooling
    down. The message is a fixed string and never contains key text, so it
    is always safe to log, print, or surface to a user."""


# --------------------------------------------------------------------- .env

def _unquote(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    hash_at = value.find(" #")
    if hash_at != -1:
        value = value[:hash_at].rstrip()
    return value


def _parse_env_line(line):
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("export "):
        line = line[len("export "):].lstrip()
    if "=" not in line:
        return None
    name, _, raw_value = line.partition("=")
    name = name.strip()
    if not name or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        return None
    return name, _unquote(raw_value)


def parse_env_text(text):
    """Parse simple KEY=value / export KEY=value / KEY="value # comment"
    lines (stdlib only, no interpolation, no multi-line values). Later
    lines override earlier ones within the same file."""
    values = {}
    for raw_line in text.splitlines():
        parsed = _parse_env_line(raw_line)
        if parsed:
            values[parsed[0]] = parsed[1]
    return values


def load_env_file(path):
    """Load ``path`` (a .env-style file) into ``os.environ``, without ever
    overriding a variable that is already set. Returns the list of variable
    NAMES that were actually set by this call (never their values).

    Caller contract: this must only be invoked from an
    ``if __name__ == "__main__":`` guard, never from library code or from
    ``main()`` itself, so that tests calling ``main()`` directly with a
    patched ``os.environ`` never have a real .env leak real keys in.
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return []
    loaded = []
    for name, value in parse_env_text(text).items():
        if name not in os.environ:
            os.environ[name] = value
            loaded.append(name)
    return loaded


# ----------------------------------------------------------------- discover

def discover_keys():
    """Collect configured Gemini API keys from, in priority order:
    ``GEMINI_API_KEY_<n>`` (numeric n, ascending), ``GEMINI_API_KEYS``
    (comma-separated), then legacy ``GEMINI_API_KEY``. Blank entries and
    exact-text duplicates are dropped (first occurrence wins the position).
    Lookalike names such as ``GEMINI_API_KEY_X`` or ``GEMINI_API_KEY_1_OLD``
    are ignored — only an exact ``GEMINI_API_KEY_<digits>`` pattern counts
    as numbered."""
    numbered = []
    for name, value in os.environ.items():
        match = _NUMBERED_RE.match(name)
        if match:
            numbered.append((int(match.group(1)), value))
    numbered.sort(key=lambda pair: pair[0])
    candidates = [value for _, value in numbered]
    candidates.extend(os.environ.get("GEMINI_API_KEYS", "").split(","))
    candidates.append(os.environ.get("GEMINI_API_KEY", ""))

    seen = set()
    keys = []
    for value in candidates:
        value = value.strip()
        if not value or value in seen:
            continue
        seen.add(value)
        keys.append(value)
    return keys


# ---------------------------------------------------------------- KeyPool

class KeyPool:
    """Thread-safe round-robin over a fixed set of keys, with per-key
    cooldown (for 429s) and permanent disable (for invalid keys) state.

    Never exposes key text: ``status()`` reports only ``"key #N"`` labels,
    states, and use counts.
    """

    def __init__(self, keys, *, now=None, default_cooldown=60.0):
        self._keys = list(dict.fromkeys(k for k in keys if k))
        if not self._keys:
            raise ValueError("KeyPool requires at least one non-empty key")
        self._now = now or _time.monotonic
        self._default_cooldown = default_cooldown
        self._lock = threading.Lock()
        self._index = 0
        self._cool_until = {key: 0.0 for key in self._keys}
        self._disabled = {key: False for key in self._keys}
        self._uses = {key: 0 for key in self._keys}
        self._total_acquired = 0

    def __repr__(self):
        return f"<KeyPool keys={len(self._keys)}>"

    def size(self):
        return len(self._keys)

    def _label(self, key):
        return f"key #{self._keys.index(key) + 1}"

    @property
    def total_calls(self):
        """Count of successful ``acquire()`` calls across this pool's
        lifetime — i.e. the number of actual HTTP attempts dispatched
        through this pool, including ones consumed by key rotation."""
        with self._lock:
            return self._total_acquired

    def status(self):
        """Return a list of per-key dicts with only safe labels/counters:
        ``{"label": "key #1", "state": "available"|"cooling"|"disabled",
        "uses": int}``. Never includes key text."""
        now = self._now()
        with self._lock:
            out = []
            for key in self._keys:
                if self._disabled[key]:
                    state = "disabled"
                elif self._cool_until[key] > now:
                    state = "cooling"
                else:
                    state = "available"
                out.append({"label": self._label(key), "state": state,
                            "uses": self._uses[key]})
            return out

    def acquire(self):
        """Return ``(key, label)`` for the next usable key in round-robin
        order, or ``(None, None)`` if every key is disabled or cooling."""
        now = self._now()
        with self._lock:
            n = len(self._keys)
            for step in range(n):
                idx = (self._index + step) % n
                key = self._keys[idx]
                if not self._disabled[key] and self._cool_until[key] <= now:
                    self._index = (idx + 1) % n
                    self._uses[key] += 1
                    self._total_acquired += 1
                    return key, self._label(key)
            return None, None

    def cool(self, key, seconds=None):
        """Mark ``key`` unusable until ``seconds`` from now (default: this
        pool's default cooldown, ~60s)."""
        with self._lock:
            delay = self._default_cooldown if seconds is None else max(seconds, 0.0)
            self._cool_until[key] = self._now() + delay

    def disable(self, key):
        """Mark ``key`` permanently unusable until process restart."""
        with self._lock:
            self._disabled[key] = True


# --------------------------------------------------------------- rotation

def _retry_after_seconds(error):
    try:
        headers = getattr(error, "headers", None)
        value = headers.get("Retry-After") if headers is not None else None
    except Exception:
        return None
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _is_invalid_key_body(error):
    """True only if a 400's body explicitly says the key itself is
    invalid. Any other 400 (malformed request, bad filter, etc.) is not the
    key's fault and must be re-raised untouched."""
    try:
        body = error.read()
    except Exception:
        return False
    try:
        text = body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body)
    except Exception:
        return False
    return "API_KEY_INVALID" in text or "API key not valid" in text


def call_with_rotation(pool, send):
    """Call ``send(key)`` using keys from ``pool``, at most one attempt per
    key, until one succeeds or every key is exhausted.

    - HTTP 429: cools that key (``Retry-After`` header if present, else the
      pool's default ~60s) and tries the next key.
    - HTTP 401/403, or HTTP 400 whose body says the key itself is invalid:
      disables that key until restart, and tries the next key.
    - Any other exception (plain HTTP 400, timeouts, 5xx, network errors,
      etc.) is re-raised unchanged after exactly one attempt, untouched —
      key state is not modified, and the caller's own transient-retry logic
      still applies exactly as before.
    - When every key is disabled/cooling (including when the pool starts
      out that way), raises ``NoKeyAvailable`` with a fixed, key-text-free
      message.
    """
    attempted = 0
    size = pool.size()
    while attempted < size:
        key, _label = pool.acquire()
        if key is None:
            break
        attempted += 1
        try:
            return send(key)
        except HTTPError as error:
            if error.code == 429:
                pool.cool(key, _retry_after_seconds(error))
                continue
            if error.code in (401, 403) or (error.code == 400 and _is_invalid_key_body(error)):
                pool.disable(key)
                continue
            raise
    raise NoKeyAvailable(
        "All configured Gemini API keys are currently rate-limited or invalid.")


# ------------------------------------------------------------- singleton

_pool_lock = threading.Lock()
_pool_state = {"keys": None, "pool": None}


def default_pool():
    """Process-wide singleton ``KeyPool`` built from ``discover_keys()``.
    Rebuilt automatically whenever the discovered key set changes (so code
    and tests that mutate ``os.environ`` at runtime see a consistent pool);
    returns ``None`` when no keys are configured."""
    keys = discover_keys()
    with _pool_lock:
        if keys != _pool_state["keys"]:
            _pool_state["keys"] = keys
            _pool_state["pool"] = KeyPool(keys) if keys else None
        return _pool_state["pool"]


def _reset_default_pool_for_tests():
    """Test-only helper: forces the next default_pool() call to rebuild."""
    with _pool_lock:
        _pool_state["keys"] = None
        _pool_state["pool"] = None
