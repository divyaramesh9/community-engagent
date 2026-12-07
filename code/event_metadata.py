"""Persist Gemini metadata separately from publisher data."""
import json
import sys
from hashlib import sha256
from urllib.error import HTTPError, URLError
from time import sleep

import gemini_keys
from gemini_client import (
    DETAIL_FIELDS, DETAIL_TEXT_LIMIT, FIELDS, GENERIC_PLACES, PROMPT, classify, fetch_publisher_detail,
    publisher_host, PUBLISHER_HOSTS, review_fields,
    TEMPORARY_HTTP_ERRORS,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS event_enrichment (
    event_id INTEGER PRIMARY KEY REFERENCES events(event_id),
    fingerprint TEXT NOT NULL,
    model TEXT NOT NULL,
    metadata_json TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS enrichment_new_source AFTER INSERT ON event_sources
BEGIN
    DELETE FROM event_enrichment WHERE event_id = new.event_id;
END;
CREATE TRIGGER IF NOT EXISTS enrichment_changed_source AFTER UPDATE OF source_url, active ON event_sources
WHEN old.source_url <> new.source_url OR old.active <> new.active
BEGIN
    DELETE FROM event_enrichment WHERE event_id = new.event_id;
END;
CREATE TRIGGER IF NOT EXISTS enrichment_removed_source AFTER DELETE ON event_sources
BEGIN
    DELETE FROM event_enrichment WHERE event_id = old.event_id;
END;
"""
GENERAL_TYPES = {"public_meeting", "community_meeting", "community_event", "civic_engagement"}
PROMPT_VERSION = sha256(PROMPT.encode()).hexdigest()
EXTENDED_RETRY_DELAYS = (5, 10, 20, 40, 80)
HTTP_RETRY_DELAYS = (2, 5)


def missing_place(value):
    normalized = (value or "").casefold().strip(" ,.")
    return not normalized or normalized in GENERIC_PLACES


def fingerprint(event):
    published = [event.get(name) for name in (*FIELDS, *DETAIL_FIELDS) if name != "detail_text"]
    return sha256(json.dumps([PROMPT_VERSION, published], ensure_ascii=False).encode()).hexdigest()


def accepted_metadata(event, labels):
    review = review_fields(event, labels)
    proposed = {
        "venue_name": review["gemini_venue_name"] if review["venue_passed_text_checks"] else None,
        "display_venue": (review["gemini_inferred_venue_name"]
                          if review["inferred_venue_quotes_found"] else None),
        "street_address": review["street_address_for_review"] if review["address_passed_text_checks"] else None,
        **{name: labels[name] for name in ("attendance_mode", "setting", "event_type")},
    }
    if proposed["event_type"] == "other" and event.get("event_type"):
        proposed.pop("event_type")
    return {key: value for key, value in proposed.items() if value and value != "unknown"}


def enrich_catalog(db, key, model, max_requests, eligible_sources):
    """Batch public listings, retry transient errors, and count all request
    attempts. ``key`` keeps its historical meaning: an explicit key string
    pins every classify() call to that one key (no rotation, unchanged
    behavior for existing callers); a falsy key makes classify() draw from
    the shared Gemini key pool (see gemini_keys.default_pool()), so
    ``max_requests`` remains a single TOTAL request budget across however
    many keys are configured, not a per-key cap — each underlying HTTP
    attempt consumed by key rotation inside one classify() call is counted
    against that same budget below."""
    if max_requests == 0:
        return 0, 0
    rows = db.execute("""
        SELECT e.*, g.fingerprint, g.model
        FROM events e LEFT JOIN event_enrichment g USING (event_id)
        WHERE e.status = 'scheduled'
        ORDER BY e.start_date, e.start_time, e.event_id
    """).fetchall()
    pending = []
    urls_seen = {}
    requests = 0
    saved = 0
    for row in rows:
        event = dict(row)
        signature = fingerprint(event)
        if signature == event["fingerprint"] and model == event["model"]:
            continue
        if (not missing_place(event["venue_name"]) and not missing_place(event["street_address"])
                and event["setting"] and event["attendance_mode"]
                and event["event_type"] and event["event_type"] not in GENERAL_TYPES):
            continue
        urls = {
            ref["source_url"] for ref in db.execute("""
                SELECT source_name, source_url FROM event_sources WHERE event_id = ? AND active = 1
            """, (event["event_id"],))
            if ref["source_name"] in eligible_sources and publisher_host(ref["source_url"]) in PUBLISHER_HOSTS
        }
        if urls:
            pending.append((event, signature, sorted(urls)))
        if max_requests is not None and len(pending) == max_requests * 5:
            break

    for offset in range(0, len(pending), 5):
        if max_requests is not None and requests >= max_requests:
            break
        batch = pending[offset:offset + 5]
        for event, _, urls in batch:
            for url in urls:
                if url not in urls_seen:
                    urls_seen[url] = fetch_publisher_detail(url)[0]
            limit = DETAIL_TEXT_LIMIT // len(urls)
            event["detail_text"] = "\n\n".join(urls_seen[url][:limit] for url in urls if urls_seen[url])
        events = [event for event, _, _ in batch]
        failures = 0
        while True:
            # When sharing the pool (no explicit key), count every
            # underlying HTTP attempt this classify() call makes
            # (including ones consumed by key rotation) against the total
            # request budget, not just one per classify() call.
            pool = None if key else gemini_keys.default_pool()
            before = pool.total_calls if pool else 0
            try:
                labels = classify(events, model, key, retry=False)
            except (OSError, ValueError, KeyError, IndexError, TypeError,
                     gemini_keys.NoKeyAvailable) as exc:
                requests += max((pool.total_calls - before) if pool else 1, 1)
                reason = f"HTTP {exc.code}" if isinstance(exc, HTTPError) else type(exc).__name__
                if isinstance(exc, HTTPError):
                    if exc.code == 503:
                        retry_delays = EXTENDED_RETRY_DELAYS
                    elif exc.code in TEMPORARY_HTTP_ERRORS:
                        retry_delays = HTTP_RETRY_DELAYS
                    else:
                        retry_delays = ()
                elif isinstance(exc, (TimeoutError, ConnectionError, URLError)):
                    retry_delays = EXTENDED_RETRY_DELAYS
                else:
                    retry_delays = ()
                budget_remaining = max_requests is None or requests < max_requests
                if failures >= len(retry_delays) or not budget_remaining:
                    print(f"Gemini enrichment stopped ({reason}); publisher data remains available.", file=sys.stderr)
                    return requests, saved
                delay = retry_delays[failures]
                failures += 1
                print(f"Gemini {reason}; retrying batch in {delay}s "
                      f"(attempt {failures + 1}/{len(retry_delays) + 1}).", file=sys.stderr)
                sleep(delay)
                continue
            requests += max((pool.total_calls - before) if pool else 1, 1)
            break
        with db:
            db.executemany("""
                INSERT INTO event_enrichment VALUES (?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET fingerprint=excluded.fingerprint,
                    model=excluded.model, metadata_json=excluded.metadata_json
            """, [
                (event["event_id"], signature, model,
                 json.dumps(accepted_metadata(event, labels[event["event_id"]])))
                for event, signature, _ in batch
            ])
        saved += len(batch)
    return requests, saved
