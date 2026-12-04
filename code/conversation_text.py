"""Deterministic natural-language helpers used by the trusted backend.

These helpers cover only unambiguous references, corrections, and browse or
borough wording. They do not replace the interpreter's broader language
understanding, and they never invent event facts or unsupported constraints.
"""

from datetime import date
import re

from conversation_terms import BOROUGHS, DAY_NAMES

GENERIC_TARGET_WORDS = {
    "add", "save", "put", "schedule", "calendar", "entry", "event", "shift",
    "the", "that", "this", "it", "my", "to", "from", "on", "in", "of", "a", "an",
}

REFERENCE_TARGET_WORDS = GENERIC_TARGET_WORDS | {
    "at", "for", "with", "by", "and", "or", "please", "use", "choose",
    "exact", "option", "options", "result", "results", "one", "ones",
    "occurrence", "occurrences", "there", "like", "liked", "love", "loved",
    "dismiss", "hide", "feedback", "mean", "showing", "displayed",
}

ORDINAL_POSITIONS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
}

MONTH_NAMES = {
    "january": 1, "jan": 1, "february": 2, "feb": 2,
    "march": 3, "mar": 3, "april": 4, "apr": 4, "may": 5,
    "june": 6, "jun": 6, "july": 7, "jul": 7, "august": 8,
    "aug": 8, "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}

REFERENCE_TIME_WORDS = (set(DAY_NAMES) | set(MONTH_NAMES) | {
    "today", "tomorrow", "morning", "afternoon", "evening", "tonight",
    "noon", "midnight", "am", "pm", "a", "p", "m",
})


def _stem_token(token):
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _stemmed_tokens(text):
    return [_stem_token(token) for token in re.findall(r"[a-z0-9]+", text.casefold())]


def _reference_parts(text):
    """Meaningful reference words, preserving order and simple plural variants."""
    parts = []
    tokens = _stemmed_tokens(text)
    for index, token in enumerate(tokens):
        ordinal_suffix = (token in {"st", "nd", "rd", "th"}
                          and index > 0 and tokens[index - 1].isdigit())
        if (token.isdigit() or re.fullmatch(r"\d+(?:st|nd|rd|th)", token)
                or ordinal_suffix or token in REFERENCE_TARGET_WORDS
                or token in REFERENCE_TIME_WORDS):
            continue
        if token not in parts:
            parts.append(token)
    return parts


def _compact_reference(parts):
    return "".join(parts)


def _position_reference(text):
    """Return a 1-based displayed-result position for ordinal references."""
    lower = " ".join(text.casefold().replace(".", "").split())
    for word, position in ORDINAL_POSITIONS.items():
        if (re.fullmatch(rf"(?:the\s+)?{word}(?:\s+one)?!?", lower)
                or re.search(rf"\b{word}\s+(?:event|shift|(?:calendar\s+)?entry|option|result|one|row|occurrence|listed|shown)\b", lower)
                or re.search(rf"\b{word}(?:\s+one)?\s+(?:in|from)\s+the\s+(?:list|results)\b", lower)):
            return position
    suffixed = (re.search(
        r"\b(\d{1,2})(?:st|nd|rd|th)\s+(?:event|shift|(?:calendar\s+)?entry|option|result|one|row|occurrence|listed|shown)\b", lower)
        or re.search(
            r"\b(\d{1,2})(?:st|nd|rd|th)(?:\s+one)?\s+(?:in|from)\s+the\s+(?:list|results)\b", lower))
    bare_suffixed = re.fullmatch(r"(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)(?:\s+one)?!?", lower)
    if suffixed or bare_suffixed:
        return int((suffixed or bare_suffixed).group(1))
    cardinal = re.search(r"\b(?:event|shift|(?:calendar\s+)?entry|option|result|row|occurrence)\s+(?!#\s*)(\d{1,2})\b", lower)
    if cardinal:
        return int(cardinal.group(1))
    bare = re.fullmatch(r"(?:the\s+)?(\d{1,2})(?:\s+one)?!?", lower)
    if bare:
        return int(bare.group(1))
    return None


def _event_position_reference(text):
    """Return a displayed event-card position for explicitly event/card ordinals.

    This is deliberately separate from shift/row ordinals: "second event" must
    not silently become the second occurrence row inside the first recurring
    event card.
    """
    lower = " ".join(text.casefold().replace(".", "").split())
    for word, position in ORDINAL_POSITIONS.items():
        if re.search(rf"\b{word}\s+(?:event|result|listing|card)\b", lower):
            return position
    suffixed = re.search(
        r"\b(\d{1,2})(?:st|nd|rd|th)\s+(?:event|result|listing|card)\b", lower)
    if suffixed:
        return int(suffixed.group(1))
    cardinal = re.search(r"\b(?:event|result|listing|card)\s+(?!#\s*)(\d{1,2})\b", lower)
    return int(cardinal.group(1)) if cardinal else None


def _explicit_number(text, patterns):
    lower = " ".join(text.casefold().split())
    for pattern in patterns:
        match = re.search(pattern, lower)
        if match:
            return int(match.group(1))
    return None


def _explicit_event_number(text):
    """Extract only deliberately numbered opaque event references.

    A bare ordinal such as "event 2" is a display position, not a database ID.
    Explicit legacy references use a hash or the words number/ID.
    """
    return _explicit_number(text, (
        r"\b(?:event|shift)\s*#\s*(\d+)\b",
        r"\b(?:event|shift)\s+(?:number|id)\s*#?\s*(\d+)\b",
        r"\bid\s*#\s*(\d+)\b",
        r"^#(\d+)[.!]?$",
    ))


def _explicit_entry_number(text):
    return _explicit_number(text, (
        r"\b(?:entry|calendar entry)\s*#\s*(\d+)\b",
        r"\b(?:entry|calendar entry)\s+(?:number|id)\s*#?\s*(\d+)\b",
        r"^#(\d+)[.!]?$",
    ))


def _explicit_id_resolution(candidates, target, supplied_id, extractor, id_key):
    """Resolve deliberate numeric IDs, or None when no explicit-ID rule applies."""
    explicit_ids = []
    if supplied_id is not None:
        explicit_ids.append(supplied_id)
    target_id = extractor(target)
    if target_id is not None:
        explicit_ids.append(target_id)
    for value in dict.fromkeys(explicit_ids):
        matches = [item for item in candidates if item.get(id_key) == value]
        if matches:
            return matches[0], matches
    if target_id is not None or (supplied_id is not None and not target):
        return None, []
    return None


def _position_resolution(candidates, lower):
    """Resolve a display-position reference, or None when none was used."""
    position = _position_reference(lower)
    if position is None:
        return None
    # During an ambiguity answer the candidate pool is narrowed, but the user
    # still means the row number visible in the original results. Prefer the
    # stable display metadata over the narrowed pool's list position.
    indexed = [item for item in candidates
               if item.get("display_occurrence_index") == position]
    if len(indexed) == 1:
        return indexed[0], indexed
    if any(item.get("display_occurrence_index") is not None for item in candidates):
        return None, []
    if 1 <= position <= len(candidates):
        return candidates[position - 1], [candidates[position - 1]]
    return None, []


def _month_date_references(lower):
    """Extract explicit month/day references, with an optional year.

    References without a year intentionally match that month/day in any year;
    the bounded candidate list is what determines whether the reference is
    ambiguous. This keeps wording like “December 12” useful without guessing
    a year the user did not state.
    """
    month_pattern = "|".join(sorted(MONTH_NAMES, key=len, reverse=True))
    references = []

    def add(month_value, day_value, year_value):
        month = (MONTH_NAMES.get(month_value) if isinstance(month_value, str)
                 else int(month_value))
        day_number = int(day_value)
        year = int(year_value) if year_value else None
        try:
            date(year or 2000, month, day_number)
        except (TypeError, ValueError):
            return
        reference = (month, day_number, year)
        if reference not in references:
            references.append(reference)

    for match in re.finditer(
            rf"\b({month_pattern})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?"
            rf"(?:\s*,?\s*(20\d{{2}}))?\b", lower):
        add(match.group(1), match.group(2), match.group(3))
    for match in re.finditer(
            rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({month_pattern})\.?"
            rf"(?:\s*,?\s*(20\d{{2}}))?\b", lower):
        add(match.group(2), match.group(1), match.group(3))
    for match in re.finditer(
            r"\b(\d{1,2})/(\d{1,2})(?:/(20\d{2}))?\b", lower):
        add(int(match.group(1)), match.group(2), match.group(3))
    return references


def _matches_month_date(day_value, references):
    try:
        parsed = date.fromisoformat(str(day_value))
    except (TypeError, ValueError):
        return False
    return any(
        parsed.month == month and parsed.day == day_number
        and (year is None or parsed.year == year)
        for month, day_number, year in references)


def _filter_reference_times(candidates, lower, *, weekday, day, start_time):
    """Apply day/date/time words in a natural reference to candidate records."""
    filtered = candidates
    mentioned_days = [number for name, number in DAY_NAMES.items()
                      if re.search(rf"\b{name}\b", lower)]
    if mentioned_days:
        filtered = [item for item in filtered if weekday(item) in mentioned_days]

    explicit_date = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", lower)
    if explicit_date:
        filtered = [item for item in filtered
                    if day(item) == explicit_date.group(1)]

    month_dates = _month_date_references(lower)
    if month_dates:
        filtered = [item for item in filtered
                    if _matches_month_date(day(item), month_dates)]

    clock24 = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", lower)
    clock = None
    if clock24:
        prefix = f"{int(clock24.group(1)):02d}:{clock24.group(2)}"
        filtered = [item for item in filtered
                    if (start_time(item) or "").startswith(prefix)]
    else:
        clock = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", lower)
        if clock:
            hour = int(clock.group(1))
            if clock.group(3) == "pm" and hour != 12:
                hour += 12
            if clock.group(3) == "am" and hour == 12:
                hour = 0
            prefix = f"{hour:02d}:{clock.group(2) or '00'}"
            filtered = [item for item in filtered
                        if (start_time(item) or "").startswith(prefix)]

    generic = not (mentioned_days or explicit_date or month_dates or clock24 or clock)
    return filtered, generic


def _plain_lower(text):
    return " ".join((text or "").casefold().split())


def _explicit_citywide_request(text):
    """True when the user explicitly removes borough narrowing."""
    lower = _plain_lower(text)
    pattern = re.compile(
        r"\b(?:(?:all|across|throughout)(?:\s+all)?(?:\s+the)?(?:\s+five)?\s+boroughs|"
        r"citywide|anywhere\s+in\s+(?:nyc|new york(?:\s+city)?)|"
        r"all\s+over\s+(?:nyc|new york(?:\s+city)?))\b")
    for match in pattern.finditer(lower):
        prefix = lower[:match.start()]
        if not re.search(r"\b(?:not|except|excluding|rather than|instead of)(?:\s+in)?\s*$", prefix):
            return True
    return False


def _mentions_borough(text):
    lower = _plain_lower(text)
    return any(re.search(rf"\b{re.escape(name)}\b", lower) for name in BOROUGHS)


def _explicit_borough_requirements(text):
    """Extract boroughs constrained by explicit in/within wording.

    This deterministic guard is intentionally narrower than the interpreter:
    preference wording such as "prefer Brooklyn" remains soft, while a direct
    "events in the Bronx" constraint must never be dropped by the model.
    """
    lower = _plain_lower(text)
    if _explicit_citywide_request(lower):
        return []
    found = []
    for key, borough in BOROUGHS.items():
        for match in re.finditer(
                rf"\b(?:in|within)\s+{re.escape(key)}\b", lower):
            prefix = lower[:match.start()]
            if re.search(r"\b(?:prefer|preferring|ideally|if possible)\b[^.!?;]*$", prefix):
                continue
            if re.search(r"\b(?:not|except)\s*$", prefix):
                continue
            if borough not in found:
                found.append(borough)
    return found


def _borough_exclusions(text):
    """Extract explicit borough exclusions using except/not wording."""
    lower = _plain_lower(text)
    excluded = []
    for key, borough in BOROUGHS.items():
        if re.search(
                rf"\b(?:except|excluding|other than|but not|not)\s+"
                rf"(?:in\s+|within\s+)?(?:the\s+)?{re.escape(key)}\b", lower):
            excluded.append(borough)
    return excluded


def _corrected_borough_fragment(text):
    """Extract an unambiguous bare borough correction fragment."""
    lower = _plain_lower(text).strip(" .!?")
    lower = re.sub(r"^(?:actually|nah|no)[,\s]+", "", lower)
    lower = re.sub(r"\s+instead$", "", lower)
    for key, borough in BOROUGHS.items():
        if lower == key or lower == f"the {key}":
            return borough
    match = re.fullmatch(
        r"([a-z ]+?)(?:\s+instead)?\s*(?:,|\s+but)?\s+not\s+([a-z ]+)", lower)
    if match:
        positive = BOROUGHS.get(match.group(1).strip())
        negative = BOROUGHS.get(match.group(2).strip())
        if positive and negative and positive != negative:
            return positive
    return None


def _informational_calendar_question(text):
    lower = _plain_lower(text)
    return bool(
        re.match(r"^(?:what|how|why)\b", lower)
        and re.search(r"\b(?:removed?|deleted?|edited?|moved?|changed?|added?)\b", lower)
        and re.search(r"\b(?:calendar|entry|event|this|that)\b", lower)
        and text.rstrip().endswith("?"))


def _start_over_request(text):
    return _plain_lower(text).strip(" .!") in {
        "start over", "restart", "reset", "reset search", "start fresh",
        "new search", "clear this", "clear search",
    }


def _undo_calendar_request(text):
    """True for a direct request to reverse the last committed calendar change.

    Narrow on purpose: preference/search wording and long compound messages
    still go through the interpreter, and informational questions such as
    "what would undoing do?" remain questions rather than undo requests.
    """
    lower = " ".join(_plain_lower(text).strip(" .!?").split())
    if not lower or len(lower.split()) > 10:
        return False
    if re.search(r"\b(?:preference|search|filter|interest)\w*\b", lower):
        return False
    if re.search(r"\bundo\b", lower):
        return True
    return bool(re.fullmatch(
        r"(?:(?:can|could|would) you )?(?:please )?(?:just )?"
        r"(?:revert|reverse|take back|roll back)"
        r"(?:\s+(?:that|it|this|the|my|last|most recent|calendar|change|entry|addition|edit|removal))*",
        lower))

_BROWSE_TOPIC_WORDS = re.compile(
    r"\b(?:clean|volunteer|park|meetings?|board|hearing|town hall|workshop|"
    r"tutor|pantry|food|garden|plant|protest|rally|civic|orient|train|"
    r"senior|mutual aid|library|river|trail|beach|steward|voter|registration|"
    r"campaign(?:ing)?)\b")


def _generic_browse_request(text):
    """True for broad requests such as "events in the Bronx next week".

    Filter and question words are removed; if only generic browse nouns remain,
    the catalog's civic/community scope itself is the topic. Specific wording
    such as "voter registration events" is topical and returns False.
    """
    lower = _plain_lower(text)
    if not re.search(
            r"\b(?:events?|opportunit(?:y|ies)|activities|things to do)\b|"
            r"\b(?:anything|something)\s+(?:happening|going on)\b", lower):
        return False
    if _BROWSE_TOPIC_WORDS.search(lower):
        return False
    remainder = lower
    removals = (
        r"\b(?:please\s+)?(?:show me|show|find|look for|search for|list|see)\b",
        r"\b(?:what|what's|whats|are|is|there|happening|available|going on)\b",
        r"\b(?:any|all|some|anything|something)\b",
        r"\b(?:events?|opportunit(?:y|ies)|activities|things to do)\b",
        r"\b(?:in|within|around)\s+(?:the\s+)?(?:bronx|brooklyn|manhattan|queens|staten island)\b",
        r"\b(?:(?:all|across|throughout)(?:\s+all)?(?:\s+the)?(?:\s+five)?\s+boroughs|citywide)\b",
        r"\b(?:next|this)\s+(?:week|month|weekend)\b",
        r"\b(?:today|tomorrow|tonight|morning|afternoon|evening)\b",
        r"\b(?:indoors?|outdoors?|online|virtual|remote|in person|only)\b",
        r"\b(?:on\s+)?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
        r"\b(?:on\s+)?(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
        r"sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?\s+\d{1,2}(?:st|nd|rd|th)?\b(?:,?\s*20\d{2})?",
        r"\b(?:on\s+)?\d{1,2}/\d{1,2}(?:/20\d{2})?\b",
    )
    for pattern in removals:
        remainder = re.sub(pattern, " ", remainder)
    remainder = re.sub(r"[^a-z0-9]+", " ", remainder)
    return not remainder.strip()
