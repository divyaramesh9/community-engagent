"""Stage 2 demo server: chat, preferences, feedback, and trusted calendar approval.

Uses only the standard library. Run from the repository root:

    .venv/bin/python code/server.py [--port 8000] [--no-verify]
        [--interpreter rule|gemini] [--user-db PATH] [--db PATH]

Environment: GEMINI_API_KEY selects the model interpreter when present;
GOOGLE_MAPS_API_KEY enables live travel/weather checks. Both are optional.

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
import sys
import time
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent import Agent, PREFERENCE_KEYS, validate_preference_updates
import calendar_approval
from scrape_events import catalog_freshness, prepare_database
from event_retrieval import DB_PATH as EVENT_DB_PATH, NY, STOP_WORDS, rank_score, words
from tools import CalendarTools, EventSearchTools
from user_db import DB_PATH as USER_DB_PATH, UserStore

ROOT = Path(__file__).resolve().parents[1]
MODELS = ROOT / "models"

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>NYC Community EngAgent — Stage 2 demo</title>
<style>
  body { font-family: -apple-system, system-ui, sans-serif; margin: 0;
         display: flex; height: 100vh; background: #f5f5f4; }
  #chat { flex: 1; display: flex; flex-direction: column; min-width: 420px;
          background: #fff; border-right: 1px solid #ddd; }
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
  .occ { margin: 5px 0 0 12px; font-size: 13px; border-top: 1px dotted #ddd;
         padding-top: 4px; }
  #bar { display: flex; padding: 10px; border-top: 1px solid #ddd; }
  #in { flex: 1; padding: 8px; font-size: 15px; }
  button { padding: 5px 9px; margin: 2px; cursor: pointer; }
  #bar button { padding: 8px 14px; margin-left: 6px; }
  #side { width: 390px; overflow-y: auto; padding: 12px; font-size: 13px;
          background: #fafafa; }
  #side section { background: #fff; border: 1px solid #ddd; border-radius: 8px;
                  padding: 10px; margin-bottom: 10px; }
  #side h3 { margin: 0 0 8px; }
  #side label { display: block; margin: 6px 0; }
  #side input, #side select { width: 96%; padding: 5px; margin-top: 2px; }
  #side input[type=checkbox] { width: auto; }
  #devlog { white-space: pre-wrap; font-family: ui-monospace, monospace;
            font-size: 11px; max-height: 180px; overflow-y: auto; }
  #status { padding: 6px 12px; font-size: 13px; background: #fffbeb;
            border-bottom: 1px solid #eee; }
  .warn { background: #fff7ed; border: 1px solid #fdba74; padding: 6px;
          border-radius: 6px; margin: 6px 0; }
  .small { color: #666; font-size: 12px; }
  .calentry { border-top: 1px solid #eee; padding: 6px 0; }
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
<div id="side">
  <section id="proposalbox"><h3>Calendar preview</h3><div id="proposal">No pending preview.</div></section>
  <section><h3>Calendar <button id="refreshcal">Refresh</button></h3><div id="calendar">Loading…</div></section>
  <section><h3>Saved preferences</h3>
    <form id="prefs">
      <label>Interests (comma-separated)<input id="p_interests"></label>
      <label>Borough<select id="p_borough"><option value="">none</option><option>Bronx</option><option>Brooklyn</option><option>Manhattan</option><option>Queens</option><option>Staten Island</option></select></label>
      <label>Borough use<select id="p_borough_mode"><option value="prefer">flexible preference</option><option value="only">hard requirement</option></select></label>
      <label>Usual starting point<input id="p_origin"></label>
      <label>Transport<select id="p_transport"><option value="">none</option><option>car</option><option>public transit</option><option>walk</option><option>bike</option></select></label>
      <label>Travel limit (minutes)<input id="p_travel" type="number" min="0" step="1"></label>
      <label><input id="p_avoid" type="checkbox"> Avoid calendar conflicts</label>
      <button type="submit">Save preferences</button>
      <div class="small">Blank optional fields are cleared when saved.</div>
    </form><div id="prefmsg" class="small"></div>
  </section>
  <section><h3>Source freshness <button id="refreshfresh">Refresh</button></h3><div id="freshness">Loading…</div></section>
  <section><h3>Dev trace</h3><pre id="devlog"></pre></section>
</div>
<script>
const log = document.getElementById('log'), devlog = document.getElementById('devlog');
let sid = localStorage.getItem('cea_sid') || '';
let csrf = localStorage.getItem('cea_csrf') || '';
function add(cls, text) {
  const d = document.createElement('div'); d.className = 'msg ' + cls;
  d.textContent = text; log.appendChild(d); log.scrollTop = log.scrollHeight;
  return d;
}
async function api(path, options={}) {
  options.headers = Object.assign({}, options.headers || {});
  if (options.method && options.method !== 'GET') options.headers['X-CSRF-Token'] = csrf;
  const r = await fetch(path, options);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || data.message || ('HTTP ' + r.status));
  return data;
}
function post(path, obj) {
  return api(path, {method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify(Object.assign({session_id: sid}, obj || {}))});
}
async function initSession() {
  if (sid && csrf) {
    try { await api('/api/preferences?session_id=' + encodeURIComponent(sid)); return; } catch (_) {}
  }
  const data = await api('/api/session', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
  sid = data.session_id; csrf = data.csrf_token;
  localStorage.setItem('cea_sid', sid); localStorage.setItem('cea_csrf', csrf);
}
function externalLink(url, label) {
  const a = document.createElement('a');
  a.href = url; a.textContent = label; a.target = '_blank';
  a.rel = 'noopener noreferrer';
  return a;
}
function links(urls) {
  const s = document.createElement('span');
  (urls || []).forEach(u => {
    s.appendChild(externalLink(u, 'publisher')); s.append(' '); });
  return s;
}
function prettyDate(iso) {
  const m = /^(\\d{4})-(\\d{2})-(\\d{2})$/.exec(iso || '');
  if (!m) return iso || 'date unknown';
  const months = ['January', 'February', 'March', 'April', 'May', 'June',
    'July', 'August', 'September', 'October', 'November', 'December'];
  return months[Number(m[2]) - 1] + ' ' + Number(m[3]) + ', ' + m[1];
}
function when(e) {
  let t = e.start_date ? prettyDate(e.start_date) : 'date unknown';
  if (e.start_time) t += ' · ' + e.start_time + (e.end_time ? '–' + e.end_time : '');
  t += ' ' + (e.timezone || '');
  return t;
}
async function feedback(eventId, reaction, button) {
  if (reaction === 'dismiss' && !button.dataset.actionId) button.dataset.actionId = crypto.randomUUID();
  try {
    await post('/api/feedback', {event_id: eventId, reaction: reaction,
                                 action_id: button.dataset.actionId || null});
    button.disabled = true; button.textContent = reaction === 'like' ? 'Liked' : 'Dismissed';
  } catch (e) { add('bot err', 'Feedback was not saved: ' + e.message + '. You can retry the same button.'); }
}
function occurrenceControls(o, host) {
  const row = document.createElement('span');
  const like = document.createElement('button'); like.textContent = 'Like';
  const dismiss = document.createElement('button'); dismiss.textContent = 'Dismiss';
  like.onclick = () => feedback(o.event_id, 'like', like);
  dismiss.onclick = () => feedback(o.event_id, 'dismiss', dismiss);
  const addcal = document.createElement('button'); addcal.textContent = 'Add to calendar';
  addcal.onclick = () => proposeAdd(o.event_id);
  row.append(like, dismiss, addcal); host.appendChild(row);
}
function occurrenceRow(o, parent, occurrencePosition) {
  const od = document.createElement('div'); od.className = 'occ';
  od.textContent = '↳ row ' + occurrencePosition + ': ' + when(o) + ' — ' +
    (o.display_location || parent.display_location || 'Location not published') +
    ' (' + (o.setting_label || parent.setting_label || 'setting unverified') + ') ' +
    (o.travel_minutes == null ? '' : '· travel ≈ ' + Math.round(o.travel_minutes) + ' min ');
  od.appendChild(links(o.source_urls && o.source_urls.length ? o.source_urls : parent.source_urls));
  if (o.registration_url || parent.registration_url) {
    od.appendChild(externalLink(o.registration_url || parent.registration_url, 'register')); }
  occurrenceControls(o, od);
  parent.element.appendChild(od);
}
function card(e, positions) {
  positions.card += 1;
  const d = document.createElement('div'); d.className = 'card';
  const h = document.createElement('h4'); h.textContent = 'Event ' + positions.card + ': ' + (e.title || 'Untitled');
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
  if (e.registration_url) l.appendChild(externalLink(e.registration_url, 'register'));
  d.appendChild(l);
  const holder = {element: d, display_location: e.display_location,
                  setting_label: e.setting_label, source_urls: e.source_urls || [],
                  registration_url: e.registration_url};
  const options = (e.occurrences && e.occurrences.length ? e.occurrences : [e]);
  options.forEach(o => occurrenceRow(o, holder, ++positions.occurrence));
  log.appendChild(d); log.scrollTop = log.scrollHeight;
}
async function proposeAdd(eventId) {
  try {
    const res = await post('/api/calendar/propose_add', {event_id: eventId});
    add('bot' + (res.error ? ' err' : ''), res.message);
    if (res.proposal) loadPreview(res.proposal.preview_id);
  } catch (e) { add('bot err', 'Could not prepare the calendar preview: ' + e.message); }
}
function prefFill(p) {
  document.getElementById('p_interests').value = (p.interests || []).join(', ');
  document.getElementById('p_borough').value = p.borough || '';
  document.getElementById('p_borough_mode').value = p.borough_enforcement || 'prefer';
  document.getElementById('p_origin').value = p.origin || '';
  document.getElementById('p_transport').value = p.transport_mode || '';
  document.getElementById('p_travel').value = p.max_travel_minutes == null ? '' : p.max_travel_minutes;
  document.getElementById('p_avoid').checked = p.avoid_calendar_conflicts === true;
}
async function loadPrefs() {
  try { prefFill(await api('/api/preferences?session_id=' + encodeURIComponent(sid))); }
  catch (e) { document.getElementById('prefmsg').textContent = e.message; }
}
document.getElementById('prefs').onsubmit = async ev => {
  ev.preventDefault();
  const updates = {}, clears = [];
  const interests = document.getElementById('p_interests').value.split(',').map(x => x.trim()).filter(Boolean);
  if (interests.length) updates.interests = interests; else clears.push('interests');
  const borough = document.getElementById('p_borough').value;
  if (borough) { updates.borough = borough; updates.borough_enforcement = document.getElementById('p_borough_mode').value; }
  else clears.push('borough', 'borough_enforcement');
  const origin = document.getElementById('p_origin').value.trim();
  if (origin) updates.origin = origin; else clears.push('origin');
  const transport = document.getElementById('p_transport').value;
  if (transport) updates.transport_mode = transport; else clears.push('transport_mode');
  const travel = document.getElementById('p_travel').value;
  if (travel !== '') updates.max_travel_minutes = Number(travel); else clears.push('max_travel_minutes');
  if (document.getElementById('p_avoid').checked) updates.avoid_calendar_conflicts = true;
  else clears.push('avoid_calendar_conflicts');
  try {
    const res = await post('/api/preferences', {updates: updates, clears: clears});
    prefFill(res.preferences || {}); document.getElementById('prefmsg').textContent = 'Preferences saved.';
  } catch (e) { document.getElementById('prefmsg').textContent = e.message; }
};
function renderMutationPart(label, obj) {
  const d = document.createElement('div');
  const b = document.createElement('b'); b.textContent = label; d.appendChild(b);
  if (!obj) { d.append(' — none'); return d; }
  const rows = [
    ['Title', obj.title], ['Location', obj.location || 'not specified'],
    ['Starts', obj.starts_local || obj.starts_at], ['Ends', obj.ends_local || obj.ends_at],
    ['Source', obj.source_url || 'none'],
  ];
  rows.forEach(pair => { const r = document.createElement('div'); r.className = 'small';
    if (pair[0] === 'Source' && obj.source_url) {
      r.textContent = 'Source: ';
      r.appendChild(externalLink(obj.source_url, obj.source_url));
    } else {
      r.textContent = pair[0] + ': ' + (pair[1] || 'not specified');
    }
    d.appendChild(r); });
  return d;
}
async function loadPreview(previewId) {
  const box = document.getElementById('proposal'); box.textContent = 'Loading preview…';
  try {
    const p = await api('/api/calendar/preview?session_id=' + encodeURIComponent(sid) +
                        '&preview_id=' + encodeURIComponent(previewId));
    box.textContent = '';
    const title = document.createElement('div');
    title.textContent = 'Action: ' + p.action;
    box.appendChild(title);
    if (p.conflict === true) { const w = document.createElement('div'); w.className = 'warn';
      w.textContent = 'Warning: this overlaps an existing calendar entry.'; box.appendChild(w); }
    if (p.conflict == null && p.action !== 'remove') { const w = document.createElement('div'); w.className = 'warn';
      w.textContent = 'Availability could not be verified; it is not being treated as free.'; box.appendChild(w); }
    box.appendChild(renderMutationPart('Before', p.before));
    box.appendChild(renderMutationPart('After', p.after));
    const confirm = document.createElement('button'); confirm.textContent = 'Confirm exact change';
    const cancel = document.createElement('button'); cancel.textContent = 'Cancel';
    confirm.onclick = () => confirmPreview(previewId);
    cancel.onclick = () => cancelPreview(previewId);
    box.append(confirm, cancel);
  } catch (e) { box.textContent = 'Preview unavailable: ' + e.message; }
}
async function confirmPreview(previewId) {
  try {
    const res = await post('/api/calendar/confirm', {preview_id: previewId});
    document.getElementById('proposal').textContent = 'No pending preview.';
    add('bot', 'Calendar ' + res.status + '.');
    loadCalendar();
  } catch (e) {
    add('bot err', 'Calendar confirmation failed: ' + e.message);
    document.getElementById('proposal').textContent = 'No pending preview.';
  }
}
async function cancelPreview(previewId) {
  try { await post('/api/calendar/cancel', {preview_id: previewId}); } catch (_) {}
  document.getElementById('proposal').textContent = 'No pending preview.';
  add('bot', 'Calendar change cancelled. Your calendar is unchanged.');
}
async function loadCalendar() {
  const box = document.getElementById('calendar'); box.textContent = 'Loading…';
  try {
    const data = await api('/api/calendar?session_id=' + encodeURIComponent(sid));
    box.textContent = '';
    if (!data.entries.length) { box.textContent = 'No saved calendar entries.'; return; }
    data.entries.forEach(e => {
      const d = document.createElement('div'); d.className = 'calentry';
      const t = document.createElement('div'); t.textContent = e.title; d.appendChild(t);
      const m = document.createElement('div'); m.className = 'small';
      m.textContent = e.start_local + ' – ' + e.end_local + ' · ' + (e.location || 'location not specified') +
        (e.event_id ? ' · linked catalog event' : ' · manual entry'); d.appendChild(m);
      if (e.source_url) d.appendChild(externalLink(e.source_url, 'source'));
      box.appendChild(d);
    });
  } catch (e) { box.textContent = 'Could not load calendar: ' + e.message; }
}
async function loadFreshness() {
  const box = document.getElementById('freshness'); box.textContent = 'Loading…';
  try {
    const data = await api('/api/freshness?session_id=' + encodeURIComponent(sid));
    box.textContent = '';
    if (data.error) { box.textContent = 'Freshness unavailable: ' + data.error; return; }
    const summary = document.createElement('div'); summary.className = 'small';
    summary.textContent = 'Latest refresh run: ' + (data.latest_run_id || 'none recorded') +
      (data.latest_run_partial_failure ? ' · partially failed' : '');
    box.appendChild(summary);
    (data.sources || []).forEach(src => {
      const d = document.createElement('div'); d.className = 'small';
      const success = src.last_success_at || 'never';
      d.textContent = src.source + ': last success ' + success +
        (src.stale_over_24h ? ' · stale (>24h or never)' : ' · fresh') +
        (src.failure ? ' · last error: ' + src.failure : '');
      box.appendChild(d);
    });
  } catch (e) { box.textContent = 'Could not load freshness: ' + e.message; }
}
document.getElementById('refreshcal').onclick = loadCalendar;
document.getElementById('refreshfresh').onclick = loadFreshness;
async function send() {
  const inp = document.getElementById('in'), text = inp.value.trim();
  if (!text) return;
  inp.value = ''; add('user', text);
  const wait = add('bot', '…');
  try {
    const res = await post('/api/chat', {message: text});
    wait.remove();
    add('bot' + (res.error ? ' err' : ''), res.message);
    const positions = {card: 0, occurrence: 0};
    (res.events || []).forEach(e => card(e, positions));
    if (res.proposal) loadPreview(res.proposal.preview_id);
    if (res.preferences) prefFill(res.preferences);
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
  await post('/api/reset', {});
  log.innerHTML = ''; devlog.textContent = ''; add('bot', 'Session reset. Saved preferences and calendar entries are unchanged.'); };
(async function start() {
  await initSession();
  fetch('/api/health').then(r => r.json()).then(h => {
    document.getElementById('status').textContent =
      'catalog: ' + h.catalog + ' · ranker: ' + h.ranker +
      ' · interpreter: ' + h.interpreter + ' · startup ' + h.startup_ms + ' ms' +
      ' · publisher verification: ' +
      (h.verify ? 'on' : 'off') + ' · maps key: ' + (h.maps_key ? 'set' : 'unset') +
      (h.provider_outage_demo ? ' · OFFLINE PROVIDER-OUTAGE DEMO: ' + h.provider_outage_demo : '');
  });
  loadPrefs(); loadCalendar(); loadFreshness();
})();
</script></body></html>"""


class LexicalRanker:
    """Offline fallback ranker used only when the ONNX models are absent."""

    def __call__(self, query, events, limit):
        return self.rank_candidates(query, events, min(limit, 8))

    def rank_candidates(self, query, events, limit):
        if not events or not limit:
            return []
        if not query.strip():
            return [dict(event, score=0.0) for event in events[:limit]]
        terms = set(words(query)) - STOP_WORDS
        scored = [dict(event, score=float(rank_score(terms, event)))
                  for event in events]
        return [event for event in sorted(scored, key=lambda item: -item["score"])
                if event["score"] > 0][:limit]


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
    args = parser.parse_args()

    if args.interpreter == "rule":
        from interpreter import RuleInterpreter
        interpreter = RuleInterpreter(None)
    elif args.interpreter == "gemini":
        from interpreter import GeminiInterpreter
        try:
            interpreter = GeminiInterpreter()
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
        interpreter=interpreter)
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
    startup_ms = round((time.monotonic() - startup_started) * 1000, 1)
    store = agent.store
    calendar = agent.calendar_tools
    sessions = {}
    import interpreter as interp_mod
    status = {
        "catalog": str(args.db) + (" (missing!)" if not args.db.exists() else ""),
        "catalog_migration": catalog_migration,
        "ranker": ranker_name,
        "interpreter": "gemini" if isinstance(
            agent.interpreter, interp_mod.GeminiInterpreter) else "rule fallback",
        "verify": not args.no_verify,
        "maps_key": bool(os.environ.get("GOOGLE_MAPS_API_KEY")),
        "provider_outage_demo": args.simulate_provider_outage or None,
        "startup_ms": startup_ms,
    }

    def new_session():
        sid = secrets.token_urlsafe(24)
        sessions[sid] = {"csrf": secrets.token_urlsafe(32),
                         "agent": agent.new_session()}
        return sid, sessions[sid]

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype="application/json"):
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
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

        def _deny(self):
            self._send(403, {"error": "invalid session or CSRF token"})

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/":
                return self._send(200, PAGE, "text/html; charset=utf-8")
            if path == "/api/health":
                return self._send(200, status)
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
            if path == "/api/calendar/preview":
                preview_id = str(query.get("preview_id") or "")
                pending = record["agent"].pending_preview or {}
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
            session = record["agent"]

            if path == "/api/chat":
                try:
                    response = agent.handle(session, body.get("message") or "")
                except Exception:
                    return self._send(500, {
                        "message": "Something went wrong handling that turn.",
                        "error": True})
                return self._send(200, response)

            if path == "/api/reset":
                record["agent"] = agent.new_session()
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
                    if type(event_id) is not int or event_id not in session.last_event_ids:
                        raise ValueError("choose an occurrence currently shown in the results")
                    if reaction not in {"like", "dismiss"}:
                        raise ValueError("reaction must be like or dismiss")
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
                if type(event_id) is not int or event_id not in session.last_event_ids:
                    return self._send(400, {"error": "choose an occurrence currently shown in the results"})
                return self._send(200, agent.propose_event_occurrence(session, event_id))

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
    main()
