"""Score the app's ranker on a fixed catalog without live provider calls."""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import date
from functools import partial
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "code"))

import tools
from server import build_agent

CASES = (
    ("park-stewardship", "park cleanups and habitat restoration and conservation volunteering",
     {"setting": "outdoor"}, ("restoration", "clean up", "beautify", "revitalize")),
    ("council-participation", "city council meetings and public hearings",
     {"boroughs": ["Manhattan"]}, ("city council stated meeting", "committee on", "public hearing")),
    ("online-browse", "civic and community events", {"attendance_mode": "online"}, ()),
    ("online-workshops", "workshops", {"attendance_mode": "online"}, ("workshop",)),
    ("brooklyn-basketball", "basketball", {"boroughs": ["Brooklyn"]}, ("basketball",)),
    ("irrelevant-query", "repair a lunar spacecraft", {}, ()),
)


def score(case, search, limit):
    case_id, query, filters, title_signals = case
    found = search.search_events(query, filters=filters, limit=limit)["events"]
    checks = []
    if case_id == "irrelevant-query":
        if found:
            checks.append("expected an empty result list")
    elif not found:
        checks.append("expected at least one result")
    if title_signals and not any(
        signal in card["title"].casefold() for card in found for signal in title_signals
    ):
        checks.append("no expected title signal in the returned results")
    for card in found:
        for row in card.get("occurrences") or [card]:
            for name, value in filters.items():
                if name == "attendance_mode":
                    actual = row.get("resolved_attendance_mode") or row.get("attendance_mode")
                    matches = actual in {value, "hybrid"}
                elif name == "boroughs":
                    matches = row.get("borough") in value
                else:
                    matches = row.get(name) == value
                if not matches:
                    checks.append(f"event {row['event_id']} violates {name}={value}")
    return {"id": case_id, "query": query, "filters": filters, "passed": not checks,
            "failures": checks, "top_results": [
                {"event_id": card["event_id"], "title": card["title"]} for card in found]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=REPO / "data/events.sqlite")
    parser.add_argument("--as-of", type=date.fromisoformat, default=date(2026, 12, 11))
    parser.add_argument("--ranker", choices=["auto", "lexical", "rerank"], default="auto")
    parser.add_argument("--limit", type=int, choices=range(1, 9), default=8)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if not args.db.is_file():
        parser.error(f"catalog missing: {args.db}")
    try:
        with TemporaryDirectory() as tmp:
            agent, ranker = build_agent(
                user_db=Path(tmp) / "users.sqlite", db=args.db, verify=False,
                interpreter=lambda _: None, include_event_weather=False,
                ranker_mode=args.ranker,
            )
            if "fallback" in ranker:
                parser.error("requested ranker is unavailable; install models or use --ranker lexical")
            # Use the same tool and ranker as the application with a fixed catalog date.
            with patch.object(tools, "search_events", partial(tools.search_events, today=args.as_of)):
                cases = [score(case, agent.search_tools, args.limit) for case in CASES]
    except ModuleNotFoundError as error:
        parser.error(f"{error}; install the project requirements for this ranker")
    with args.db.open("rb") as catalog:
        digest = hashlib.file_digest(catalog, "sha256").hexdigest()
    summary = {"ranker": ranker, "catalog_sha256": digest, "as_of": args.as_of.isoformat(),
               "limit": args.limit, "passes": sum(case["passed"] for case in cases), "cases": cases}
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"Retrieval: {summary['passes']}/{len(cases)} passed ({ranker}, as of {args.as_of})")
    for case in cases:
        print(f"  {'PASS' if case['passed'] else 'FAIL'} {case['id']}")
        for failure in case["failures"]:
            print(f"    {failure}")
    return 0 if summary["passes"] == len(cases) else 1


if __name__ == "__main__":
    raise SystemExit(main())
