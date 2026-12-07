"""Stage 2 demo server: chat, preferences, feedback, and trusted calendar approval.

Uses only the standard library. Run from the repository root:

    .venv/bin/python code/server.py [--port 8000] [--no-verify]
        [--interpreter rule|gemini] [--user-db PATH] [--db PATH]
        [--no-event-weather]

Environment: one or more Gemini API keys (GEMINI_API_KEY, GEMINI_API_KEY_<n>
for n=1,2,3..., and/or comma-separated GEMINI_API_KEYS — see gemini_keys.py)
select the model interpreter when present and rotate automatically on
rate limits or invalid keys; GOOGLE_MAPS_API_KEY enables live travel/weather
checks. All are optional. A .env file at the repo root is loaded on startup
(never overriding already-set variables); see .env.example.

Security boundary: this is still a single-user local demo, not production
authentication. The server issues a random bearer session plus a CSRF token to
the browser. Preference writes, feedback writes, proposals, and confirmation
require that pair. Calendar approval tokens are created and consumed entirely
inside this backend and are never sent to the browser or model.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent import Agent, PREFERENCE_KEYS, flatten_occurrences, validate_preference_updates
import calendar_approval
import event_media
from scrape_events import catalog_freshness, prepare_database
from event_retrieval import DB_PATH as EVENT_DB_PATH, NY, LexicalRanker
from subway_stations import station_options
from tools import CalendarTools, EventSearchTools
from user_db import DB_PATH as USER_DB_PATH, UserStore

ROOT = Path(__file__).resolve().parents[1]
MODELS = ROOT / "models"

PAGE = (Path(__file__).resolve().parent / "static" / "index.html").read_text(encoding="utf-8")


def build_agent(user_db=None, db=None, *, verify=True, interpreter=None, now=None,
                include_event_weather=True):
    store = UserStore(user_db or USER_DB_PATH)
    encoder, reranker = MODELS / "encoder", MODELS / "reranker"
    if (encoder / "model.onnx").exists() and (reranker / "model.onnx").exists():
        from hybrid_event_ranker import HybridRanker
        ranker, ranker_name = HybridRanker(encoder, reranker), "hybrid (ONNX)"
    else:
        ranker, ranker_name = LexicalRanker(), "lexical fallback (models missing)"
    if verify:
        from scrape_events import live_source_verifier as verifier_factory
    else:
        verifier_factory = lambda: None  # fixture catalogs only
    tools = EventSearchTools(
        store, ranker=ranker, db_path=db or EVENT_DB_PATH,
        include_event_weather=include_event_weather,
        source_verifier_factory=verifier_factory)
    calendar = CalendarTools(store)
    from interpreter import default_interpreter
    agent = Agent(tools, store, interpreter or default_interpreter(now),
                  calendar_tools=calendar, now=now)
    return agent, ranker_name


def _readable_local_datetime(value):
    hour = value.hour % 12 or 12
    meridiem = "AM" if value.hour < 12 else "PM"
    zone = value.strftime("%Z")
    return (f"{value.strftime('%B')} {value.day}, {value.year} at "
            f"{hour}:{value.minute:02d} {meridiem}"
            + (f" {zone}" if zone else ""))


def local_time_range(starts_at, ends_at):
    try:
        start = datetime.fromisoformat(starts_at).astimezone(NY)
        end = datetime.fromisoformat(ends_at).astimezone(NY)
        return _readable_local_datetime(start), _readable_local_datetime(end)
    except (TypeError, ValueError):
        return "time unavailable", "time unavailable"


def local_entry(entry):
    item = dict(entry)
    item["start_local"], item["end_local"] = local_time_range(
        entry.get("starts_at"), entry.get("ends_at"))
    return item


def local_entries(store):
    return [local_entry(entry) for entry in store.list_calendar_entries()]


def mutation_for_ui(calendar, mutation):
    shown = {"action": mutation["action"], "entry_id": mutation.get("entry_id"),
             "before": None, "after": None, "conflict": None}
    for key in ("before", "after"):
        value = mutation.get(key)
        if value is not None:
            value = dict(value)
            if value.get("starts_at") and value.get("ends_at"):
                value["starts_local"], value["ends_local"] = local_time_range(
                    value["starts_at"], value["ends_at"])
            shown[key] = value
    after = mutation.get("after") or {}
    if mutation["action"] != "remove" and after.get("starts_at") and after.get("ends_at"):
        try:
            shown["conflict"] = calendar.check_calendar_conflict(
                after["starts_at"], after["ends_at"],
                exclude_entry_id=mutation.get("entry_id") if mutation["action"] == "edit" else None,
            )["has_conflict"]
        except Exception:
            shown["conflict"] = None
    return shown


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", type=Path, default=EVENT_DB_PATH)
    parser.add_argument("--user-db", type=Path, default=USER_DB_PATH)
    parser.add_argument("--no-verify", action="store_true",
                        help="skip live publisher verification (fixture catalogs only)")
    parser.add_argument("--interpreter", choices=["rule", "gemini"], default=None)
    parser.add_argument(
        "--simulate-provider-outage", choices=["travel", "weather", "both"],
        help="explicit offline demo mode: make selected provider checks fail")
    parser.add_argument(
        "--no-event-weather", action="store_true",
        help="do not prefetch occurrence weather onto search-response event cards")
    args = parser.parse_args()
    event_media.configure(args.db)

    if args.interpreter == "rule":
        from interpreter import RuleInterpreter
        interpreter = RuleInterpreter(None)
    elif args.interpreter == "gemini":
        from interpreter import GeminiInterpreter, RuleInterpreter
        try:
            interpreter = GeminiInterpreter(fallback=RuleInterpreter(None))
        except ValueError as error:
            parser.error(str(error))
    else:
        interpreter = None
    startup_started = time.monotonic()
    catalog_migration = "missing"
    if args.db.exists():
        try:
            with sqlite3.connect(args.db, timeout=0.5) as catalog_db:
                catalog_db.row_factory = sqlite3.Row
                prepare_database(catalog_db)
            catalog_migration = "ok"
        except sqlite3.Error as error:
            catalog_migration = f"deferred: {error}"
    agent, ranker_name = build_agent(
        args.user_db, args.db, verify=not args.no_verify,
        interpreter=interpreter, include_event_weather=not args.no_event_weather)
    if args.simulate_provider_outage in {"travel", "both"}:
        def failed_travel(*_args, **_kwargs):
            from tools import ProviderError
            raise ProviderError("service_failure")
        agent.travel_time = failed_travel
    if args.simulate_provider_outage in {"weather", "both"}:
        def failed_weather(*_args, **_kwargs):
            from tools import ProviderError
            raise ProviderError("service_failure")
        agent.weather_forecast = failed_weather
        agent.search_tools.weather_forecast = failed_weather
    startup_ms = round((time.monotonic() - startup_started) * 1000, 1)
    store = agent.store
    calendar = agent.calendar_tools
    sessions = {}
    MAX_SESSIONS = 200   # in-memory demo sessions; the oldest are dropped first
    MAX_SHOWN = 600      # event rows remembered per browser session
    import interpreter as interp_mod
    status = {
        "catalog": str(args.db) + (" (missing!)" if not args.db.exists() else ""),
        "catalog_migration": catalog_migration,
        "ranker": ranker_name,
        "interpreter": "gemini" if isinstance(
            agent.interpreter, interp_mod.GeminiInterpreter) else "rule fallback",
        "models": getattr(agent.interpreter, "models", None),
        "verify": not args.no_verify,
        "maps_key": bool(os.environ.get("GOOGLE_MAPS_API_KEY")),
        "google_client_id": os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip() or None,
        "provider_outage_demo": args.simulate_provider_outage or None,
        "event_weather": agent.search_tools.include_event_weather,
        "startup_ms": startup_ms,
    }

    # Catalog re-scrape started from the Status page. It runs the same command as the
    # scheduled refresh in a child process; scrape_events' own lock file stops an
    # overlap with a cron run, and this flag stops two from this server.
    refresh_state = {"running": False, "started_at": None, "finished_at": None,
                     "exit_code": None, "result": None}
    refresh_guard = threading.Lock()

    def refresh_snapshot():
        with refresh_guard:
            return dict(refresh_state)

    def run_refresh():
        command = [sys.executable, str(Path(__file__).resolve().parent / "scrape_events.py"),
                   "--db", str(args.db), "--gemini-max-requests", "0"]
        try:
            code = subprocess.run(command, cwd=ROOT, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=15 * 60).returncode
        except subprocess.TimeoutExpired:
            code = None
        except OSError:
            code = -1
        result = {0: "ok", 1: "partial", 2: "busy"}.get(code, "timeout" if code is None else "failed")
        with refresh_guard:
            refresh_state.update(running=False, finished_at=datetime.now().astimezone().isoformat(),
                                 exit_code=code, result=result)

    def start_refresh():
        with refresh_guard:
            if refresh_state["running"]:
                return False
            refresh_state.update(running=True, started_at=datetime.now().astimezone().isoformat(),
                                 finished_at=None, exit_code=None, result=None)
        threading.Thread(target=run_refresh, name="catalog-refresh", daemon=True).start()
        return True

    def new_chat_session(record, title=None):
        """Create one isolated conversation inside a browser session.

        Each chat keeps its own search state, result references, transcript,
        and pending proposals, so users can separate topics instead of one
        continuous window diluting the model context. Saved preferences,
        feedback, and calendar entries are shared across chats.
        """
        chat_id = secrets.token_urlsafe(8)
        number = len(record["chat_meta"]) + 1
        record["chats"][chat_id] = agent.new_session()
        record["chat_meta"].append({
            "chat_id": chat_id,
            "title": (title or "").strip() or f"Chat {number}",
            "titled": bool((title or "").strip()),
        })
        return chat_id

    def new_session():
        sid = secrets.token_urlsafe(24)
        record = {"csrf": secrets.token_urlsafe(32),
                  "chats": {}, "chat_meta": [], "shown": {}}
        while len(sessions) >= MAX_SESSIONS:
            sessions.pop(next(iter(sessions)))
        sessions[sid] = record
        new_chat_session(record)
        return sid, record

    def remember_shown(record, response):
        """Keep the server's own copy of every event row shown to this browser.

        Buttons on Today's picks, "See all picks" or an earlier chat can then act
        on an event the person can see even after a newer search replaced the
        chat's current list. Rows come from responses built here, never from the browser.
        """
        shown = record.setdefault("shown", {})
        for row in flatten_occurrences((response or {}).get("events") or []):
            if type(row.get("event_id")) is int:
                shown.pop(row["event_id"], None)
                shown[row["event_id"]] = row
        while len(shown) > MAX_SHOWN:
            shown.pop(next(iter(shown)))

    def shown_to(record, session, event_id):
        """The row for an event this browser can see, or None."""
        if type(event_id) is not int:
            return None
        if event_id in session.last_event_ids:
            return next((row for row in session.last_occurrences
                         if row.get("event_id") == event_id), None) or {"event_id": event_id}
        return (record.get("shown") or {}).get(event_id)

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype="application/json"):
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _send_file(self, file, ctype):
            data = file.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("X-Content-Type-Options", "nosniff")
            # Images only: an SVG opened directly still cannot run script or load anything.
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; sandbox")
            self.end_headers()
            self.wfile.write(data)

        def _body(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > 65536:
                    return None
                return json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, KeyError):
                return None

        def _query(self):
            return parse_qs(urlsplit(self.path).query)

        def _session(self, values, *, write=False):
            sid = str(values.get("session_id") or "")[:96]
            record = sessions.get(sid)
            if record is None:
                return None, None
            if write and self.headers.get("X-CSRF-Token") != record["csrf"]:
                return None, None
            return sid, record

        @staticmethod
        def _chat(record, values):
            """Resolve the requested conversation inside one browser session."""
            meta = record.get("chat_meta") or []
            if not meta:
                return None, None
            chat_id = str(values.get("chat_id") or "")[:64]
            if not chat_id:
                chat_id = meta[0]["chat_id"]
            session = record["chats"].get(chat_id)
            if session is None:
                return None, None
            return chat_id, session

        def _deny(self):
            self._send(403, {"error": "invalid session or CSRF token"})

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/":
                return self._send(200, PAGE, "text/html; charset=utf-8")
            if path == "/api/health":
                return self._send(200, status)
            if path.startswith("/media/"):
                found = event_media.media_file(path)
                if found is None:
                    return self._send(404, {"error": "not found"})
                return self._send_file(*found)
            if path == "/api/subway-stations":
                return self._send(200, {"stations": [
                    {"label": label, "value": value}
                    for label, value in station_options()]})
            query = {key: values[0] for key, values in self._query().items() if values}
            _, record = self._session(query)
            if record is None:
                return self._deny()
            if path == "/api/preferences":
                return self._send(200, store.get_preferences())
            if path == "/api/calendar":
                return self._send(200, {"entries": local_entries(store)})
            if path == "/api/freshness":
                return self._send(200, catalog_freshness(args.db))
            if path == "/api/refresh":
                return self._send(200, refresh_snapshot())
            if path == "/api/chats":
                return self._send(200, {"chats": [
                    {"chat_id": meta["chat_id"], "title": meta["title"]}
                    for meta in record["chat_meta"]]})
            chat_id, chat = self._chat(record, query)
            if chat is None:
                return self._send(404, {"error": "unknown chat"})
            if path == "/api/chat/transcript":
                return self._send(200, {"turns": chat.history[-40:]})
            if path == "/api/calendar/preview":
                preview_id = str(query.get("preview_id") or "")
                pending = chat.pending_preview or {}
                if not preview_id or pending.get("preview_id") != preview_id:
                    return self._send(404, {"error": "preview is not pending for this session"})
                try:
                    mutation = calendar_approval.read_preview(store, preview_id)
                except PermissionError:
                    return self._send(410, {"error": "preview is invalid or expired; ask for a fresh preview"})
                return self._send(200, mutation_for_ui(calendar, mutation))
            return self._send(404, {"error": "not found"})

        def do_POST(self):
            path = urlsplit(self.path).path
            body = self._body()
            if body is None:
                return self._send(400, {"error": "bad request"})
            if path == "/api/session":
                sid, record = new_session()
                return self._send(200, {"session_id": sid, "csrf_token": record["csrf"]})
            sid, record = self._session(body, write=True)
            if record is None:
                return self._deny()

            if path == "/api/refresh":
                started = start_refresh()
                return self._send(202 if started else 409, dict(refresh_snapshot(), started=started))

            if path == "/api/picks":
                # Today's picks: built from the saved profile alone, outside every chat.
                try:
                    response = agent.recommend_picks()
                except Exception:
                    return self._send(500, {"message": "Today's picks couldn't load.", "error": True})
                remember_shown(record, response)
                return self._send(200, response)

            if path == "/api/chats":
                chat_id = new_chat_session(record, body.get("title"))
                meta = record["chat_meta"][-1]
                return self._send(200, {"chat_id": chat_id, "title": meta["title"]})

            chat_id, session = self._chat(record, body)
            if session is None:
                return self._send(404, {"error": "unknown chat"})

            if path == "/api/chat":
                try:
                    response = agent.handle(session, body.get("message") or "")
                except Exception:
                    return self._send(500, {
                        "message": "Something went wrong handling that turn.",
                        "error": True})
                # A chat with no explicit title takes its name from the first
                # user message so the chat list stays recognizable.
                meta = next((m for m in record["chat_meta"] if m["chat_id"] == chat_id), None)
                first_message = (body.get("message") or "").strip()
                if meta is not None and not meta.get("titled") and first_message:
                    meta["title"] = first_message[:42] + ("…" if len(first_message) > 42 else "")
                    meta["titled"] = True
                    response["chat_title"] = meta["title"]
                remember_shown(record, response)
                return self._send(200, response)

            if path == "/api/reset":
                pending = session.pending_preview or {}
                if pending.get("preview_id"):
                    try:
                        calendar.cancel_calendar_preview(pending["preview_id"])
                    except Exception:
                        pass
                record["chats"][chat_id] = agent.new_session()
                return self._send(200, {"ok": True})

            if path == "/api/preferences":
                try:
                    updates = validate_preference_updates(body.get("updates") or {})
                    clears = body.get("clears") or []
                    if not isinstance(clears, list) or any(not isinstance(key, str) for key in clears):
                        raise ValueError("clears must be a list of preference keys")
                    changes = dict(updates)
                    for key in clears:
                        if key not in PREFERENCE_KEYS:
                            raise ValueError("unsupported preference key")
                        changes.setdefault(key, None)
                    return self._send(200, {"preferences": store.update_preferences(changes)})
                except (ValueError, TypeError) as error:
                    return self._send(400, {"error": str(error)})

            if path == "/api/feedback":
                try:
                    event_id = body.get("event_id")
                    reaction = body.get("reaction")
                    if shown_to(record, session, event_id) is None:
                        raise ValueError("choose an occurrence currently shown in the results")
                    if reaction not in {"like", "dismiss", "unlike", "undismiss"}:
                        raise ValueError("reaction must be like, dismiss, unlike or undismiss")
                    if reaction in {"unlike", "undismiss"}:
                        (store.clear_like if reaction == "unlike" else store.clear_dismissal)(event_id)
                        return self._send(200, {"ok": True,
                                                "feedback": store.get_event_feedback().get(event_id)})
                    action_id = body.get("action_id")
                    if reaction == "dismiss" and (not isinstance(action_id, str) or not action_id.strip()):
                        raise ValueError("dismissal requires a stable action_id")
                    store.set_event_feedback(event_id, reaction, action_id=action_id)
                    return self._send(200, {"ok": True,
                                            "feedback": store.get_event_feedback().get(event_id)})
                except ValueError as error:
                    return self._send(409 if "action_id" in str(error) else 400,
                                      {"error": str(error)})

            if path == "/api/calendar/propose_add":
                event_id = body.get("event_id")
                row = shown_to(record, session, event_id)
                if row is None:
                    return self._send(400, {"error": "choose an occurrence currently shown in the results"})
                known = None if event_id in session.last_event_ids else row
                return self._send(200, agent.propose_event_occurrence(session, event_id, known))

            if path == "/api/calendar/propose_remove":
                entry_id = body.get("entry_id")
                if type(entry_id) is not int or not any(
                        e["entry_id"] == entry_id for e in store.list_calendar_entries()):
                    return self._send(400, {"error": "choose an entry that is on your calendar"})
                return self._send(200, agent.propose_entry_removal(session, entry_id))

            if path == "/api/calendar/cancel":
                preview_id = str(body.get("preview_id") or "")
                pending = session.pending_preview or {}
                if pending.get("preview_id") != preview_id:
                    return self._send(409, {"error": "preview is not pending for this session"})
                calendar.cancel_calendar_preview(preview_id)
                session.pending_preview = None
                return self._send(200, {"cancelled": True, "changed": False})

            if path == "/api/calendar/confirm":
                preview_id = str(body.get("preview_id") or "")
                pending = session.pending_preview or {}
                if pending.get("preview_id") != preview_id:
                    return self._send(409, {"error": "preview is not pending for this session"})
                try:
                    mutation = calendar_approval.read_preview(store, preview_id)
                    token = calendar_approval.confirm_preview(store, preview_id)
                    result = calendar.edit_calendar(
                        mutation["action"], entry_id=mutation.get("entry_id"),
                        approval_token=token, **mutation.get("changes", {}))
                except PermissionError:
                    session.pending_preview = None
                    return self._send(409, {"error":
                        "approval is expired, reused, mismatched, or stale; request a fresh preview"})
                except ValueError as error:
                    session.pending_preview = None
                    return self._send(400, {"error":
                        str(error) + "; request a fresh preview"})
                session.pending_preview = None
                return self._send(200, dict(result, entries=local_entries(store)))

            return self._send(404, {"error": "not found"})

        def log_message(self, *args):
            pass

    print(f"Serving on http://localhost:{args.port}")
    for key, value in status.items():
        print(f"  {key}: {value}")
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    # Load .env (if present) before reading any Gemini-related env vars.
    # Deliberately NOT inside main(): tests that call main()-adjacent
    # helpers with os.environ already patched must never have a real .env
    # file leak real keys into them. load_env_file() never overrides
    # already-set vars and only returns variable NAMES, never values.
    import gemini_keys
    gemini_keys.load_env_file(ROOT / ".env")
    main()
