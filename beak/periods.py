"""Resolve one reporting period into a half-open interval for DuckDB."""

import re
from datetime import date, timedelta

_DAY = timedelta(days=1)
_MONTHS = (
    "january february march april may june july august september october november december"
).split()
_MONTH = "|".join([*_MONTHS, "sept", *(name[:3] for name in _MONTHS)])
_COUNTS = {
    word: n
    for n, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve".split()
    )
}
_COUNTS.update({"fourteen": 14, "fifteen": 15, "thirty": 30, "sixty": 60, "ninety": 90})
_POINT = rf"""
    (?:
        \d{{4}}-\d{{2}}(?:-\d{{2}})?
        | (?!may\s+(?:i|we|you)\b)
          (?:(?a:{_MONTH})(?:\s+\d{{1,2}}\b)?|q\d)(?:,?\s+(?:of\s+)?\d{{4}})?
        | (?<!\btop\s)(?<!\bbottom\s)(?<!\blimit\s)(?:19|20|21)\d{{2}}
    )
"""
_UPPER = r"through\s+the\s+day\s+before|on\s+or\s+before|until|through|before|up\s+to"
_LOWER = r"on\s+or\s+after|after|since"
_PERIOD = re.compile(
    rf"""
    (?<![\w$])
    (?:(?P<between>between)\s+|(?P<intro>from|in|on(?!\s+or\b)|during|for|over)\s+)?
    (?:the\s+)?
    (?:
        (?P<day>today|yesterday)
        | (?P<ytd>ytd|year[ -]to[ -]date)
        | (?P<when>this|current|last|past|previous|prior)\s+
          (?:(?P<count>-?\d+|{"|".join(_COUNTS)})\s+)?
          (?:(?P<complete>completed?|full)\s+)?(?:calendar\s+)?(?P<unit>day|week|month|quarter|year)s?
          (?:\s+(?:through|ending)\s+(?P<boundary>today|yesterday))?
        | (?:(?P<operator>{_UPPER}|{_LOWER})\s+)?(?P<start>{_POINT})
          (?:
            (?(between)\s+and\s+|(?:,?\s+(?:and\s+)?(?P<connector>to|{_UPPER})\s+|\s*[-–—]\s*))
            (?P<end>{_POINT})
          )?
    )
    (?!\w|[.,]\d)
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _shift_month(d: date, months: int) -> date:
    year, month = divmod(d.year * 12 + d.month - 1 + months, 12)
    return date(year, month + 1, 1)


def _calendar(value: str, year: int) -> tuple[date, date]:
    """Use a shared year for abbreviated ranges like March to May 2025."""
    explicit = re.search(r"\b\d{4}\b", value)
    if explicit:
        year = int(explicit[0])
    if "-" in value:
        if len(value) == 10:
            start = date.fromisoformat(value)
            return start, start + _DAY
        start = date(year, int(value[5:]), 1)
        return start, _shift_month(start, 1)
    if value.isdigit():
        return date(year, 1, 1), date(year + 1, 1, 1)
    if value.startswith("q"):
        if not 1 <= int(value[1]) <= 4:
            raise ValueError("Choose a quarter from Q1 to Q4.")
        start = date(year, 3 * int(value[1]) - 2, 1)
        return start, _shift_month(start, 3)
    month = next(i for i, name in enumerate(_MONTHS, 1) if name.startswith(value[:3]))
    day = re.match(r"\w+\s+(\d{1,2})\b", value)
    if day:
        start = date(year, month, int(day[1]))
        return start, start + _DAY
    start = date(year, month, 1)
    return start, _shift_month(start, 1)


def _bounds(m: re.Match[str], today: date) -> tuple[date, date]:
    if m["between"] and not m["end"]:
        raise ValueError("Provide both dates after ‘between’.")
    if m["start"]:
        year = re.search(r"\b\d{4}\b", m[0])
        start, end = _calendar(m["start"].lower(), int(year[0]) if year else today.year)
        if m["end"]:
            _, end = _calendar(m["end"].lower(), start.year)
        return start, end
    if m["day"]:
        start = today if m["day"].lower() == "today" else today - _DAY
        return start, start + _DAY
    if m["ytd"]:
        return date(today.year, 1, 1), today + _DAY

    count = _count(m)
    current = m["when"].lower() in {"this", "current"}
    if count < 1 or (current and (m["count"] or m["complete"])):
        raise ValueError("Use a positive count with ‘last’, or omit the count with ‘this’.")
    unit = m["unit"].lower()
    # A rolling window includes today. "Last day" alone means yesterday.
    rolling = unit == "day" and bool(m["count"]) and not m["complete"]
    if m["boundary"] and not rolling:
        raise ValueError("Specify a day count for a rolling date window.")
    return _relative(today, unit, count, current, rolling and _boundary(m) == "today")


def _boundary(m):
    return (m["boundary"] or "today").lower()


def _count(m):
    value = (m["count"] or "1").lower()
    return _COUNTS[value] if value in _COUNTS else int(value)


def _relative(today, unit, count, current, through_today=False):
    if unit == "day":
        end = today + _DAY if current or through_today else today
        return end - count * _DAY, end
    if unit == "week":
        monday = today - today.weekday() * _DAY
        return (monday, today + _DAY) if current else (monday - count * 7 * _DAY, monday)
    width = {"month": 1, "quarter": 3, "year": 12}[unit]
    boundary = _shift_month(today, -((today.month - 1) % width))
    if current:
        return boundary, today + _DAY
    return _shift_month(boundary, -width * count), boundary


def extract_period(text: str, today: date) -> tuple[date | None, date | None, str]:
    """Return inclusive start, exclusive end and the original text with the period masked."""
    matches = list(_PERIOD.finditer(text))
    if not matches:
        return None, None, text
    if len(matches) != 1:
        raise ValueError("Choose one reporting period at a time.")
    m = matches[0]
    if not m["start"] and re.search(
        rf"\b(?:{_UPPER}|{_LOWER})\s*$", text[: m.start()], re.IGNORECASE
    ):
        raise ValueError("Use a specific date for an open-ended reporting period.")
    try:
        if m["start"] and _named_edges(m) and "up to" not in m[0].lower():
            start, end = _named_result(
                m, today, {}, {}, lambda key, label, value, *args, **kwargs: value
            )
        else:
            start, end = _bounds(m, today)
    except OverflowError as error:
        raise ValueError("Date range is out of bounds.") from error
    if start and end and start >= end:
        raise ValueError("The end of the reporting period precedes the start.")
    return start, end, text[: m.start()] + " " * len(m[0]) + text[m.end() :]


_PERIODS = {
    "none": "All dates",
    "calendar": "Named dates or calendar range",
    "current": "Current period to date",
    "previous": "Previous completed periods",
    "rolling": "Rolling days",
    "today": "Today",
    "yesterday": "Yesterday",
    "ytd": "Year to date",
}
_UNITS = {key: key.title() for key in ("day", "week", "month", "quarter", "year")}
_BOUNDARY = {"today": "Include today", "yesterday": "End yesterday"}
_INCLUSION = {"inclusive": "Include the named date", "exclusive": "Exclude the named date"}
_DAY_LITERAL = re.compile(r"^(?:[a-zA-Z]+\s+|\d{4}-\d{2}-)(\d{1,2})\b")
_RECENT = re.compile(
    r"\b(?:latest|most recent|recent)\s+(?P<unit>week|month|quarter|year)\b", re.IGNORECASE
)


def _period_hint(question):
    matches = list(_PERIOD.finditer(question))
    if len(matches) > 1:
        raise ValueError("Choose one reporting period at a time.")
    if not matches:
        recent = _RECENT.search(question)
        return ("previous", recent) if recent else ("none", None)
    m = matches[0]
    if m["start"]:
        return "calendar", m
    if m["day"]:
        return m["day"].lower(), m
    if m["ytd"]:
        return "ytd", m
    if m["when"].lower() in {"this", "current"}:
        return "current", m
    return (
        "rolling" if m["unit"].lower() == "day" and m["count"] and not m["complete"] else "previous"
    ), m


def _named_edges(m):
    """Map each bound to a date literal and its inclusion word, if given."""
    if not m["start"]:
        return {}
    operator = " ".join((m["operator"] or "").lower().split())
    connector = " ".join((m["connector"] or "").lower().split())
    prefix = m.string[: m.start()].rstrip()
    if re.search(rf"\b(?:{_UPPER}|{_LOWER})$", prefix, re.IGNORECASE) or (
        m["between"] and operator
    ):
        raise ValueError("Use one direction for each date boundary.")
    if re.match(
        r"\s+(?:(?:and|or)\s+)?(?:through|until|after|before|since|to)\s*[.?!]?\s*$",
        m.string[m.end() :],
        re.IGNORECASE,
    ):
        raise ValueError("Complete the date range.")
    if operator and re.fullmatch(_UPPER, operator):
        if m["end"] or (m["intro"] or "").lower() == "from":
            raise ValueError("Specify a start date before the upper bound.")
        return {"end": ("start", "operator", operator)}
    if m["end"] and (operator or connector):
        return {
            "start": ("start", "operator" if operator else "intro", operator),
            "end": ("end", "connector", connector),
        }
    if operator:
        return {"start": ("start", "operator", operator)}
    return {}


def _named_questions(m):
    edges = _named_edges(m)
    days = {}
    for literal, _, _ in edges.values():
        match = _DAY_LITERAL.match(m[literal])
        if match:
            day = str(int(match[1]))
            days[day] = f"Day {day}"
    result = {}
    for side, (literal, _, _) in edges.items():
        if len(days) > 1 and _DAY_LITERAL.match(m[literal]):
            result[side + "_day"] = (
                f"Which day of the month is written for the {side} date? Use the literal before adjusting boundaries.",
                days,
            )
        result[side + "_inclusion"] = (
            (
                f"Does the {side} date belong to the report? From, since, through and on or "
                "before include the date. Before, after, until and through the day before exclude it."
            ),
            _INCLUSION,
        )
    return result


def _named_result(m, today, answers, choices, add):
    edges = _named_edges(m)
    if not edges:
        return _bounds(m, today)
    year = re.search(r"\b\d{4}\b", m[0])
    year = int(year[0]) if year else today.year
    batch = _named_questions(m)
    bounds = {"start": None, "end": None}
    for side, (literal, operator, word) in edges.items():
        first, stop = _calendar(m[literal].lower(), year)
        if side + "_day" in batch:
            day = add(
                side + "_day",
                side.capitalize() + " day",
                str(first.day),
                "Use the day written in the date, before applying the inclusion rule.",
                group=literal,
                kind="number",
            )
            first = first.replace(day=int(day))
            stop = first + _DAY
        key = side + "_inclusion"
        include = (
            "exclusive"
            if word in {"before", "after", "until", "through the day before"}
            else "inclusive"
        )
        if word == "up to" and key not in choices:
            answer = answers.get(key, {})
            include = answer.get("choice")
            confidence = answer.get("confidence")
            if include not in _INCLUSION or (confidence is not None and confidence < 0.55):
                raise ValueError(
                    "Use ‘through’ to include the last date or ‘before’ to exclude it."
                )
        selected = add(
            key,
            side.capitalize() + " boundary",
            include,
            "Apply the date phrase before converting the final day to a DuckDB upper bound.",
            group=operator if m[operator] else literal,
        )
        if side == "start":
            bounds[side] = first if selected == "inclusive" else stop
        else:
            bounds[side] = stop if selected == "inclusive" else first
    return bounds["start"], bounds["end"]


def period_questions(question, today):
    """A choice batch for time filters. Literal dates stay out of model-generated SQL."""
    hint, match = _period_hint(question)
    options = dict(_PERIODS)
    if hint != "calendar":
        options.pop("calendar")
    questions = {
        "period": (
            (
                f"Today is {today.isoformat()}. What dates restrict the report? Ignore grouping "
                "and ranking. A breakdown by month alone uses all dates. Last or previous weeks, "
                "months, quarters and years are completed periods. Last N days includes today."
            ),
            options,
        )
    }
    if hint in {"current", "previous"}:
        questions["unit"] = (
            "Which calendar unit defines the time filter? Ignore grouping.",
            _UNITS,
        )
    if hint in {"previous", "rolling"} and match.re is _PERIOD:
        count = _count(match)
        if count > 1:
            questions["count"] = (
                "How many periods does the time filter request? Ignore top or bottom limits.",
                {"1": "One period", str(count): f"{count} periods"},
            )
    if hint == "rolling":
        questions["boundary"] = (
            "Which day ends this rolling window? Include today unless the request excludes it.",
            _BOUNDARY,
        )
    if hint == "calendar":
        questions.update(_named_questions(match))
    return questions


def _iso_bound(value):
    if value == "":
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Enter a date as YYYY-MM-DD.")
    return date.fromisoformat(value)


def period_result(question, today, answers, choices):
    """Recompile from saved decisions, never calling a model. UI end dates are inclusive."""
    hint, match = _period_hint(question)
    if match and match.re is _PERIOD:
        # Apply the same validity checks as extract_period before using typed literals.
        extract_period(question, today)
    questions = period_questions(question, today)
    steps = []

    def add(key, label, value, reason, *, options=None, group=None, kind=None):
        answer = answers.get(key, {})
        supplied = key in choices
        if supplied:
            value = choices[key]
        if options is None:
            options = questions.get(key, ("", {}))[1]
        if supplied and kind is None and (not isinstance(value, str) or value not in options):
            raise ValueError(f"Choose a valid {label.lower()}.")
        if kind == "number" and (
            not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*", value)
        ):
            raise ValueError("Enter a positive whole period count.")
        source = "rule"
        if supplied:
            source = "user"
            reason = "Applied your edit to the saved report."
        elif key in questions and answer.get("choice") == value:
            source = "jev"
        span = []
        if match and not (kind == "date" and not value):
            name = group if group and match.groupdict().get(group) else 0
            span = [list(match.span(name))]
        steps.append(
            {
                "key": key,
                "label": label,
                "selected": value or None,
                "options": dict(options),
                "scores": dict(answer.get("probabilities") or {}),
                "source": source,
                "reason": reason,
                "spans": span,
                "editable": True,
                "status": "selected",
            }
        )
        if kind is not None:
            steps[-1]["kind"] = kind
        return value

    if match and match.re is _RECENT:
        # "Latest month" can refer to a partial or a completed month.
        picked = answers.get("period", {}).get("choice")
        if picked in {"current", "previous"}:
            hint = picked
    explanation = {
        "none": "No time filter was requested. A time breakdown alone keeps all dates.",
        "calendar": "Resolve the named dates and apply the requested boundaries.",
        "current": "Start at the current calendar boundary and include today.",
        "previous": "Use full calendar periods ending before the current period.",
        "rolling": "Count consecutive days backwards from the selected last day.",
        "today": "Include today's records only.",
        "yesterday": "Include the previous day's records only.",
        "ytd": "Start on January 1 and include today.",
    }
    mode = add("period", "Reporting period", hint, explanation[hint])
    try:
        start = end = None
        if mode == "calendar":
            start, end = _named_result(match, today, answers, choices, add)
        elif mode in {"today", "yesterday"}:
            start = today if mode == "today" else today - _DAY
            end = start + _DAY
        elif mode == "ytd":
            start, end = date(today.year, 1, 1), today + _DAY
        elif mode in {"current", "previous", "rolling"}:
            count = 1
            unit = "day"
            through_today = False
            if mode != "rolling":
                literal = match["unit"] if match else None
                unit = add(
                    "unit",
                    "Calendar unit",
                    literal.lower() if literal else "month",
                    "Weeks start on Monday. Calendar quarters begin in January, April, July and October.",
                    options=_UNITS,
                    group="unit",
                )
            if mode != "current":
                stated = match and match.re is _PERIOD and match["count"]
                initial = _count(match) if stated else 1
                count = int(
                    add(
                        "count",
                        "Days" if mode == "rolling" else "Period count",
                        str(initial),
                        "A count in the date phrase sets the duration, independent of ranking.",
                        group="count",
                        kind="number",
                    )
                )
            if mode == "rolling":
                through_today = (
                    add(
                        "boundary",
                        "Last day",
                        _boundary(match) if match and match.re is _PERIOD else "today",
                        "Rolling windows include today by default.",
                        options=_BOUNDARY,
                        group="boundary",
                    )
                    == "today"
                )
            start, end = _relative(today, unit, count, mode == "current", through_today)
        bounds = []
        edges = _named_edges(match) if mode == "calendar" else {}
        for key, label, day in (
            ("start", "Start date", start),
            ("end", "End date", end - _DAY if end else None),
        ):
            selected = add(
                key,
                label,
                day.isoformat() if day else None,
                "This date is included in the report." if day else "No date boundary.",
                group=edges[key][0] if key in edges else key,
                kind="date",
            )
            bounds.append(_iso_bound(selected) if selected is not None or key in choices else None)
        start, last = bounds
        end = last + _DAY if last else None
    except OverflowError as error:
        raise ValueError("Date range is out of bounds.") from error
    if start and end and start >= end:
        raise ValueError("The end of the reporting period precedes the start.")
    return start, end, steps
