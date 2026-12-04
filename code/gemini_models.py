"""Fallback across Gemini models when one is overloaded or unavailable.

Models are configured in priority order (first = preferred):

    GEMINI_INTERPRETER_MODELS=gemini-3.1-flash-lite,<backup-model>
    GEMINI_INTERPRETER_MODEL=...     # legacy single model, still supported

With neither set, gemini_client.DEFAULT_MODEL is used alone.

How a request is routed (ModelRouter.call):
  1. Try the first model that isn't cooling down or disabled, rotating through
     every key for that model (gemini_keys.call_with_rotation).
  2. Overloaded (408/500/502/503/504) or timed out: one quick retry, then that
     model cools down and the next model is tried. Cooldowns double on repeated
     overload (30s, 60s, 120s, ... capped at 10 minutes) and reset on success.
  3. 404: the model isn't available to these keys; it is disabled until restart.
  4. Every key for a model rate-limited (NoKeyAvailable): move to the next model.
     Free-tier quotas are per model, so each model has its own key pool.
  5. Anything else (a malformed request, no network) is raised unchanged.
  If no model can answer, ModelsUnavailable is raised.

Returning to the preferred model is automatic: models are always tried in
priority order, so once a cooldown ends the first model is tried first again.

Switching models is transport-level, like switching keys: it happens inside one
interpreter call and does not count against agent.MAX_MODEL_CALLS.
"""
from __future__ import annotations

import os
import socket
import threading
import time
from urllib.error import HTTPError

import gemini_keys
from gemini_client import DEFAULT_MODEL, TEMPORARY_HTTP_ERRORS

BASE_COOLDOWN_SECONDS = 30.0
MAX_COOLDOWN_SECONDS = 600.0
QUICK_RETRY_SECONDS = 1.0


class ModelsUnavailable(gemini_keys.NoKeyAvailable):
    """No configured model could answer: all overloaded, disabled or rate-limited.

    Subclasses NoKeyAvailable so existing callers that treat "no key could
    answer" as the model being unavailable keep working unchanged.
    """


def discover_models(environ=None) -> list[str]:
    """Configured models in priority order, deduplicated, never empty."""
    environ = os.environ if environ is None else environ
    names = environ.get("GEMINI_INTERPRETER_MODELS", "").split(",")
    names.append(environ.get("GEMINI_INTERPRETER_MODEL", ""))
    models = []
    for name in names:
        name = name.strip()
        if name and name not in models:
            models.append(name)
    return models or [DEFAULT_MODEL]


def _is_temporary(error) -> bool:
    if isinstance(error, HTTPError):
        return error.code in TEMPORARY_HTTP_ERRORS
    return isinstance(error, (TimeoutError, socket.timeout))


class ModelRouter:
    """Priority list of models with per-model cooldown and per-model key pools."""

    def __init__(self, models, *, explicit_key=None, now=time.monotonic, sleep=None,
                 base_cooldown=BASE_COOLDOWN_SECONDS, max_cooldown=MAX_COOLDOWN_SECONDS,
                 quick_retry=None):
        if not models:
            raise ValueError("ModelRouter needs at least one model")
        self.models = list(models)
        self._explicit_key = explicit_key
        self._now = now
        self._sleep = sleep
        self._base = base_cooldown
        self._max = max_cooldown
        self._quick_retry = quick_retry
        self._lock = threading.Lock()
        self._cool_until = {model: 0.0 for model in self.models}
        self._failures = {model: 0 for model in self.models}
        self._disabled = set()
        self._pools = {}
        self._pool_keys = None
        self._local = threading.local()

    # -- state ---------------------------------------------------------------

    @property
    def last_model(self):
        """Model that answered this thread's most recent successful call."""
        return getattr(self._local, "model", None)

    def available_models(self) -> list[str]:
        with self._lock:
            now = self._now()
            return [m for m in self.models
                    if m not in self._disabled and self._cool_until[m] <= now]

    def report_overloaded(self, model, retry_after=None) -> None:
        with self._lock:
            self._failures[model] += 1
            backoff = min(self._base * 2 ** (self._failures[model] - 1), self._max)
            if retry_after is not None:
                backoff = min(max(backoff, float(retry_after)), self._max)
            self._cool_until[model] = self._now() + backoff

    def report_success(self, model) -> None:
        with self._lock:
            self._failures[model] = 0
            self._cool_until[model] = 0.0

    def disable(self, model) -> None:
        with self._lock:
            self._disabled.add(model)

    def status(self) -> list[dict]:
        """Per-model state for diagnostics. Never contains key text."""
        with self._lock:
            now = self._now()
            out = []
            for model in self.models:
                if model in self._disabled:
                    state = "disabled"
                elif self._cool_until[model] > now:
                    state = "cooling"
                else:
                    state = "available"
                out.append({"model": model, "state": state,
                            "cooldown_seconds_left": max(0, round(self._cool_until[model] - now)),
                            "consecutive_overloads": self._failures[model]})
            return out

    def pool_for(self, model):
        """Key pool for one model. The first model shares the process-wide pool
        (gemini_keys.default_pool) so existing diagnostics keep working; each
        backup model gets its own pool because free-tier quotas are per model."""
        if self._explicit_key:
            with self._lock:
                if model not in self._pools:
                    self._pools[model] = gemini_keys.KeyPool([self._explicit_key])
                return self._pools[model]
        if model == self.models[0]:
            return gemini_keys.default_pool()
        keys = gemini_keys.discover_keys()
        with self._lock:
            if keys != self._pool_keys:
                self._pools, self._pool_keys = {}, keys
            if not keys:
                return None
            if model not in self._pools:
                self._pools[model] = gemini_keys.KeyPool(keys)
            return self._pools[model]

    def key_usage(self) -> dict:
        """Requests per key label summed over every model's pool."""
        totals = {}
        pools = [self.pool_for(model) for model in self.models]
        seen = set()
        for pool in pools:
            if pool is None or id(pool) in seen:
                continue
            seen.add(id(pool))
            for item in pool.status():
                totals[item["label"]] = totals.get(item["label"], 0) + item["uses"]
        return totals

    # -- routing -------------------------------------------------------------

    def call(self, send):
        """Run send(model, key) on the best available model. Returns the result."""
        self._local.model = None
        tried = []
        for model in self.available_models():
            tried.append(model)
            pool = self.pool_for(model)
            if pool is None:
                raise gemini_keys.NoKeyAvailable("No Gemini API key is configured.")
            for attempt in (1, 2):
                try:
                    result = gemini_keys.call_with_rotation(
                        pool, lambda key, model=model: send(model, key))
                except gemini_keys.NoKeyAvailable:
                    break  # every key rate-limited for this model: try the next model
                except Exception as error:
                    if isinstance(error, HTTPError) and error.code == 404:
                        self.disable(model)
                        break
                    if not _is_temporary(error):
                        raise
                    if attempt == 1:
                        # Looked up at call time so tests can shorten the wait.
                        (self._sleep or time.sleep)(
                            QUICK_RETRY_SECONDS if self._quick_retry is None else self._quick_retry)
                        continue
                    self.report_overloaded(model, gemini_keys._retry_after_seconds(error)
                                           if isinstance(error, HTTPError) else None)
                    break
                self.report_success(model)
                self._local.model = model
                return result
        raise ModelsUnavailable(
            f"No Gemini model could answer (tried {len(tried)} of {len(self.models)}).")
