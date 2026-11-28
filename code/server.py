"""Stage 1 demo server: a barebones chat UI over the agent.

Uses only the standard library. Run from the repository root:

    .venv/bin/python code/server.py [--port 8000] [--no-verify]
        [--interpreter rule|gemini] [--user-db PATH] [--db PATH]

Environment: GEMINI_API_KEY selects the model interpreter when present;
GOOGLE_MAPS_API_KEY enables live travel/weather checks. Both are optional.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import argparse
import json
from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent import Agent
from event_retrieval import DB_PATH as EVENT_DB_PATH
from tools import EventSearchTools
from user_db import DB_PATH as USER_DB_PATH, UserStore

ROOT = Path(__file__).resolve().parents[1]
MODELS = ROOT / "models"

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>NYC Community EngAgent — Stage 1 demo</title>
<style>
  body { font-family: -apple-system, system-ui, sans-serif; margin: 0;
         display: flex; height: 100vh; background: #f5f5f4; }
  #chat { flex: 1; display: flex; flex-direction: column; max-width: 780px;
          margin: 0 auto; background: #fff; border-left: 1px solid #ddd;
          border-right: 1px solid #ddd; }
  #log { flex: 1; overflow-y: auto; padding: 16px; }
  .msg { margin: 8px 0; padding: 8px 12px; border-radius: 10px;
         white-space: pre-wrap; }
  .user { background: #dbeafe; margin-left: 15%; }
  .bot { background: #f0fdf4; margin-right: 15%; }
  .err { background: #fef2f2; }
  .card { border: 1px solid #d4d4d4; border-radius: 8px; padding: 10px;
          margin: 8px 15% 8px 0; background: #fff; }
  .card h4 { margin: 0 0 4px; }
  .meta { color: #555; font-size: 13px; }
  .occ { margin: 4px 0 0 12px; font-size: 13px; }
  #bar { display: flex; padding: 10px; border-top: 1px solid #ddd; }
  #in { flex: 1; padding: 8px; font-size: 15px; }
  button { padding: 8px 14px; margin-left: 6px; cursor: pointer; }
  #dev { width: 320px; overflow-y: auto; padding: 12px; font-size: 12px;
         font-family: ui-monospace, monospace; background: #111827;
         color: #d1d5db; }
  #dev pre { white-space: pre-wrap; }
  #status { padding: 6px 12px; font-size: 13px; background: #fffbeb;
            border-bottom: 1px solid #eee; }
</style></head><body>
<div id="chat">
  <div id="status">…</div>
  <div id="log"></div>
  <div id="bar">
    <input id="in" placeholder="e.g. park cleanups in Brooklyn this weekend"
           autofocus autocomplete="off">
    <button id="send">Send</button>
    <button id="reset">Reset</button>
  </div>
</div>
<div id="dev"><b>Dev panel</b><pre id="devlog"></pre></div>
<script>
const log = document.getElementById('log'), devlog = document.getElementById('devlog');
const sid = localStorage.getItem('cea_sid') ||
            (localStorage.setItem('cea_sid', crypto.randomUUID()), localStorage.getItem('cea_sid'));
function add(cls, text) {
  const d = document.createElement('div'); d.className = 'msg ' + cls;
  d.textContent = text; log.appendChild(d); log.scrollTop = log.scrollHeight;
  return d;
}
function links(urls) {
  const s = document.createElement('span');
  urls.forEach(u => { const a = document.createElement('a');
    a.href = u; a.textContent = 'publisher'; a.target = '_blank';
    a.rel = 'noopener noreferrer'; s.appendChild(a); s.append(' '); });
  return s;
}
function when(e) {
  let t = e.start_date || 'date unknown';
  if (e.start_time) t += ' · ' + e.start_time + (e.end_time ? '–' + e.end_time : '');
  t += ' ' + (e.timezone || '');
  return t;
}
function card(e) {
  const d = document.createElement('div'); d.className = 'card';
  const h = document.createElement('h4'); h.textContent = e.title || 'Untitled';
  d.appendChild(h);
  const m = document.createElement('div'); m.className = 'meta';
  m.textContent = [when(e), e.display_location,
    e.resolved_attendance_mode ? 'attendance: ' + e.resolved_attendance_mode : 'attendance unverified',
    e.setting_label,
    e.travel_minutes == null ? null : 'travel ≈ ' + Math.round(e.travel_minutes) + ' min',
    e.precipitation_probability == null ? null : 'precipitation ' + e.precipitation_probability + '%',
    e.occurrence_count > 1 ? e.occurrence_count + ' matching times' : null,
  ].filter(Boolean).join(' · ');
  d.appendChild(m);
  if (e.description) { const p = document.createElement('div'); p.className = 'meta';
    p.textContent = e.description.slice(0, 300); d.appendChild(p); }
  const l = links(e.source_urls || []);
  if (e.registration_url) { const a = document.createElement('a');
    a.href = e.registration_url; a.textContent = 'register'; a.target = '_blank';
    a.rel = 'noopener noreferrer'; l.appendChild(a); }
  d.appendChild(l);
  (e.occurrences || []).forEach(o => {
    const od = document.createElement('div'); od.className = 'occ';
    od.textContent = '↳ #' + o.event_id + ' ' + when(o) + ' — ' +
      o.display_location + ' (' + o.setting_label + ') ';
    od.appendChild(links(o.source_urls || []));
    if (o.registration_url) { const a = document.createElement('a');
      a.href = o.registration_url; a.textContent = 'register';
      a.target = '_blank'; a.rel = 'noopener noreferrer'; od.appendChild(a); }
    d.appendChild(od);
  });
  log.appendChild(d); log.scrollTop = log.scrollHeight;
}
async function send() {
  const inp = document.getElementById('in'), text = inp.value.trim();
  if (!text) return;
  inp.value = ''; add('user', text);
  const wait = add('bot', '…');
  try {
    const r = await fetch('/api/chat', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({session_id: sid, message: text})});
    const res = await r.json();
    wait.remove();
    add('bot' + (res.error ? ' err' : ''), res.message);
    (res.events || []).forEach(card);
    devlog.textContent = JSON.stringify(
      {applied: res.applied, diagnostics: res.diagnostics,
       relaxation: res.relaxation, trace: res.trace}, null, 2);
  } catch (e) {
    wait.remove(); add('bot err', 'Request failed: ' + e.message);
  }
}
document.getElementById('send').onclick = send;
document.getElementById('in').addEventListener('keydown', e => {
  if (e.key === 'Enter') send(); });
document.getElementById('reset').onclick = async () => {
  await fetch('/api/reset', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({session_id: sid})});
  log.innerHTML = ''; devlog.textContent = ''; add('bot', 'Session reset.'); };
fetch('/api/health').then(r => r.json()).then(h => {
  document.getElementById('status').textContent =
    'catalog: ' + h.catalog + ' · ranker: ' + h.ranker +
    ' · interpreter: ' + h.interpreter + ' · publisher verification: ' +
    (h.verify ? 'on' : 'off') + ' · maps key: ' + (h.maps_key ? 'set' : 'unset');
});
</script></body></html>"""


class LexicalRanker:
    """Offline fallback ranker used only when the ONNX models are absent.

    Mirrors the lexical half of the retrieval pipeline (title-weighted term
    scoring) so the demo runs without models. Real runs should download the
    models and use HybridRanker.
    """

    def __init__(self):
        from event_retrieval import STOP_WORDS, rank_score, words
        self._stop, self._score, self._words = STOP_WORDS, rank_score, words

    def __call__(self, query, events, limit):
        return self.rank_candidates(query, events, min(limit, 8))

    def rank_candidates(self, query, events, limit):
        if not query.strip() or not events or not limit:
            return []
        terms = set(self._words(query)) - self._stop
        scored = [dict(event, score=float(self._score(terms, event)))
                  for event in events]
        return [e for e in sorted(scored, key=lambda e: -e["score"])
                if e["score"] > 0][:limit]


def build_agent(user_db=None, db=None, *, verify=True, interpreter=None, now=None):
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
        source_verifier_factory=verifier_factory)
    from interpreter import default_interpreter
    agent = Agent(tools, store, interpreter or default_interpreter(now), now=now)
    return agent, ranker_name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", type=Path, default=EVENT_DB_PATH)
    parser.add_argument("--user-db", type=Path, default=USER_DB_PATH)
    parser.add_argument("--no-verify", action="store_true",
                        help="skip live publisher verification (fixture catalogs only)")
    parser.add_argument("--interpreter", choices=["rule", "gemini"], default=None)
    args = parser.parse_args()

    if args.interpreter == "rule":
        from interpreter import RuleInterpreter
        interpreter = RuleInterpreter(None)
    elif args.interpreter == "gemini":
        from interpreter import GeminiInterpreter
        interpreter = GeminiInterpreter()
    else:
        interpreter = None
    agent, ranker_name = build_agent(
        args.user_db, args.db, verify=not args.no_verify,
        interpreter=interpreter)
    sessions = {}
    import interpreter as interp_mod
    status = {
        "catalog": str(args.db) + (" (missing!)" if not args.db.exists() else ""),
        "ranker": ranker_name,
        "interpreter": "gemini" if isinstance(
            agent.interpreter, interp_mod.GeminiInterpreter) else "rule fallback",
        "verify": not args.no_verify,
        "maps_key": bool(__import__("os").environ.get("GOOGLE_MAPS_API_KEY")),
    }

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype="application/json"):
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/":
                self._send(200, PAGE, "text/html; charset=utf-8")
            elif self.path == "/api/health":
                self._send(200, status)
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(length, 65536)) or b"{}")
            except (ValueError, KeyError):
                return self._send(400, {"error": "bad request"})
            sid = str(body.get("session_id") or uuid.uuid4())[:64]
            if self.path == "/api/chat":
                session = sessions.setdefault(sid, agent.new_session())
                try:
                    response = agent.handle(session, body.get("message") or "")
                except Exception:
                    return self._send(500, {
                        "message": "Something went wrong handling that turn.",
                        "error": True})
                self._send(200, response)
            elif self.path == "/api/reset":
                sessions.pop(sid, None)
                self._send(200, {"ok": True})
            else:
                self._send(404, {"error": "not found"})

        def log_message(self, *args):
            pass

    print(f"Serving on http://localhost:{args.port}")
    for key, value in status.items():
        print(f"  {key}: {value}")
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
