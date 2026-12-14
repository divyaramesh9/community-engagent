"""Local day/time alternatives used to filter individual catalog occurrences."""
import calendar
import operator
import re
from datetime import date, time, timedelta

_CLOCK = re.compile(r"\b(?:(1[0-2]|0?[1-9])(?::([0-5]\d))?\s*([ap])\.?m\.?|(\d{1,2}):([0-5]\d)|noon|midnight)\b", re.I)
_OPERATORS = {"after": operator.gt, "before": operator.lt,
              "from": operator.ge, "by": operator.le}


def clocks(text):
    found = []
    for match in _CLOCK.finditer(text):
        hour, minute, period, hour24, minute24 = match.groups()
        if period:
            hour = int(hour) % 12 + (12 if period.lower() == "p" else 0)
            minute = int(minute or 0)
        elif hour24:
            hour, minute = int(hour24), int(minute24)
        else:
            hour, minute = (12 if match[0].lower() == "noon" else 0), 0
        if hour < 24:
            found.append(time(hour, minute).isoformat(timespec="minutes"))
    return found


def close_word(word, expected):
    """One edit or adjacent transposition, without a dictionary of typos."""
    word = word.casefold()
    if word == expected:
        return True
    if abs(len(word) - len(expected)) > 1:
        return False
    if len(word) != len(expected):
        small, large = sorted((word, expected), key=len)
        return any(small == large[:i] + large[i+1:] for i in range(len(large)))
    mismatches = [i for i, (a, b) in enumerate(zip(word, expected)) if a != b]
    if len(mismatches) == 1:
        return True
    if len(mismatches) == 2:
        i, j = mismatches
        return j == i+1 and word[i:j+1] == expected[i:j+1][::-1]
    return False


def normalize_periods(text):
    # Repair only in a weekday context. Avoid rewriting unrelated topics or places.
    day = r"(?:mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?)s?"
    def correct(match):
        word = match[0].casefold()
        if word.endswith("s"):
            word = word[:-1]
        if not (re.search(r"\b"+day+r"(?:\s+in the)?\s*$", text[:match.start()], re.I)
                or re.match(r"\s+(?:on\s+)?"+day+r"\b", text[match.end():], re.I)):
            return match[0]
        candidates = [part for part in ("morning", "afternoon", "evening")
                      if close_word(word, part)]
        return candidates[0] if len(candidates) == 1 else match[0]
    return re.sub(r"\b[a-zA-Z]{6,11}\b", correct, text)


def normalize_comparisons(text):
    text = re.sub(r"\b(after|before|by|from)(?=\d)", r"\1 ", text, flags=re.I)
    # Only repair a reversed AM/PM suffix on an explicit time comparison.
    return re.sub(r"\b((?:after|before|by|from)\s+(?:1[0-2]|0?[1-9])(?::[0-5]\d)?)\s*m([ap])\b",
                  r"\1\2m", text, flags=re.I)


def relative_window_day(text, today):
    """Anchor both sides of a same-date choice to the turn's NYC date."""
    if not today or not re.search(r"\bor\b", text, re.I):
        return None
    dates = set(re.findall(r"\b(today|tomorrow)\b", text.lower()))
    if len(dates) != 1 or re.search(
            r"\b(?:yesterday|day after tomorrow|weekends?|weekdays?|next week|tonight|"
            r"\d{4}-\d\d-\d\d|\d{1,2}(?:st|nd|rd|th))\b", text, re.I):
        return None
    return date.fromisoformat(today) + timedelta(days=int("tomorrow" in dates))


def schedule_addition(words, weekdays):
    """Recognize an additive edit separately from a replacement or a new topic."""
    if re.search(r"\b(?:instead|replace|only|remove|drop|except|not)\b", words):
        return None
    if not re.search(r"\b(?:add|include|also|too|as well|plus|in addition)\b", words):
        return None
    aliases = {alias: name for name in weekdays for alias in (name, name[:3])}
    aliases.update(tues="tuesday", thur="thursday", thurs="thursday")
    # Strip conversational framing, leaving just the weekday and its own window.
    words = normalize_comparisons(words)
    words = " ".join(re.sub(r"\b(?:actually|please|thanks)\b|,", " ", words).split())
    core = re.sub(r"^(?:(?:can|could|would) (?:you|we) |please )+", "", words)
    core = re.sub(r"\b(?:also|too|as well|in addition|plus|please)\b", " ", core)
    core = " ".join(core.replace(",", " ").split())
    core = re.sub(r"^(?:add|include|look for|search for|show me|find|check)(?: events)? ", "", core)
    core = re.sub(r" to (?:the|my|this) search$", "", core)
    weekday = r"(?:on )?(" + "|".join(aliases) + r")s?\.?"
    window = (r"(?:morning|afternoon|evening|night|any ?time|"
              r"(?:after|before|by|from) (?:noon|midnight|\d{1,2}(?::\d{2})?(?:\s*[ap]\.?m\.?)?))")
    match = re.fullmatch(weekday + r"(?: (?:in the )?(" + window + r"))?", core)
    if match:
        return aliases[match[1]], match[2]
    match = re.fullmatch("(" + window + ") " + weekday, core)
    if match:
        return aliases[match[2]], match[1]
    return None


def cover_days(filters, rules):
    """Extend a truncated weekday interval just enough to include every requested day."""
    if not filters.get("date_from") or not filters.get("date_to"):
        return
    start, end = (date.fromisoformat(filters[key]) for key in ("date_from", "date_to"))
    if end < start or (end - start).days >= 6:
        return
    needed = {day for rule in rules for day in rule["days"]}
    if needed:
        last = max((day-start.weekday()) % 7 for day in needed)
        if last > (end-start).days:
            filters["date_to"] = date.fromordinal(start.toordinal()+last).isoformat()


def period_rule(text, days):
    if not days or not period_bounds(text):
        return None
    name = re.search(r"\b(morning|afternoon|evening|night)s?\b", text, re.I)
    if not name:
        return None
    period = name[1].lower()
    if period == "night":
        period = "evening"
    return dict(days=list(days), field="start", op=period,
                clock={"morning":"00:00", "afternoon":"12:00", "evening":"17:00"}[period])


def alternative_days(text, day_numbers):
    """Share a single day across OR alternatives, including a trailing weekday."""
    days = sorted(day_numbers(text))
    if (len(days) == 1 and re.search(r"\bor\b", text, re.I)
            and not re.search(r"\b(?:and|rest of the week)\b", text, re.I)):
        return days
    return []


def day_rules(text, day_numbers, default_op="from", field="start"):
    """Parse a list only when every clause has a clock and a day scope."""
    parts = re.split(r"\s*(?:,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+)\s*", text.lower().strip(" ?."))
    if len(parts) < 2:
        return []
    shared = alternative_days(text, day_numbers)
    rules = []
    for part in parts:
        times = clocks(part)
        days = sorted(day_numbers(part))
        if not days and shared and re.search(r"\b(?:before|after|from|by|morning|afternoon|evening|night)\b", part):
            days = shared
        if "rest of the week" in part:
            used = {d for rule in rules for d in rule["days"]}
            if not used:
                return []
            days = sorted(set(range(7)) - used)
        period = period_rule(part, days) if field == "start" and not times else None
        if period:
            rules.append(period)
            continue
        if not days or len(times) != 1:
            return []
        op = re.search(r"\b(before|after|by|from)\s+(?=\d|noon|midnight)", part)
        rules.append(dict(days=days, op=op[1] if op else default_op,
                          field=field, clock=times[0]))
    return rules


def validate(rules):
    if not isinstance(rules, (tuple, list)):
        raise ValueError("day_times must be an array")
    for rule in rules:
        if not isinstance(rule, dict) or set(rule) != {"days", "op", "field", "clock"}:
            raise ValueError("invalid day/time rule")
        if (not isinstance(rule["days"], (tuple, list))
                or any(type(d) is not int or not 0 <= d <= 6 for d in rule["days"])
                or rule["op"] not in (*_OPERATORS, "any", "morning", "afternoon", "evening")
                or rule["field"] not in ("start", "end")
                or not isinstance(rule["clock"], str)
                or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", rule["clock"])):
            raise ValueError("invalid days, comparison, event time or local clock")


def matches(rules, event):
    weekday = date.fromisoformat(event["start_date"]).weekday()
    for rule in rules:
        if rule["days"] and weekday not in rule["days"]:
            continue
        if rule["op"] == "any":
            return True
        field = rule["field"]
        try:
            actual = time.fromisoformat(event.get(field + "_time") or "").replace(tzinfo=None)
        except ValueError:
            continue
        if field == "end" and (event.get("end_date") or event["start_date"]) > event["start_date"]:
            if rule["op"] in {"before", "by"}:
                continue
        if rule["op"] in {"morning", "afternoon", "evening"}:
            if rule["op"] == ("morning" if actual.hour < 12 else
                              "afternoon" if actual.hour < 17 else "evening"):
                return True
            continue
        if _OPERATORS[rule["op"]](actual, time.fromisoformat(rule["clock"])):
            return True
    return False


def describe(rules):
    parts = []
    for rule in rules:
        days = ", ".join(calendar.day_name[d] for d in rule["days"])
        if rule["op"] in {"morning", "afternoon", "evening"}:
            parts.append(f"{days} {rule['op']}")
            continue
        label = "ending" if rule["field"] == "end" else "starting"
        parts.append(f"{days} anytime".strip() if rule["op"] == "any"
                     else f"{days} {label} {rule['op']} {rule['clock']}".strip())
    return " or ".join(parts)


# A bare twelve-hour clock in a time comparison needs a meridiem. Exclude
# durations, explicit clock notation and dates such as "after 7 December".
_BARE = re.compile(r"\b(after|before|by|at)\s+(1[0-2]|[1-9])\b"
                   r"(?![:.]\d)(?!\s*(?:[ap]\.?m|minutes?|mins?|hours?|days?|weeks?|"
                   r"january|february|march|april|may|june|july|august|september|"
                   r"october|november|december|in the (?:morning|afternoon|evening)|at night)\b)", re.I)


def unresolved_time(text, day_numbers, vague_pattern):
    """Resolve evidence within each alternative, retaining the explicit siblings."""
    parts = re.split(r"\s+or\s+|\s+and\s+", text, flags=re.I)
    shared = alternative_days(text, day_numbers)
    pending, resolved = [], []
    for part in parts:
        bare = _BARE.search(part)
        # An unreadable clock in an alternative must not erase the other window.
        invalid = re.search(r"\b(after|before|by|from)\s+\d{1,2}(?::\d{2})?[a-z]{1,3}\b", part, re.I)
        if invalid and (not shared or clocks(part) or re.search(r"\d(?:min|hr|hrs|st|nd|rd|th)\b", part, re.I)):
            invalid = None
        vague = vague_pattern.search(part)
        days = sorted(day_numbers(part)) or shared
        times = clocks(part)
        field = "end" if re.search(r"\b(?:end|finish)(?:s|ing)?\b", part, re.I) else "start"
        if not bare and not invalid and (not vague or times):
            direction = re.search(r"\b(after|before|by|from)\b", part, re.I)
            if not times and days and (period := period_rule(part, days)):
                resolved.append(period)
            elif times and days and direction:
                resolved.append(dict(days=days, clock=times[0], field=field,
                                     op=direction[1].lower()))
            elif days and pending and not times and re.fullmatch(
                    r"[a-z.?, ]+", part.strip(), re.I) and len(part.strip(" .?,").split()) == 1:
                pending[-1]["days"] = sorted(set(pending[-1]["days"] + days))
            continue
        if invalid:
            hour = None
            op = invalid[1].lower()
            question = f"What time did you mean by “{invalid[0]}” (including AM or PM)?"
        elif bare:
            hour = bare[2]
            question = f"Do you mean {hour} a.m. or {hour} p.m.?"
            op = {"at": "from"}.get(bare[1].lower(), bare[1].lower())
        else:
            hour = None
            latest = "late" in vague[0].lower() and "later" not in vague[0].lower()
            question = f"What time works as the {'latest' if latest else 'earliest'} time the event can {field}?"
            op = "by" if latest else "from"
        pending.append(dict(question=question, op=op, field=field, days=days, hour=hour))
    if pending:
        first, *remaining = pending
        return cutoff_question(first), dict(kind="time_cutoff", **first,
                                            remaining=remaining, other_rules=resolved)
    return None


def cutoff_question(slot):
    question = slot["question"]
    if slot["days"]:
        question = question[:-1] + " on " + " or ".join(calendar.day_name[d] for d in slot["days"]) + "?"
    return question


def answer_cutoffs(text, slots, day_numbers):
    parts = re.split(r"\s*,\s*(?:but\s+)?|\s+(?:and|but)\s+", text)
    resolved = []
    remaining = list(slots)
    for part in parts:
        days = day_numbers(part)
        matches = [slot for slot in remaining if days and days == set(slot["days"])]
        slot = matches[0] if matches else (remaining[0] if remaining and not days else None)
        if slot is None:
            continue
        words = part.lower().strip(" .?!")
        period = period_rule(words, slot["days"]) if slot["field"] == "start" else None
        if period:
            resolved.append(period)
            remaining.remove(slot)
            continue
        times = clocks(words)
        if slot.get("hour") and words.replace(".", "") in {"am", "pm"}:
            times = clocks(slot["hour"] + words)
        anytime = re.search(r"\b(?:whenever|any ?time|no cutoff|no time limit)\b", words)
        short_answer = re.fullmatch(
            r"(?:at |by |after |before |from )?(?:noon|midnight|[0-9: .apm]+)", words)
        if (len(times) == 1 and (days or short_answer)) or anytime:
            resolved.append(dict(days=slot["days"], field=slot["field"],
                                 op="any" if anytime else next(iter(re.findall(r"\b(by|before|from|after)\b", words)), slot["op"]),
                                 clock="00:00" if anytime else times[0]))
            remaining.remove(slot)
    return resolved, remaining


def travel_minutes(text):
    """Return explicit durations in minutes, including common fractional hours."""
    pattern = r"\b(half an?|a quarter of an?|an?|one|\d+(?:\.\d+)?)\s*(hours?|hrs?|minutes?|mins?)\b"
    values = []
    for amount, unit in re.findall(pattern, text.lower()):
        if amount.startswith("half"):
            number = 0.5
        elif amount.startswith("a quarter"):
            number = 0.25
        elif amount in {"a", "an", "one"}:
            number = 1
        else:
            number = float(amount)
        values.append(number * 60 if unit.startswith("h") else number)
    return values


def unsupported_bounds(text, updates, existing):
    """A newly supplied clock bound needs matching evidence for that value."""
    supplied = set(clocks(text))
    return [key for key in ("start_time_from", "start_time_to")
            if key in updates and updates[key] != existing.get(key)
            and updates[key] not in supplied]


def period_bounds(text):
    """Inclusive local clock bounds for one conventional start-time period."""
    times = clocks(text)
    if len(times) == 1 and re.search(
            r"\b(?:around|about|approximately|roughly)\s+(?:noon|midnight|\d{1,2}(?::\d{2})?\s*[ap]\.?m\b)", text, re.I
    ) and not re.search(r"\b(?:end|finish|leave|depart|arrive|before|after|by)\w*\b", text, re.I):
        clock = time.fromisoformat(times[0])
        minutes = clock.hour * 60 + clock.minute
        if 30 <= minutes < 1410:
            return {"start_time_from": time(*divmod(minutes - 30, 60)).strftime("%H:%M"),
                    "start_time_to": time(*divmod(minutes + 30, 60)).strftime("%H:%M")}
    periods = re.findall(r"\b(morning|afternoon|evening|night|tonight)s?\b", text.lower())
    if len(periods) != 1 or clocks(text) or _BARE.search(text):
        return None
    if re.search(r"\b(?:except|avoid|not|no|remove|drop|clear|forget|before|after|without)\b", text, re.I):
        return None
    if periods[0] == "morning":
        return {"start_time_to": "11:59"}
    if periods[0] == "afternoon":
        return {"start_time_from": "12:00", "start_time_to": "16:59"}
    return {"start_time_from": "17:00"}
