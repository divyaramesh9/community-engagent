"""Retrieve eligible civic events from data/events.sqlite.

Pass confirmed requirements in EventFilters and pass topical interests as
query text. Weekdays use Python's convention (Monday=0, Sunday=6). Dates
filter the event's local start date, with both bounds inclusive.
"""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing, ExitStack
import day_times
from dataclasses import dataclass, field
from datetime import date, datetime, time
from html import unescape
import json
from math import isfinite
from pathlib import Path
import re
import sqlite3
import time as time_module
from typing import Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from conversation_terms import AVAILABILITY_FILTERS
from user_db import UserStore
from event_metadata import GENERAL_TYPES, fingerprint, missing_place


_source_dir = Path(__file__).resolve().parent
DB_PATH = (_source_dir.parent if _source_dir.name == "code" else _source_dir) / "data" / "events.sqlite"
NY = ZoneInfo("America/New_York")
STOP_WORDS = set("a an and about at by for i in is me of on or the to want with".split())
BROWSE_ALL_QUERY = "civic and community events"


class ProviderError(RuntimeError):
    """Safe error category. Never retain a request URL or response body."""
    def __init__(self, code):
        self.code = code if code in {"missing_key", "rate_limit_or_quota", "access_denied", "timeout"} else "service_failure"
        super().__init__(self.code)


class NoRoute(Exception):
    """The provider successfully determined that no route exists."""


@dataclass(frozen=True)
class EventFilters:
    date_from: date | None = None
    date_to: date | None = None
    weekdays: tuple[int, ...] = ()
    start_time_from: time | None = None
    start_time_to: time | None = None
    boroughs: tuple[str, ...] = ()
    location: str | None = None
    attendance_mode: str | None = None  # online, in_person, or hybrid
    setting: str | None = None  # indoor or outdoor
    max_travel_minutes: float | None = None
    avoid_calendar_conflicts: bool = False
    max_precipitation_probability: float | None = None  # percentage, 0–100
    include_unknown_setting: bool = False
    day_times: tuple = ()


class VerificationDeadline(Exception):
    """The search ran out of time for external verification."""


@dataclass
class SearchResult:
    events: list[dict]
    unverified_counts: dict[str, int] = field(default_factory=dict)
    eligible_count: int = 0
    provider_errors: list[dict] = field(default_factory=list)
    no_route_count: int = 0
    provider_skipped_counts: dict[str, int] = field(default_factory=dict)
    provider_elapsed_ms: dict[str, float] = field(default_factory=dict)
    publisher_verification_ms: float = 0.0
    verification_incomplete: bool = False


# Curated civic-domain synonym groups. Each group's phrases canonicalize to a
# single tokensafe key before lexical scoring, so a query for one wording
# ("public hearing") still matches liststhat use another ("town hall").
# The groups are deliberately tight: they merge wording variants of the same
# kind of civic activity, not distinct activities. Canonicalization applies to
# query and document text alike, so it only affects scoring, never eligibility.
TOPIC_SYNONYM_GROUPS = {
    "hearing": [
        "public hearing", "public hearings", "political hearing",
        "political hearings", "community hearing", "community hearings",
        "town hall", "town halls", "townhall", "townhalls",
        "hearing", "hearings",
    ],
    "cleanup": [
        "clean up", "clean ups", "clean-up", "clean-ups",
        "cleanup", "cleanups", "litter removal", "trash pickup",
    ],
    "volunteer": [
        "volunteering", "volunteers", "volunteer shift", "volunteer shifts",
        "volunteer opportunity", "volunteer opportunities", "volunteer",
    ],
    "protest": [
        "demonstration", "demonstrations", "rally", "rallies",
        "march", "marches", "protest", "protests",
    ],
    "foodassist": [
        "food pantry", "food pantries", "food bank", "food banks",
        "soup kitchen", "soup kitchens", "food distribution",
        "meal distribution", "free food", "free meals", "food assistance",
        "mutual aid",
    ],
    "workshop": [
        "workshops", "workshop", "trainings", "training session",
        "training sessions", "training",
    ],
    "voterreg": [
        "voter registration", "register to vote", "voter drive",
        "voter drives", "registration drive", "registration drives",
    ],
    "communitygarden": [
        "community garden", "community gardens", "gardening",
    ],
    "seniors": [
        "older adults", "senior citizens", "seniors", "elderly",
    ],
    "housing": [
        "tenant rights", "tenants rights", "tenant organizing",
        "rent stabilization", "housing",
    ],
    "meeting": [
        "community board meeting", "community board meetings",
        "board meeting", "board meetings", "meetings", "meeting",
    ],
    "politics": [
        "political", "politics", "civic engagement", "government",
        "city council", "election", "elections", "campaign", "campaigning",
    ],
}


def _synonym_regex():
    pairs = []
    for canonical, variants in TOPIC_SYNONYM_GROUPS.items():
        for variant in variants:
            pairs.append((variant, canonical))
    # Longest phrases first so multiword variants win over their substrings.
    pairs.sort(key=lambda pair: -len(pair[0]))
    pattern = "|".join(re.escape(variant) for variant, _canonical in pairs)
    lookup = dict(pairs)
    return re.compile(rf"\b(?:{pattern})\b"), lookup


_SYNONYM_PATTERN, _SYNONYM_LOOKUP = _synonym_regex()


def canonicalize_topic_text(value):
    """Replace synonym phrases with canonical tokens for lexical scoring."""
    text = " ".join(words(value))
    if not text:
        return text

    def replace(match):
        return _SYNONYM_LOOKUP[match.group(0)]

    previous = None
    while previous != text:
        previous = text
        text = _SYNONYM_PATTERN.sub(replace, text)
    return text


def _singular(word):
    """Fold simple English plurals so "parks" scores against "Park" (applied to queries and events alike)."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("sses", "xes", "ches", "shes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def topic_words(value):
    """Tokenize text for topical scoring with synonym canonicalization."""
    return [_singular(word) for word in re.findall(r"[^\W_]+", canonicalize_topic_text(value))]


# These words describe the act of searching or the listings in general.
# Keep them in document text and in the full text sent to the embedding model.
KEYWORD_FRAMING_WORDS = {
    "activity", "any", "as", "event", "find", "including", "involving",
    "listing", "option", "opportunity", "related", "relating", "show",
    "some", "such", "thing", "what", "which",
}


ANIMAL_TOPIC = re.compile(r"\b(?:animals?|pets?|wildlife|horses?|equine|cats?|dogs?)\b", re.I)
HOUSING_OUTREACH = re.compile(r"\b(?:unhoused|homeless(?:ness)?)\b", re.I)


def keyword_query_terms(query):
    """Use topic terms as keyword evidence, excluding search framing words."""
    return set(topic_words(query)) - STOP_WORDS - KEYWORD_FRAMING_WORDS


def keyword_query_groups(query):
    """Keep related words together and split coordinated alternatives."""
    groups = []
    for part in re.split(r"[,;/]|\b(?:and|or|including|such as)\b", query, flags=re.I):
        group = tuple(dict.fromkeys(
            term for term in topic_words(part)
            if term not in STOP_WORDS and term not in KEYWORD_FRAMING_WORDS
        ))
        if group:
            groups.append(group)
    return groups


def keyword_evidence(groups, tokens):
    """Score complete short phrases or corroborating words in longer phrases."""
    vocabulary = set(tokens)
    best = 0.0
    for group in groups:
        hits = vocabulary.intersection(group)
        if len(hits) < min(2, len(group)):
            continue
        strength = len(hits) / len(group)
        if len(group) > 1:
            # Reward proximity without requiring exact wording or word order.
            width = len(group) + 2
            if any(len(hits.intersection(tokens[i:i + width])) == len(hits)
                   for i, token in enumerate(tokens) if token in hits):
                strength += 0.5
        best = max(best, strength)
    return best


def words(value):
    return re.findall(r"[^\W_]+", unescape(value or "").casefold())


def phrase(value):
    return " ".join(words(value))


def catalog_title_match(db, text, *, exact=False):
    """Find a whole catalog title; partial references must be distinctive."""
    normalized = phrase(text)
    if not normalized:
        return None
    best = None
    for (title,) in db.execute("SELECT DISTINCT title FROM events"):
        candidate = phrase(title)
        if normalized == candidate:
            return candidate
        if (not exact and len(candidate.split()) >= 3
                and contains_phrase(normalized, candidate)
                and (best is None or len(candidate) > len(best))):
            best = candidate
    return best


def contains_phrase(text, value):
    return bool(value) and f" {value} " in f" {text} "


def borough_name(value):
    return phrase(value).removeprefix("the ")


def event_mode(event):
    explicit = phrase(event.get("attendance_mode"))
    if explicit == "hybrid":
        return "hybrid"
    if explicit in {"online", "virtual", "remote"}:
        return "online"
    standalone_virtual_link = any(
        re.fullmatch(
            r"https?://(?:[\w-]+\.)*(?:webex\.com|zoom\.us|zoom\.gov|"
            r"meet\.google\.com|teams\.microsoft\.com)/\S+",
            unescape(event.get(field) or "").strip(), re.IGNORECASE,
        )
        for field in ("description", "location_text")
    )
    if standalone_virtual_link and not (
        event.get("street_address") or event.get("venue_name")
        or re.search(r"\bhybrid\b", phrase(event.get("title")))
    ):
        return "online"
    if explicit in {"in person", "onsite", "on site"}:
        return "in_person"

    if re.search(r"\[\s*(?:virtual|online)\s*\]\s*$", event.get("title") or "", re.I):
        return "online"
    text = phrase(f"{event.get('title') or ''} {event.get('description') or ''}")
    if re.search(r"\bhybrid (?:meeting|event|session)\b|\b(?:in person and (?:online|virtually)|"
                 r"(?:virtually|online) and in person)\b", text):
        return "hybrid"
    venue = phrase(event.get("venue_name"))
    location = phrase(event.get("location_text"))
    if any(re.match(r"^(?:virtual|online|zoom|webinar)\b", value)
           for value in (venue, location)) or re.search(
        r"\b(?:held|takes place|join us|meet) (?:on zoom|online|virtually)\b|"
        r"^(?:virtual|online) (?:meeting|event|workshop|training|orientation|volunteer)",
        text,
    ):
        return "online"
    if re.search(r"\b(?:zoom|webinar|virtual(?:ly)?|online (?:attendance|option|meeting|event|session)|join online)\b",
                 f"{venue} {location} {text}"):
        return None
    if (event.get("street_address")
            or (venue not in {"", "tbd", "tba", "to be announced", "to be determined", "nyc",
                              "new york city", "brooklyn", "queens", "bronx", "the bronx",
                              "manhattan", "staten island"}
                and not contains_phrase(venue, "town hall"))
            or re.search(r"\b\d+ [\w ]+ (?:street|st|avenue|ave|road|rd|boulevard|blvd|drive|dr|place|pl)\b", location)
            or re.search(
                r"\b(?:library|(?:community|recreation|senior) (?:center|centre)|"
                r"(?:city|borough) hall|church|school|auditorium|museum|plaza|park|"
                r"beach|community garden|trail|greenway)\b", location
            )
            or re.search(r"\bin person (?:only|meeting|event)\b", text)):
        return "in_person"
    return None


def event_setting(event):
    mode = event.get("resolved_attendance_mode") or event_mode(event)
    if mode == "online":
        return None
    explicit = phrase(event.get("setting"))
    if explicit in {"indoor", "indoors"}:
        return "indoor"
    if explicit in {"outdoor", "outdoors"}:
        return "outdoor"
    text = phrase(f"{event['title']} {event['description'] or ''}")
    indoor = bool(re.search(r"\bindoors?\b", text))
    outdoor = bool(re.search(r"\boutdoors?\b", text))
    if indoor != outdoor:
        return "indoor" if indoor else "outdoor"
    if indoor or outdoor:
        return None
    place = phrase(f"{event.get('venue_name') or ''} {event.get('location_text') or ''}")
    activity = phrase(f"{event['title']} {event.get('event_type') or ''}")
    if (
        re.search(r"\b(?:hearing|town hall|workshop|meeting)\b", activity)
        and re.search(r"\b(?:library|(?:city|borough) hall|community cent(?:er|re))\b", place)
        and not re.search(r"\b(?:outdoors?|park|plaza|courtyard|garden|lawn|patio|outside)\b", f"{place} {text}")
        and mode == "in_person"
    ):
        return "indoor"
    return None


def event_interval(event):
    if not event["start_time"] or not event["end_time"]:
        return None
    try:
        zone = ZoneInfo(event["timezone"])
        start = datetime.fromisoformat(f"{event['start_date']}T{event['start_time']}")
        end_day = event["end_date"] or event["start_date"]
        end = datetime.fromisoformat(f"{end_day}T{event['end_time']}")
    except (ValueError, ZoneInfoNotFoundError):
        return None
    start = start.replace(tzinfo=zone) if start.tzinfo is None else start
    end = end.replace(tzinfo=zone) if end.tzinfo is None else end
    if end.timestamp() > start.timestamp():
        return start, end
    return None


def static_fields_match(event, filters, unknown):
    if filters.boroughs:
        borough = borough_name(event["borough"])
        if borough not in {"bronx", "brooklyn", "manhattan", "queens", "staten island"}:
            if (borough not in {"virtual", "online"}
                    and event.get("resolved_attendance_mode") != "online"):
                unknown["borough"] += 1
            return False
        if borough not in {borough_name(value) for value in filters.boroughs}:
            return False

    if filters.location:
        target = phrase(filters.location)
        places = [phrase(event.get(key)) for key in
                  ("location_text", "venue_name", "street_address", "borough")]
        if not any(contains_phrase(place, target) for place in places):
            if not any(places):
                unknown["location"] += 1
            return False

    if filters.attendance_mode:
        mode = event["resolved_attendance_mode"]
        if mode is None:
            unknown["attendance_mode"] += 1
            return False
        # A hybrid event supports either attendance option.
        if mode != filters.attendance_mode and mode != "hybrid":
            return False

    if filters.setting:
        setting = event["setting"]
        if setting is not None and setting != filters.setting:
            return False
    return True


def rank_score(groups, event):
    return (2 * keyword_evidence(groups, topic_words(event["title"]))
            + keyword_evidence(groups, topic_words(event["description"])))


class LexicalRanker:
    """Offline fallback ranker used when the ONNX models are absent."""

    def __call__(self, query, events, limit):
        return self.rank_candidates(query, events, min(limit, 8))

    def rank_candidates(self, query, events, limit):
        if not events or not limit:
            return []
        if not query.strip():
            return [dict(event, score=0.0) for event in events[:limit]]
        groups = keyword_query_groups(query)
        scored = [dict(event, score=rank_score(groups, event))
                  for event in events]
        return [event for event in sorted(scored, key=lambda item: -item["score"])
                if event["score"] > 0][:limit]


def split_topic_list(query, *, maximum=8):
    """Split a multi-topic query into separate topic phrases, or [].

    Comma- and "or"-separated topic lists are OR conditions: "events related
    to food, housing, politics" means events about ANY of those topics, not
    all of them at once. "and" is never split — it too often appears inside
    a single topic phrase ("macaroni and cheese", "parks and recreation"),
    and a blended single-topic interpretation is the safer semantic. Returns
    [] when the query is not a recognizable topic list, so callers keep the
    ordinary single-query path.
    """
    text = " ".join(words(query))
    if not text or len(text) > 320:
        return []
    pieces = []
    for comma_part in re.split(r"\s*,\s*", query.strip()):
        comma_part = comma_part.strip()
        if not comma_part:
            return []
        or_parts = re.split(r"\s+(?:or|and/or)\s+", comma_part, flags=re.I)
        pieces.extend(part.strip() for part in or_parts)
    if len(pieces) < 2 or len(pieces) > maximum:
        return []
    topics = []
    for piece in pieces:
        # Drop framing the user or interpreter may put around the first topic,
        # so each piece is just its topical phrase.
        piece = re.sub(
            r"^(?:events?|opportunities|activities)?\s*"
            r"(?:related to|relating to|about|on|for|involving)\s+",
            "", piece.strip(), flags=re.I).strip() or piece.strip()
        normalized = " ".join(words(piece))
        # Each piece must carry topical content, not only stop words.
        if not normalized or not (set(normalized.split()) - STOP_WORDS):
            return []
        topics.append(piece)
    return topics if len(topics) == len(set(" ".join(words(t)) for t in topics)) else []


def merge_topic_rankings(per_topic, limit):
    """Reciprocal-rank-fuse one ranked list per topic into OR-union order.

    Each topic's ranking already excludes irrelevant events (zero lexical
    score or below the neural relevance floor), so the union of the per-topic
    lists is exactly the OR semantics. Events relevant to several topics fuse
    higher, but every topic contributes its strongest matches near the top.
    """
    fused = {}
    best_rank = {}
    for ranking in per_topic:
        for position, event in enumerate(ranking):
            key = event["event_id"]
            fused.setdefault(key, [0.0, event])
            fused[key][0] += 1.0 / (60 + position + 1)
            best_rank[key] = min(best_rank.get(key, position), position)
    ordered = sorted(fused.items(),
                     key=lambda pair: (-pair[1][0], best_rank[pair[0]], pair[0]))
    # The fused value becomes the score, so later re-sorting keeps the fused order
    # instead of comparing raw scores from different topics.
    return [dict(event, score=score) for _key, (score, event) in ordered[:limit]]


# A saved flexible borough reaches the search as a trailing " in <Borough>" on the
# query (see Agent._effective). It is lifted off the ranking text and applied as a
# boost instead, so it neither sticks to the last topic of a list nor depends on
# the borough being spelled out in an event's description.
_SOFT_BOROUGH = re.compile(r"\s+in\s+(the bronx|bronx|brooklyn|manhattan|queens|staten island)\s*$", re.I)
_BOROUGH_NAMES = {"the bronx": "Bronx", "bronx": "Bronx", "brooklyn": "Brooklyn", "manhattan": "Manhattan",
                  "queens": "Queens", "staten island": "Staten Island"}
# Boosts are a share of the spread of relevance scores in this search, so they mean
# the same for every ranker and never lift an irrelevant event into the results.
SOFT_BOROUGH_BOOST = 0.35
SOFT_AVAILABILITY_BOOST = 0.20
SOFT_ATTENDANCE_BOOST = 0.20
SOFT_SETTING_BOOST = 0.20
SOFT_TRAVEL_BOOST = 0.20
LIKED_ORGANIZER_BOOST = 0.2
LIKED_TYPE_BOOST = 0.1


def event_signature(title, organizer):
    """One event across all its dates: the same title and host (matches the page's grouping)."""
    norm = lambda value: " ".join(re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).split())
    return norm(title), norm(organizer)


def soft_borough_of(query, filters):
    """(ranking text, preferred borough or None) for a query."""
    match = _SOFT_BOROUGH.search(query or "")
    if not match or filters.boroughs:
        return query, None
    return query[:match.start()], _BOROUGH_NAMES[match.group(1).casefold()]


def online_ranking_query(query):
    """Remove access logistics that the online attendance filter already handles."""
    original = phrase(query)
    query = re.sub(
        r"\s+(?:(?:that )?(?:i|we) can (?:join|attend|do) )?"
        r"(?:from home|remotely|virtually)[.!?]*$",
        "", query.strip(), flags=re.I,
    )
    if re.fullmatch(
        r"(?:any |all )?(?:online|virtual|remote)(?: (?:civic and community )?"
        r"(?:events?|activit(?:y|ies)|opportunit(?:y|ies)|options?))?|"
        r"(?:any )?(?:events|activities|opportunities|options) (?:online|virtual|remote)|"
        r"anything(?: i can (?:join|do|attend))? (?:online|virtual|remote|from home|remotely|virtually)|"
        r"what can i (?:join|do|attend) (?:without leaving home|from home|online|remotely|virtually)",
        original,
    ):
        return BROWSE_ALL_QUERY
    volunteer_format = re.fullmatch(
        r"(?:online|remote|virtual)\s+(volunteer\w*(?:\s+\w+)*)", query, re.I
    )
    if volunteer_format and broad_volunteer_query(volunteer_format[1], EventFilters()):
        return volunteer_format[1]
    return query


def broad_volunteer_query(query, filters):
    """Use the catalog category only when the entire topic is generic."""
    topic = phrase(query)
    for borough in filters.boroughs:
        topic = topic.removesuffix(" in " + phrase(borough))
    return bool(re.fullmatch(
        r"(?:(?:any|all|local) )?(?:volunteer(?:ing|s)?"
        r"(?: (?:events?|opportunit(?:y|ies)|shifts?|work|activities|projects?|options))?"
        r"|opportunities to volunteer|ways to volunteer)", topic
    ))


def _validate_search_inputs(filters, limit):
    """Validate semantic constraints before any database or provider work."""
    if filters.attendance_mode not in {None, "online", "in_person", "hybrid"}:
        raise ValueError("attendance_mode must be online, in_person, or hybrid")
    if filters.setting not in {None, "indoor", "outdoor"}:
        raise ValueError("setting must be indoor or outdoor")
    if type(filters.include_unknown_setting) is not bool:
        raise ValueError("include_unknown_setting must be a boolean")
    if filters.include_unknown_setting and filters.setting is None:
        raise ValueError("include_unknown_setting requires a setting")
    if any(type(day) is not int or not 0 <= day <= 6 for day in filters.weekdays):
        raise ValueError("weekdays must use integers from 0 to 6")
    maximum = filters.max_travel_minutes
    if maximum is not None and (
        type(maximum) not in (int, float) or not isfinite(maximum) or maximum < 0
    ):
        raise ValueError("max_travel_minutes must be finite and nonnegative")
    max_precipitation = filters.max_precipitation_probability
    if max_precipitation is not None and (
        type(max_precipitation) not in (int, float) or not 0 <= max_precipitation <= 100
    ):
        raise ValueError("max_precipitation_probability must be a percentage from 0 to 100")
    day_times.validate(filters.day_times)
    if filters.start_time_from and filters.start_time_to and filters.start_time_from > filters.start_time_to:
        raise ValueError("start_time_from must be on or before start_time_to")
    if filters.date_from and filters.date_to and filters.date_from > filters.date_to:
        raise ValueError("date_from must be on or before date_to")
    if type(limit) is not int or limit < 0:
        raise ValueError("limit must be a nonnegative integer")


def search_events(
    query: str = "",
    filters: EventFilters = EventFilters(),
    *,
    db_path: Path = DB_PATH,
    user_store: UserStore | None = None,
    travel_time: Callable[[dict], float | None] | None = None,
    precipitation_probability: Callable[[dict], float | None] | None = None,
    verify_source: Callable[[dict, list], list[str]] | None = None,
    limit: int = 10,
    today: date | None = None,
    report_stage: Callable[[str], None] | None = None,
    verification_budget: float | None = None,
    check_unknown_borough: bool = True,
    ranker: Callable[[str, list[dict], int], list[dict]] | None = None,
    preferred_availability: str | None = None,
    preferred_attendance_mode: str | None = None,
    preferred_setting: str | None = None,
    preferred_travel_minutes: float | None = None,
) -> SearchResult:
    """Apply local filters, rank candidates, and verify shortlisted shifts.

    travel_time receives a candidate event and returns minutes, or None if it
    cannot be checked. Online attendance takes zero minutes. For a hybrid event,
    zero applies when the online option is selected or when no physical
    attendance requirement was supplied.

    An active requirement with unknown data excludes the candidate. Counts
    report the first unverified requirement reached for each rejected event.
    Calendar checks use only the busy intervals saved in the supplied store.
    Publisher, weather, and travel checks run in rank order until enough
    verified opportunities are found. Counts cover only candidates checked.
    Hybrid results include occurrences and occurrence_count. Use the count to
    display "N matching times" when a recommendation offers multiple slots.
    """
    def stage(name):
        if report_stage is not None:
            report_stage(name)

    stage("catalog_filters")
    _validate_search_inputs(filters, limit)
    query, soft_borough = soft_borough_of(query, filters)
    if filters.attendance_mode == "online":
        query = online_ranking_query(query)
    if phrase(query) == BROWSE_ALL_QUERY:
        query = ""
    # Browse eligible volunteer series without requiring the generic topic
    # to clear the same semantic threshold as a specific activity.
    volunteer_only = broad_volunteer_query(query, filters)
    if volunteer_only:
        query = ""
    deadline = (time_module.monotonic() + verification_budget
                if verification_budget is not None else None)
    verification_incomplete = False
    maximum = filters.max_travel_minutes
    max_precipitation = filters.max_precipitation_probability

    now = datetime.now(NY)
    today = today or now.date()
    start_date = max(filters.date_from or today, today).isoformat()
    end_date = filters.date_to.isoformat() if filters.date_to else None
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    unknown = Counter()
    failures = Counter()
    no_routes = 0
    blocked = set()
    skipped = Counter()
    provider_elapsed = Counter()
    publisher_verification_ms = 0.0

    def verify_within_budget(callback, *args):
        if deadline is None:
            return callback(*args)
        remaining = deadline - time_module.monotonic()
        if remaining <= 0:
            raise VerificationDeadline
        task = worker.submit(callback, *args)
        done, _ = wait([task], timeout=remaining)
        if not done:
            raise VerificationDeadline
        return task.result()

    def provider_check(operation, callback, event):
        if callback is None:
            return None
        if "all" in blocked or operation in blocked:
            skipped[operation] += 1
            return None
        started = time_module.monotonic()
        stage(operation)
        try:
            return verify_within_budget(callback, event)
        except ProviderError as error:
            failures[operation, error.code] += 1
            if error.code == "missing_key":
                blocked.add("all")
            elif error.code in {"access_denied", "rate_limit_or_quota", "timeout"}:
                blocked.add(operation)
            return None
        finally:
            provider_elapsed[operation] += (time_module.monotonic() - started) * 1000

    candidates = []
    unknown_setting = []
    busy_intervals = []
    if filters.avoid_calendar_conflicts and user_store is not None:
        busy_intervals = [
            (datetime.fromisoformat(entry["starts_at"]).timestamp(),
             datetime.fromisoformat(entry["ends_at"]).timestamp(),
             entry.get("event_id"))
            for entry in user_store.list_calendar_entries()
        ]

    with ExitStack() as stack:
        db = stack.enter_context(closing(sqlite3.connect(uri, uri=True)))
        if deadline is not None:
            worker = ThreadPoolExecutor(max_workers=1)
            stack.callback(worker.shutdown, wait=False, cancel_futures=True)
        db.row_factory = sqlite3.Row
        # "Not for me" hides the whole event (every date with the same title and host).
        hidden = set()
        dismissed = list(user_store.dismissal_counts()) if user_store else []
        if dismissed:
            marks = ",".join("?" * len(dismissed))
            hidden = {event_signature(row["title"], row["organizer"]) for row in db.execute(
                f"SELECT title, organizer FROM events WHERE event_id IN ({marks})", dismissed)}
        # Resolve exact titles across the catalog before applying filters,
        # so a filtered-out listing cannot be replaced by vaguely related ones.
        title_match = catalog_title_match(db, query, exact=True)
        # Attendance metadata already enforces the leading format qualifier.
        if not title_match and filters.attendance_mode == "online":
            query = re.sub(r"^(?:online|virtual|remote)\s+(?=\S)", "", query, flags=re.I)
        has_enrichment = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'event_enrichment'"
        ).fetchone()
        sql = "SELECT e.* FROM events e"
        if has_enrichment:
            sql = ("SELECT e.*, g.fingerprint, g.metadata_json FROM events e "
                   "LEFT JOIN event_enrichment g USING (event_id)")
        sql += " WHERE status = 'scheduled' AND start_date >= ?"
        parameters = [start_date]
        if end_date:
            sql += " AND start_date <= ?"
            parameters.append(end_date)
        rows = db.execute(sql, parameters).fetchall()

        published_locations = {}
        for row in rows:
            event = dict(row)
            if title_match and phrase(event["title"]) != title_match:
                continue
            signature = event.pop("fingerprint", None)
            metadata = event.pop("metadata_json", None)
            if filters.day_times and not day_times.matches(filters.day_times, event):
                continue
            if filters.weekdays and date.fromisoformat(event["start_date"]).weekday() not in filters.weekdays:
                continue
            if filters.start_time_from is not None or filters.start_time_to is not None:
                try:
                    local_time = time.fromisoformat(event["start_time"] or "").replace(tzinfo=None)
                except ValueError:
                    unknown["start_time"] += 1
                    continue
                if ((filters.start_time_from is not None and local_time < filters.start_time_from)
                        or (filters.start_time_to is not None and local_time > filters.start_time_to)):
                    continue
            mode = event_mode(event)
            setting = event_setting(event)
            if metadata and signature == fingerprint(event):
                proposed = json.loads(metadata)
                published_locations[event["event_id"]] = {
                    name: event[name] for name in ("venue_name", "street_address")
                }
                for name in ("venue_name", "street_address"):
                    if missing_place(event[name]) and proposed.get(name):
                        event[name] = proposed[name]
                if not event["venue_name"] and proposed.get("display_venue"):
                    event["display_location"] = proposed["display_venue"]
                if not event["event_type"] or event["event_type"] in GENERAL_TYPES:
                    event["event_type"] = proposed.get("event_type", event["event_type"])
                mode = proposed.get("attendance_mode") or mode or event_mode(event)
                setting = proposed.get("setting") or setting
            event["resolved_attendance_mode"] = mode
            event["setting"] = None if mode == "online" else setting
            if hidden and event_signature(event["title"], event.get("organizer")) in hidden:
                continue
            if volunteer_only and phrase(event.get("event_type")) not in {
                "volunteer shift", "volunteer", "volunteering", "volunteer event",
                "volunteer opportunity",
            }:
                continue
            if not static_fields_match(event, filters, unknown):
                continue

            if filters.avoid_calendar_conflicts:
                interval = event_interval(event)
                if user_store is None or interval is None:
                    unknown["calendar_conflict"] += 1
                    continue
                start, end = (value.timestamp() for value in interval)
                # An event already on the calendar does not conflict with itself.
                if any(busy_start < end and busy_end > start and busy_event != event["event_id"]
                       for busy_start, busy_end, busy_event in busy_intervals):
                    continue

            if verify_source is not None:
                try:
                    starts_at = datetime.fromisoformat(
                        f"{event['start_date']}T{event['start_time'] or '00:00'}"
                    )
                    if starts_at.tzinfo is None:
                        starts_at = starts_at.replace(tzinfo=ZoneInfo(event["timezone"]))
                except (ValueError, ZoneInfoNotFoundError):
                    unknown["source_status"] += 1
                    continue
                if starts_at.timestamp() <= now.timestamp():
                    continue
            if filters.setting and not filters.include_unknown_setting and event["setting"] is None:
                unknown_setting.append(event)
            else:
                candidates.append(event)

        def rank_locally(pool):
            if not limit or not pool:
                return []
            pool = sorted(pool, key=lambda event: (
                event["start_date"], event["start_time"] or "99:99", event["event_id"]
            ))
            def rank_one(text):
                eligible = pool
                if ANIMAL_TOPIC.search(text) and not HOUSING_OUTREACH.search(text):
                    eligible = [event for event in pool
                                if not HOUSING_OUTREACH.search(event.get("title") or "")
                                or ANIMAL_TOPIC.search(event.get("title") or "")]

                if ranker is not None:
                    rank_candidates = getattr(ranker, "rank_candidates", ranker)
                    return rank_candidates(text, eligible, len(eligible))
                groups = keyword_query_groups(text)
                scored = [dict(event, score=rank_score(groups, event)) for event in eligible]
                return sorted(
                    (event for event in scored if not text.strip() or event["score"] > 0),
                    key=lambda event: -event["score"],
                )

            if title_match:
                return [dict(event, score=1.0) for event in pool]
            topics = split_topic_list(query)
            if len(topics) > 1:
                # A comma/"or" topic list is an OR condition: rank each topic
                # on its own so one topic's embedding or terms cannot dilute
                # the others, then fuse the per-topic rankings into a union.
                return merge_topic_rankings(
                    [rank_one(topic) for topic in topics], len(pool))
            return rank_one(query)

        stage("ranking")
        ranked = rank_locally(candidates)
        if unknown_setting and limit:
            stage("ranking_unknown_setting")
            # Reproduce the broadened shortlist without publisher or Google calls.
            unknown_ids = {event["event_id"] for event in unknown_setting}
            count = len({
                shift["event_id"]
                for group in rank_locally(candidates + unknown_setting)
                for shift in group.get("occurrences", [group])
                if shift["event_id"] in unknown_ids
            })
            if count:
                unknown["setting"] = count

        stage("assemble_results")

        def check_shift(event):
            nonlocal no_routes, publisher_verification_ms
            stage("assemble_results")
            event = dict(event)
            if verify_source is not None:
                refs = db.execute(
                    "SELECT source_name, source_occurrence_key, source_url "
                    "FROM event_sources WHERE event_id = ?", (event["event_id"],)
                ).fetchall()
                published = dict(event, **published_locations.get(event["event_id"], {}))
                verify_started = time_module.monotonic()
                stage("publisher_verification")
                try:
                    event["source_urls"] = verify_within_budget(verify_source, published, refs)
                finally:
                    publisher_verification_ms += (time_module.monotonic() - verify_started) * 1000
                stage("assemble_results")
                if not event["source_urls"]:
                    unknown["source_status"] += 1
                    return None
            mode = event["resolved_attendance_mode"]
            is_remote = mode == "online" or (
                mode == "hybrid"
                and filters.attendance_mode != "in_person"
                and not (filters.location or filters.boroughs or filters.setting)
            )
            minutes = 0 if is_remote else None
            if max_precipitation is not None and not is_remote and event["setting"] != "indoor":
                probability = provider_check("weather", precipitation_probability, event)
                stage("assemble_results")
                if probability is None or not 0 <= probability <= 100:
                    unknown["weather"] += 1
                    return None
                if probability > max_precipitation:
                    return None
                event["precipitation_probability"] = probability
            if minutes is None and travel_time is not None:
                try:
                    minutes = provider_check("travel", travel_time, event)
                except NoRoute:
                    if maximum is not None:
                        no_routes += 1
                        return None
                    minutes = None
                stage("assemble_results")
                if minutes is not None and (not isfinite(minutes) or minutes < 0):
                    minutes = None
            if maximum is not None:
                if minutes is None:
                    unknown["travel_time"] += 1
                    return None
                if minutes > maximum:
                    return None

            event["travel_minutes"] = minutes
            if verify_source is None:
                event["source_urls"] = [row[0] for row in db.execute(
                    "SELECT DISTINCT source_url FROM event_sources "
                    "WHERE event_id = ? ORDER BY source_url", (event["event_id"],)
                )]
            if event.get("description"):
                event["description"] = " ".join(unescape(event["description"]).split())[:1000]
            if mode == "online":
                event["venue_name"] = event["location_text"] = "Online"
                event["street_address"] = None
                event["display_location"] = "Online"
            else:
                event["display_location"] = (
                    event.get("venue_name") or event.get("street_address")
                    or event.get("display_location") or event.get("location_text") or event.get("borough")
                )
            return event

        by_id = {event["event_id"]: event for event in candidates}
        liked_organizers, liked_types = set(), set()
        liked = user_store.liked_event_ids() if user_store and hasattr(user_store, "liked_event_ids") else []
        if liked:
            marks = ",".join("?" * len(liked))
            for row in db.execute(f"SELECT organizer, event_type FROM events WHERE event_id IN ({marks})", liked):
                if row["organizer"]:
                    liked_organizers.add(row["organizer"].casefold())
                if row["event_type"] and row["event_type"] not in GENERAL_TYPES:
                    liked_types.add(row["event_type"].casefold())
        relevance = [group.get("score", 0) for group in ranked]
        spread = (max(relevance) - min(relevance)) if len(relevance) > 1 else abs(relevance[0]) if relevance else 0
        unit = spread if spread > 0 else 1e-6

        availability = AVAILABILITY_FILTERS.get(preferred_availability, {})
        preferred_days = availability.get("weekdays")
        preferred_from = time.fromisoformat(availability["start_time_from"]) if "start_time_from" in availability else None
        preferred_to = time.fromisoformat(availability["start_time_to"]) if "start_time_to" in availability else None
        travel_bonus = (SOFT_TRAVEL_BOOST * unit
                        if preferred_travel_minutes is not None else 0.0)

        def in_preferred_window(event):
            if not availability:
                return False
            if preferred_days and date.fromisoformat(event["start_date"]).weekday() not in preferred_days:
                return False
            if preferred_from or preferred_to:
                try:
                    starts = time.fromisoformat(event.get("start_time") or "").replace(tzinfo=None)
                except ValueError:
                    return False
                if preferred_from and starts < preferred_from:
                    return False
                if preferred_to and starts > preferred_to:
                    return False
            return True

        def bonus(event_id):
            event = by_id.get(event_id) or {}
            value = 0.0
            if soft_borough and event.get("borough") == soft_borough:
                value += SOFT_BOROUGH_BOOST
            if in_preferred_window(event):
                value += SOFT_AVAILABILITY_BOOST
            if (preferred_attendance_mode
                    and event.get("resolved_attendance_mode") in {preferred_attendance_mode, "hybrid"}):
                value += SOFT_ATTENDANCE_BOOST
            if preferred_setting and event.get("setting") == preferred_setting:
                value += SOFT_SETTING_BOOST
            if (event.get("organizer") or "").casefold() in liked_organizers:
                value += LIKED_ORGANIZER_BOOST
            elif (event.get("event_type") or "").casefold() in liked_types:
                value += LIKED_TYPE_BOOST
            return value * unit

        def adjusted(group, event_id):
            return group.get("score", 0) + bonus(event_id)

        # The result limit applies to the same title-and-host groups the
        # browser displays. Rankers can return individual shifts or groups
        # split by venue. Keep each shift's own score when combining them.
        series = {}
        grouped_ids = set()
        for event in ranked:
            key = event_signature(event["title"], event.get("organizer"))
            shifts = series.setdefault(key, {})
            for option in event.get("occurrences") or [event]:
                event_id = option["event_id"]
                if event.get("occurrences"):
                    grouped_ids.add(event_id)
                score = adjusted(event, event_id)
                if event_id not in shifts or score > shifts[event_id]:
                    shifts[event_id] = score

        ranked_series = sorted(series.values(), key=lambda shifts: max(shifts.values()), reverse=True)
        # Without a travel ranking boost, the first verified shift is the
        # series' highest possible score. Check other series before their
        # extra dates so one popular recurring listing cannot use the budget.
        def verified_shift(event_id, score):
            shift = check_shift(by_id[event_id])
            if shift is None:
                return None
            minutes = shift.get("travel_minutes")
            if travel_bonus and minutes is not None and minutes <= preferred_travel_minutes:
                score += travel_bonus
            return dict(shift, score=score)

        selected = []
        for shifts in ranked_series:
            if len(selected) >= limit and max(shifts.values()) + travel_bonus <= selected[-1][0]:
                break
            pending = iter(sorted(shifts.items(), key=lambda pair: -pair[1]))
            verified = []
            try:
                for event_id, score in pending:
                    shift = verified_shift(event_id, score)
                    if shift is not None:
                        verified.append(shift)
                        if not travel_bonus and deadline is not None:
                            break
            except VerificationDeadline:
                verification_incomplete = True
            if verified:
                selected.append((max(item["score"] for item in verified), verified, pending, len(shifts)))
                selected.sort(key=lambda item: item[0], reverse=True)
                del selected[limit:]
            if verification_incomplete:
                break

        if deadline is not None and not travel_bonus and not verification_incomplete:
            # Spend at most a short extra window on verified alternatives.
            # Interleave cards so one long series cannot crowd out the others.
            deadline = min(deadline, time_module.monotonic() + 3)
            remaining = [(verified, pending) for _, verified, pending, _ in selected]
            while remaining:
                next_round = []
                try:
                    for verified, pending in remaining:
                        item = next(pending, None)
                        if item is None:
                            continue
                        shift = verified_shift(*item)
                        if shift is not None:
                            verified.append(shift)
                        next_round.append((verified, pending))
                except VerificationDeadline:
                    break
                remaining = next_round

        results = []
        for _, verified, _, total_shifts in selected:
            representative = max(verified, key=lambda item: item["score"])
            if total_shifts > 1 or representative["event_id"] in grouped_ids:
                verified.sort(key=lambda item: (
                    item["start_date"], item["start_time"] or "99:99", item["event_id"]))
                representative = dict(representative, occurrences=verified,
                                      occurrence_count=len(verified))
            results.append(representative)

    diagnostics = [dict(provider="google", operation=op, code=code, affected_shifts=n)
                   for (op, code), n in sorted(failures.items())]
    return SearchResult(
        results, dict(unknown), len(candidates), diagnostics, no_routes, dict(skipped),
        {key: round(value, 1) for key, value in sorted(provider_elapsed.items())},
        round(publisher_verification_ms, 1), verification_incomplete,
    )
