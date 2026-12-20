"""Additional calendar and numeric predicate choices. Inputs come only from schema and text."""

import re
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from itertools import pairwise

from beak.periods import _COUNTS, _MONTH, _MONTHS, _PERIOD

from .algebra import COMPARISONS, InvalidPlan, Test, literal_sql, numeric, temporal
from .literals import _BOUNDS, _ISO, _QUOTED, Literal, _numbers
from .schema import _words

_YEAR = re.compile(r"\b(?:19|20|21)\d{2}\b")
_LINK = re.compile(r"\s*(?:,\s*(?:and|or)?|and|or)\s*")
_RANGE = re.compile(r"\s*(?:to|through|until|[-–—])\s*")
_LO = re.compile(r"(>=?|at least|more than|greater than|over|above)\s*$")
_HI = re.compile(r"\s*(?:,\s*|and |but )?(<=?|no more than|at most|less than|under|below)\s*")
_UNITS = {"year", "quarter", "month", "day"}
# Common component names in date dimensions. A day of year or week
# cannot stand in for a day of month when constructing a date key.
_COMPONENTS = {
    ("quarter", "of", "year"): "quarter",
    ("month", "of", "year"): "month",
    ("day", "of", "month"): "day",
}
_INITIALS = {"".join(w[0] for w in part): unit for part, unit in _COMPONENTS.items()}
_MILLIS = {
    unit: scale
    for scale, names in (
        (1, "ms msec msecs millisecond milliseconds"),
        (1_000, "s sec secs second seconds"),
        (60_000, "min mins minute minutes"),
        (3_600_000, "h hr hrs hour hours"),
        (86_400_000, "d day days"),
    )
    for unit in names.split()
}
_DURATION_NAMES = {
    "duration",
    "length",
    "elapsed",
    "latency",
    "delay",
    "wait",
    "waiting",
    "runtime",
    "downtime",
    "uptime",
    "lag",
    "timeout",
    "turnaround",
    "interval",
    "response",
    "processing",
}
_TIME_UNIT = "(?:" + "|".join(_MILLIS) + r")\b"
_AFTER_NUMBER = re.compile(r"[\s-]*(" + _TIME_UNIT + ")")
_DURATION_BOUND = re.compile(
    rf"(?:(?P<ge>{_BOUNDS['ge']}|no shorter than|not less than|greater than or equal to)"
    rf"|(?P<le>{_BOUNDS['le']}|no longer than|not more than|not over|less than or equal to)"
    r"|(?P<ne>!=|<>|not equal to)"
    rf"|(?P<gt>{_BOUNDS['gt']}|longer than)"
    rf"|(?P<lt>{_BOUNDS['lt']}|shorter than)"
    r"|(?P<eq>exactly|equals?(?: to)?|==?))\s*$"
)
_OFFSET = re.compile(
    r"\s+(?:ago|before|after|earlier|later|prior|apart|old|from|since|until|through|"
    r"starting|ending|preceding|following|ahead|in advance|per)\b"
)


def _calendar(field):
    """Identify conventional integer calendar components and their role prefixes."""
    words = _words(field.column)
    if not numeric(field.kind) or not words:
        return None
    if words[-1] in {"num", "number"}:
        words.pop()
    if tuple(words[-3:]) in _COMPONENTS:
        return tuple(words[:-3]), _COMPONENTS[tuple(words[-3:])]
    if words and words[-1] in _INITIALS:
        return tuple(words[:-1]), _INITIALS[words[-1]]
    if words and words[-1] in _UNITS:
        return tuple(words[:-1]), words[-1]
    return None


def _selection(col, values):
    values = sorted(set(values))
    if len(values) == 1:
        return f"{col} = {values[0]}"
    if values[-1] - values[0] == len(values) - 1:
        return f"{col} BETWEEN {values[0]} AND {values[-1]}"
    return f"{col} IN ({', '.join(map(str, values))})"


def _attribute_mentions(words):
    """Recognize inflected field names and sufficiently long stem abbreviations."""
    stems = []
    for word in words:
        stem = re.escape(word.removesuffix("s"))
        stems.append(stem + "s?")
        if len(word) >= 4 and word.isalpha():
            stems.append(stem.removesuffix("e") + r"(?:ed|ing)")
        # Prefixes on abbreviated keys often omit the end of the noun.
        # A match is only a proposed menu entry, never a committed filter.
        if len(word) >= 6 and word.isalpha():
            stems.append(stem + r"[a-z]{1,6}")
    return re.compile(r"\b(?:" + "|".join(stems) + r")\b")


def _numbers_for(field, text):
    # Never pool unrelated numbers, e.g. a date, a price and a ranking limit.
    tokens = _words(field.column)
    words = [w for w in tokens if len(w) > 1 and w not in {"id", "key", "number"}] or tokens
    mentions = _attribute_mentions(words)
    if not words or not mentions.search(text):
        return
    clean = _PERIOD.sub(" ", _ISO.sub(" ", text))
    clean = re.sub(r"(?<=\d)[-–—](?=\d)", " to ", clean)
    matches = list(_numbers(clean))
    for i, (left, right) in enumerate(pairwise(matches)):
        (a, x), (b, y) = left, right
        prefix = clean[matches[i - 1][0].end() if i else 0 : a.start()]
        prefix = re.split(r"[,;]|\b(?:where|whose|with|if|when|and|but|for)\b", prefix)[-1]
        hits = list(mentions.finditer(prefix))
        if not hits:
            continue
        # An intervening attribute before a range can change its subject,
        # e.g. "assets weighing 3 to 5" constrains weight, not the asset ID.
        tail = prefix[hits[-1].end() :]
        if re.search(r"\b[a-z]{3,}(?:ed|ing)\b", tail):
            continue
        link = clean[a.end() : b.start()]
        lower, upper = _LO.search(prefix), _HI.fullmatch(link)
        between = re.search(r"\bbetween\s*$", prefix) and link.strip() == "and"
        if between or _RANGE.fullmatch(link) or (lower and upper):
            if b["percent"] and not a["percent"]:
                x /= 100
            if x > y:
                continue
            lo, hi = (_decimal(v) for v in (x, y))
            if not lo or not hi:
                continue
            strict_lo = lower and lower[1] not in (">=", "at least")
            strict_hi = link.strip() == "until" or (
                upper and upper[1] not in ("<=", "at most", "no more than")
            )
            if strict_lo or strict_hi:
                yield f"({field.sql} {'>' if strict_lo else '>='} {lo} AND {field.sql} {'<' if strict_hi else '<='} {hi})"
            else:
                yield f"{field.sql} BETWEEN {lo} AND {hi}"
        elif _LINK.fullmatch(link):
            values = [_decimal(x)]
            for (a, _), (b, y) in pairwise(matches[i:]):
                if not _LINK.fullmatch(clean[a.end() : b.start()]):
                    break
                values.append(_decimal(y))
            if 2 <= len(values) <= 20 and all(values):
                neg = "NOT " if re.search(r"\b(?:except|excluding|not|neither)\b", prefix) else ""
                yield f"{field.sql} {neg}IN ({', '.join(values)})"


def _decimal(value):
    try:
        return literal_sql(Literal("Bound", "number", format(value, "f")))
    except InvalidPlan:
        return None


def _duration_scale(field):
    """A unit alone could be part of a clock, date, timestamp or rate."""
    words = set(_words(field.column))
    if not numeric(field.kind) or not words & _DURATION_NAMES:
        return None
    if words & {
        "date",
        "calendar",
        "clock",
        "timestamp",
        "epoch",
        "per",
        "rate",
        "year",
        "month",
        "week",
        "midnight",
        "since",
        "until",
    }:
        return None
    units = {_MILLIS[w] for w in words if w in _MILLIS}
    return units.pop() if len(units) == 1 else None


def _durations(text):
    """Read a quantity, optionally composed of decreasing units like 1 h 30 min."""
    previous = None
    for match, value in _numbers(text):
        if value < 0 or match["percent"] or re.search(r"[$£€]", match[0]) or not _decimal(value):
            continue
        unit = _AFTER_NUMBER.match(text, match.end())
        if not unit:
            continue
        scale = _MILLIS[unit[1]]
        amount = Fraction(value) * scale
        start = match.start()
        if previous:
            a, b, total, last = previous
            if scale < last and text[b:start].strip() in {"", "and"}:
                start, amount = a, total + amount
            else:
                yield a, b, total
        previous = start, unit.end(), amount, scale
    if previous:
        yield previous[:3]


def _duration_value(exact):
    value = Decimal(exact.numerator) / exact.denominator
    if Fraction(value) == exact:
        return _decimal(value)
    # Keep non-terminating ratios as such rather than rounding a cutoff.
    top = _decimal(Decimal(exact.numerator))
    bottom = _decimal(Decimal(exact.denominator))
    return f"({top} / {bottom})" if top and bottom else None


def duration_constraints(field, text):
    """Convert explicit time bounds to a numeric field's stated storage unit."""
    scale = _duration_scale(field)
    if scale is None:
        return
    text = _ISO.sub(";", _QUOTED.sub(";", text.casefold()))
    text = re.sub(r"\bhalf an?\s+(?=" + _TIME_UNIT + ")", "0.5 ", text)
    text = re.sub(r"\ban?\s+(?=" + _TIME_UNIT + ")", "one ", text)
    text = re.sub(r"(?<=\d)(?=" + _TIME_UNIT + ")", " ", text)
    lower = None
    for start, end, millis in _durations(text):
        suffix = text[end:]
        if _OFFSET.match(suffix):
            continue
        cue = _DURATION_BOUND.search(text, max(0, start - 64), start)
        if cue:
            if cue[0][0].isalpha() and cue.start() and text[cue.start() - 1].isalnum():
                continue
            op = cue.lastgroup
        elif re.match(r"\s+or (?:longer|more)\b", suffix):
            op = "ge"
        elif re.match(r"\s+or (?:shorter|less|fewer)\b", suffix):
            op = "le"
        else:
            continue
        if rhs := _duration_value(millis / scale):
            check = f"{field.sql} {COMPARISONS[op]} {rhs}"
            if lower and cue and op in {"lt", "le"}:
                stop, previous = lower
                if text[stop : cue.start()].strip(" ,") in {"and", "but"}:
                    yield f"({previous} AND {check})"
            lower = (end, check) if op in {"gt", "ge"} else None
            yield check


def _windows(items, text):
    """Resolve a fixed-length date window with explicit start/end inclusion."""
    dates = [date.fromisoformat(v.value) for v in items if v.kind == "date"]
    if len(dates) != 1:
        return
    anchor = dates[0]
    for match, n in _numbers(text):
        if n != int(n) or not 1 <= n <= (date.max - date.min).days:
            continue
        suffix = text[match.end() :]
        unit = re.match(r"[ -]*days?\b(?: (?:period|window|span))?\s*", suffix)
        if not unit:
            continue
        after = suffix[unit.end() :]
        edge = re.match(
            r"(starting|beginning|from|after|following|ending|through|before|preceding)\b", after
        )
        if not edge:
            edge = re.search(
                r"\b(starting|beginning|from|ending|through)\b[^.?!]*\bfor\s*$",
                text[: match.start()],
            )
        if not edge:
            continue
        try:
            length = timedelta(days=int(n))
            if edge[1] in {"ending", "through", "before", "preceding"}:
                end = anchor + timedelta(days=int(edge[1] in {"ending", "through"}))
                start = end - length
            else:
                start = anchor + timedelta(days=int(edge[1] in {"after", "following"}))
                end = start + length
            yield Literal("Window", "period", "", start, end)
        except OverflowError:
            continue


def _parts(text):
    """Identify connected lists/ranges of units and recurring calendar slices."""
    years = list(dict.fromkeys(int(m[0]) for m in _YEAR.finditer(_ISO.sub(" ", text))))
    if len(years) == 2:
        a, b = years
        if a < b and re.search(rf"\b(?:between {a} and|{a}\s*(?:to|through|[-–—]))\s*{b}\b", text):
            years = list(range(a, b + 1))
    parts = {}
    if years:
        parts["year"] = years
    for kind, maximum, pattern in [
        ("month", 12, rf"\b(?:{_MONTH})\b"),
        ("quarter", 4, r"\bq[1-4]\b"),
    ]:
        matches = list(re.finditer(pattern, text))
        if matches:
            values = [
                int(m[0][1])
                if kind == "quarter"
                else next(i for i, name in enumerate(_MONTHS, 1) if name.startswith(m[0][:3]))
                for m in matches
            ]
            if len(values) == 2:
                a, b = values
                link = text[matches[0].end() : matches[1].start()]
                prior = text[: matches[0].start()]
                if _RANGE.fullmatch(link) or (link.strip() == "and" and prior.endswith("between ")):
                    values = [
                        i for i in range(1, maximum + 1) if (i - a) % maximum <= (b - a) % maximum
                    ]
            parts[kind] = values
        edge = re.search(rf"\b(first|last|final) (\w+) {kind}s?\b", text)
        if edge:
            n = int(edge[2]) if re.fullmatch(r"\d{1,2}", edge[2]) else _COUNTS.get(edge[2], 0)
            if 1 <= n <= maximum:
                start = 1 if edge[1] == "first" else maximum - n + 1
                parts[kind] = range(start, start + n)
        numbered = re.search(
            rf"\b{kind}s?\s+([1-9]|1[0-2])\b(?:\s*(?:to|through|[-–—])\s*(\d{{1,2}})\b)?", text
        )
        if numbered and 1 <= int(numbered[1]) <= int(numbered[2] or numbered[1]) <= maximum:
            parts[kind] = range(int(numbered[1]), int(numbered[2] or numbered[1]) + 1)
    for i, word in enumerate(("first", "second", "third", "fourth"), 1):
        if re.search(rf"\b{word} quarter\b", text):
            parts["quarter"] = [i]
        if i <= 2 and re.search(rf"\b{word} half\b", text):
            parts["month"] = range(1 + (i - 1) * 6, 1 + i * 6)
    return parts


def _date_key(col, span, *, months=False):
    def compact(day):
        if months:
            return day.year * 100 + day.month
        return day.year * 10000 + day.month * 100 + day.day

    terms = []
    if span.start:
        terms.append(f"{col} >= {compact(span.start)}")
    if span.end:
        terms.append(f"{col} < {compact(span.end)}")
    if terms:
        yield "(" + " AND ".join(terms) + ")"


def _date_choices(items, text):
    """Do not interpret explicit date bounds as recurring month filters."""
    windows = list(_windows(items, text))
    if windows:
        return windows, {}
    spans = [i for i in items if i.kind == "period"]
    if (
        _ISO.search(text)
        or any(v.kind == "date" for v in items)
        or any(not s.start or not s.end for s in spans)
    ):
        return spans, {}
    years = set(_YEAR.findall(text))
    if len(years) > 1 and len(spans) == 1:
        a, b = spans[0].start, spans[0].end
        if a and b and (a.month != 1 or b.month != 1):
            return spans, {}
    return spans, _parts(text)


def _extras(field, items, text):
    col = field.sql
    if temporal(field.kind):
        ordinary = {Test(field, "eq", i).sql() for i in items if i.kind == "period"}
        spans, parts = _date_choices(items, text)
        for span in spans:
            predicate = Test(field, "eq", span).sql()
            if predicate not in ordinary:
                yield predicate
        years = parts.get("year")
        for kind in ("quarter", "month"):
            if kind not in parts:
                continue
            sub = _selection(f"{kind}({col})", parts[kind])
            if years:
                yield f"({_selection(f'year({col})', years)} AND {sub})"
            if (
                kind != "month"
                or len(parts[kind]) > 1
                or _MONTHS[next(iter(parts[kind])) - 1] not in text
            ):
                yield sub
        if years and len(years) > 1:
            yield _selection(f"year({col})", years)
        days = [literal_sql(i) for i in items if i.kind == "date"]
        if (
            len(days) >= 2
            and re.search(r"\b(?:or|either|in)\b", text)
            and not re.search(r"\b(?:between|through|until|to)\b", text)
        ):
            yield f"CAST({col} AS DATE) IN ({', '.join(days)})"
    elif numeric(field.kind):
        yield from duration_constraints(field, text)
        if "yyyymmdd" in field.column.casefold():
            for span in _date_choices(items, text)[0]:
                yield from _date_key(col, span)
        elif role := _calendar(field):
            part = _date_choices(items, text)[1].get(role[1])
            if part and (
                len(part) > 1
                or (
                    role[1] != "year"
                    and not any(v.kind == "number" and v.value == str(part[0]) for v in items)
                )
            ):
                yield _selection(col, part)
        yield from _numbers_for(field, text)


def extra_constraints(field, items, text):
    """Offer combined typed tests before the ordinary single-bound menu."""
    masked = _QUOTED.sub(" ", text)
    if temporal(field.kind) or numeric(field.kind):
        yield from dict.fromkeys(_extras(field, items, masked))


def composite_constraints(fields, items, text):
    """Attach each composite once, to its year field. Never mix tables or date roles."""
    components = {}
    for key, field in fields.items():
        if role := _calendar(field):
            prefix, kind = role
            group = components.setdefault((field.table, prefix), {})
            # Ambiguous roles must not silently depend on catalog column order.
            group[kind] = (key, field.sql) if kind not in group else None
    if not components:
        return {}
    text = _QUOTED.sub(" ", text)
    spans, parts = _date_choices(items, text)
    result = {}
    for members in components.values():
        group = {k: v for k, v in members.items() if v is not None}
        if "year" not in group or len(group) < 2:
            continue
        key, year = group["year"]
        tests = []
        if "month" in group and not parts:
            month = group["month"][1]
            for span in spans:
                if all(v is None or v.day == 1 for v in (span.start, span.end)):
                    tests.extend(
                        _date_key(f"(CAST({year} AS BIGINT)*100 + {month})", span, months=True)
                    )
                elif "day" in group:
                    compound = f"(CAST({year} AS BIGINT)*10000 + CAST({month} AS BIGINT)*100 + {group['day'][1]})"
                    tests.extend(_date_key(compound, span))
        if "year" in parts:
            for kind in ("quarter", "month"):
                if not parts.get(kind):
                    continue
                units = parts[kind]
                if kind in group:
                    col = group[kind][1]
                elif kind == "quarter" and "month" in group:
                    col = group["month"][1]
                    units = [m for q in units for m in range(3 * q - 2, 3 * q + 1)]
                else:
                    continue
                tests.append(f"({_selection(year, parts['year'])} AND {_selection(col, units)})")
        if tests:
            result[key] = list(dict.fromkeys(tests))
    return result
