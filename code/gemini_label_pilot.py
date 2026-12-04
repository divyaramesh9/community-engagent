"""Compare catalog and proposed locations from public event listings."""
import argparse
import csv
from pathlib import Path
import random
import re
import sqlite3
import sys
from collections import Counter
from urllib.error import HTTPError, URLError

from gemini_client import (
    DEFAULT_MODEL, DETAIL_TEXT_LIMIT, EXTRACTION_FIELDS, FIELDS, LABEL_VALUES,
    TEMPORARY_HTTP_ERRORS, classify, fetch_publisher_detail, list_models, review_fields,
)
from gemini_keys import discover_keys, load_env_file


def sample_events(database, limit, title=None, seed=42, excluded_titles=()):
    uri = database.resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(row) for row in db.execute("""
            SELECT e.event_id, e.title, e.description, e.organizer, e.venue_name,
                   e.start_date, e.start_time, e.end_time,
                   e.location_text, e.street_address, e.borough, e.attendance_mode, e.setting, e.event_type,
                   (SELECT GROUP_CONCAT(s.source_url, char(10)) FROM event_sources s
                    WHERE s.event_id=e.event_id) AS source_urls,
                   (SELECT MIN(s.source_name) FROM event_sources s
                    WHERE s.event_id=e.event_id) AS publisher
            FROM events e
            WHERE e.status='scheduled' AND (? IS NULL OR e.title = ? COLLATE NOCASE)
            ORDER BY e.event_id
        """, (title, title))]
    random.Random(seed).shuffle(rows)
    seen = set()
    first_by_publisher = {}
    remaining = []
    # Prefer examples with missing fields while covering different publishers.
    rows.sort(key=lambda row: bool(row["venue_name"]) + bool(row["street_address"]))
    seen_titles = set(excluded_titles)
    for row in rows:
        normalized_title = row["title"].strip().casefold()
        if normalized_title in seen_titles:
            continue
        seen_titles.add(normalized_title)
        key = tuple((row[field] or "").casefold().strip() for field in FIELDS)
        if key in seen:
            continue
        seen.add(key)
        publisher = row["publisher"]
        if publisher not in first_by_publisher:
            first_by_publisher[publisher] = row
        else:
            remaining.append(row)
    return (list(first_by_publisher.values()) + remaining)[:limit]


def online_only(event):
    mode = (event.get("attendance_mode") or "").strip().casefold()
    if mode in {"online", "virtual", "remote"}:
        return True
    title = event.get("title") or ""
    if mode == "hybrid" or re.search(r"\bhybrid\b", title, re.IGNORECASE):
        return False
    if not (event.get("street_address") or event.get("venue_name")) and any(
        re.fullmatch(
            r"https?://(?:[\w-]+\.)*(?:webex\.com|zoom\.us|zoom\.gov|"
            r"meet\.google\.com|teams\.microsoft\.com)/\S+",
            (event.get(field) or "").strip(), re.IGNORECASE,
        )
        for field in ("description", "location_text")
    ):
        return True
    if mode:
        return False
    return bool(re.search(r"\[\s*(?:virtual|online)\s*\]\s*$",
                          title, re.IGNORECASE))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/events.sqlite"))
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--seed", type=int, default=42, help="change the reproducible sample")
    parser.add_argument("--title", help="only sample an exact event title")
    parser.add_argument("--exclude-csv", type=Path, action="append", default=[],
                        help="skip event titles from a previous pilot CSV; may be repeated")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--list-models", action="store_true", help="list models your key can use")
    parser.add_argument("--output", type=Path, default=Path("gemini_label_review.csv"))
    parser.add_argument("--sample-only", action="store_true", help="write listings for blind manual review")
    parser.add_argument("--catalog-only", action="store_true", help="skip public listing page fetches")
    parser.add_argument("--local-only", action="store_true", help="fetch listing pages and apply local rules without Gemini")
    args = parser.parse_args()
    if not 1 <= args.limit <= 100 or not re.fullmatch(r"[a-zA-Z0-9._-]+", args.model):
        parser.error("use a limit from 1 to 100 and a bare model name")
    keys = discover_keys()
    if not args.sample_only and not args.local_only and not keys:
        parser.error("set GEMINI_API_KEY, GEMINI_API_KEY_<n>, or GEMINI_API_KEYS first, "
                     "or use --local-only or --sample-only")
    key = keys[0] if keys else None
    if args.list_models:
        if not keys:
            parser.error("set GEMINI_API_KEY, GEMINI_API_KEY_<n>, or GEMINI_API_KEYS to list models")
        try:
            list_models(key)
        except HTTPError as error:
            parser.exit(1, f"Gemini model listing returned HTTP {error.code}.\n")
        except (URLError, TimeoutError, OSError, ValueError):
            parser.exit(1, "Could not read the Gemini model list.\n")
        return
    if not args.db.is_file():
        parser.error(f"event database not found: {args.db}")
    if args.output.exists():
        parser.error(f"output exists: {args.output}. Choose a new --output filename.")
    try:
        excluded_titles = set()
        for path in args.exclude_csv:
            with path.open(encoding="utf-8-sig", newline="") as previous:
                reader = csv.DictReader(previous)
                if "title" not in (reader.fieldnames or []):
                    parser.error(f"no title column in {path}")
                excluded_titles.update(row["title"].strip().casefold() for row in reader)
        events = sample_events(args.db, args.limit, args.title, args.seed, excluded_titles)
        if not events:
            parser.error("no scheduled events in the database")
        columns = ["event_id", "title", "source_url", "old_venue_name", "old_street_address"]
        if not args.sample_only:
            columns += ["new_venue_name", "new_street_address", "combined_location"]
            columns += [column for field in LABEL_VALUES
                        for column in (f"old_{field}", f"gemini_{field}")]
        detail_cache = {}
        fetch_counts = Counter()
        use_gemini = not args.sample_only and not args.local_only
        blank_labels = dict.fromkeys(EXTRACTION_FIELDS, "")
        with args.output.open("x", newline="", encoding="utf-8") as output:
            writer = csv.DictWriter(output, fieldnames=columns)
            writer.writeheader()
            for index in range(0, len(events), 5):
                batch = events[index:index+5]
                if not args.sample_only and not args.catalog_only:
                    for event in batch:
                        pages = []
                        for url in dict.fromkeys((event["source_urls"] or "").splitlines()):
                            if url not in detail_cache:
                                detail_cache[url] = fetch_publisher_detail(url)
                                fetch_counts[detail_cache[url][1]] += 1
                            page, _ = detail_cache[url]
                            if page:
                                pages.append(page)
                        if pages:
                            page_limit = DETAIL_TEXT_LIMIT // len(pages)
                            event["detail_text"] = "\n\n".join(page[:page_limit] for page in pages)
                labels = {}
                if use_gemini:
                    try:
                        # None: draw from the shared key pool so this pilot
                        # run benefits from rotation when multiple keys are
                        # configured, instead of pinning to the first one.
                        labels = classify(batch, args.model, None)
                    except HTTPError as error:
                        if error.code not in TEMPORARY_HTTP_ERRORS:
                            raise
                        use_gemini = False
                        print(f"Gemini HTTP {error.code} after 3 attempts. Using local "
                              "rules only for this and remaining batches.", file=sys.stderr)
                for event in batch:
                    row = dict(event_id=event["event_id"], title=event["title"],
                               source_url=(event["source_urls"] or "").partition("\n")[0],
                               old_venue_name=event["venue_name"], old_street_address=event["street_address"])
                    if not args.sample_only:
                        label = labels.get(event["event_id"])
                        review = review_fields(event, label if label is not None else blank_labels)
                        for field in LABEL_VALUES:
                            row[f"old_{field}"] = event[field]
                            row[f"gemini_{field}"] = label[field] if label is not None else ""
                        venue = event["venue_name"]
                        if review["venue_passed_text_checks"]:
                            venue = review["gemini_venue_name"]
                        elif not venue and review["inferred_venue_quotes_found"]:
                            venue = review["gemini_inferred_venue_name"]
                        row.update(new_venue_name=venue,
                                   new_street_address=review["street_address_for_review"] or event["street_address"],
                                   combined_location=review["combined_location_for_review"])
                        if online_only(event):
                            row.update(new_venue_name="Online", new_street_address=None,
                                       combined_location="Online")
                    # Escape spreadsheet formulas from public text.
                    writer.writerow({
                        name: "'" + value if isinstance(value, str) and
                        value.lstrip().startswith(("=", "+", "-", "@")) else value
                        for name, value in row.items()
                    })
                output.flush()
        if fetch_counts:
            print("Publisher page fetches: " + ", ".join(
                f"{status}={count}" for status, count in sorted(fetch_counts.items())
            ), file=sys.stderr)
    except HTTPError as error:
        hint = ""
        if error.code == 404:
            hint = " Run with --list-models, then pass an available model using --model."
        parser.exit(1, f"Gemini returned HTTP {error.code} for {args.model}.{hint} "
                       f"Any completed batches are in {args.output}.\n")
    except (URLError, TimeoutError, OSError, ValueError, KeyError, IndexError, TypeError, sqlite3.Error) as error:
        parser.exit(1, f"Pilot stopped ({type(error).__name__}). Check your inputs and any output written to {args.output}.\n")
    print(f"Wrote {len(events)} public listings to {args.output}")


if __name__ == "__main__":
    load_env_file(Path(__file__).resolve().parents[1] / ".env")
    main()
