"""Turn a sequence of requested numeric intervals into filtered counts."""

import re
from dataclasses import dataclass, replace
from decimal import Decimal
from itertools import pairwise, permutations

from .algebra import InvalidPlan, Output, Plan, literal_sql, numeric, temporal
from .literals import _QUOTED, Literal
from .ranges import _numbers_for
from .report import Report
from .schema import _words

_NUMBER = r"[+-]?\d{1,12}(?:\.\d{1,8})?"
_INTERVAL = re.compile(
    rf"(?<![\w.+-])(?:(?P<cmp>at most|up to|under|below|less than|at least|over|above|more than|>=|<=|>|<)\s*(?P<n>{_NUMBER})"
    rf"|(?P<low>{_NUMBER})\s*(?:[–—-]|to|through)\s*(?P<high>{_NUMBER}))(?!\w|\.\d|\s*(?:%|percent\b))"
)
_LINK = re.compile(r"\s*(?:,\s*(?:and\s+)?|and\s+|;\s*)")
_COUNT = re.compile(r"\b(?:counts?|numbers? of|how many|frequency|histogram)\b")
_PREFIX = re.compile(
    r"\b(?:first|leading) (\d{1,4}) (?:characters?|letters?|digits?) of (?:the )?([^,.;?!]{1,80})"
)
_DELTA = re.compile(r"\bminus\b|\s[-−]\s")


@dataclass(frozen=True)
class Interval:
    low: Decimal | None
    high: Decimal | None
    closed: bool

    def test(self, expression):
        if self.low is None:
            return f"{expression} {'<=' if self.closed else '<'} {self.high}"
        if self.high is None:
            return f"{expression} {'>=' if self.closed else '>'} {self.low}"
        return f"{expression} BETWEEN {self.low} AND {self.high}"


def _band(m):
    if m["low"]:
        return Interval(Decimal(m["low"]), Decimal(m["high"]), True)
    value = Decimal(m["n"])
    if m["cmp"] in {"at most", "up to", "under", "below", "less than", "<=", "<"}:
        return Interval(None, value, m["cmp"] in {"at most", "up to", "<="})
    return Interval(value, None, m["cmp"] in {"at least", ">="})


def ranges(text):
    """Keep a single ascending disjoint list, separate from unrelated numeric filters."""
    groups = []
    for match in _INTERVAL.finditer(text):
        if not groups or not _LINK.fullmatch(text[groups[-1][-1].end() : match.start()]):
            groups.append([])
        groups[-1].append(match)
    groups = [g for g in groups if len(g) > 1]
    if len(groups) != 1 or len(groups[0]) > 16:
        return
    matches = groups[0]
    bands = tuple(_band(m) for m in matches)
    if any(b.low is not None and b.high is not None and b.low > b.high for b in bands):
        return
    for a, b in pairwise(bands):
        if a.high is None or b.low is None or a.high > b.low:
            return
        if a.high == b.low and a.closed and b.closed:
            return
    return matches[0].start(), matches[-1].end(), bands


@dataclass(frozen=True)
class Prefix:
    source: Output
    length: int
    aggregate = False

    def expr(self, condition=""):
        return f"left({self.source.expr()}, {int(self.length)})"


def _labels(keys, text):
    keys = list(keys)
    for prefix in _PREFIX.finditer(text):
        size = int(prefix[1])
        candidates = []
        phrase = _words(prefix[2])
        for i, key in enumerate(keys):
            if not isinstance(key, Output) or not key.field or key.field.kind != "VARCHAR":
                continue
            terms = _words(key.field.label)
            shared = set(phrase) & set(terms)
            if shared:
                candidates.append((len(shared), i))
        candidates.sort(reverse=True)
        if (
            not size
            or not candidates
            or len(candidates) > 1
            and candidates[0][0] == candidates[1][0]
        ):
            return
        i = candidates[0][1]
        keys[i] = Prefix(keys[i], size)
    return keys


def _overlap(field, words):
    """Match full terms and visible roots of inflected words, ignoring generic id suffixes."""
    return sum(
        1
        for token in _words(field.column)
        if len(token) >= 3
        and token not in {"key", "number"}
        and any(token == w or len(token) >= 4 and w.startswith(token) for w in words)
    )


def _measures(fields, plan, before, after):
    tail = re.split(r"[.;?!]|\b(?:counts?|histogram|how many)\b", before)[-1]
    change = _DELTA.search(tail)
    available = [f for f in fields.values() if f.table == plan.root]
    numbers = [f for f in available if numeric(f.kind)]
    if not change:
        terms = _words(tail) or _words(before)[-6:]
        best = max((_overlap(f, terms) for f in numbers), default=0)
        if best or len(numbers) == 1:
            ranked = [f for f in numbers if _overlap(f, terms) == best]
            for f in ranked[:4]:
                yield f.sql
        return
    left = _words(tail[: change.start()])
    right = _words(tail[change.end() :])
    keys = bool(set(right + left) & {"keys", "key", "id", "ids"})
    units = re.match(r"\s*(day|hour|minute|second)s?\b", after)
    unit = units[1] if units else "day"
    dates = [f for f in available if temporal(f.kind)]
    ordered = []
    for pair in (numbers, dates):
        for x, y in permutations(pair, 2):
            a, b = _overlap(x, left), _overlap(y, right)
            if not a or not b:
                continue
            unit_terms = set(_words(x.column)) & set(_words(y.column)) & set(left + right)
            weight = a + b + len(unit_terms)
            if temporal(x.kind):
                if keys:
                    continue
                expression = f"date_diff('{unit}', {y.sql}, {x.sql})"
                weight += int(bool(units))
            else:
                expression = f"({x.sql} - {y.sql})"
            ordered.append((weight, expression))
    # Prefer two endpoints with a shared unit, e.g. start/end date, over
    # columns with only a common table or entity name.
    if ordered:
        best = max(score for score, _ in ordered)
        for score, expr in sorted(ordered, key=lambda v: -v[0])[:5]:
            if score == best:
                yield expr


def _filters(plan, other, bands):
    endpoints = {n for band in bands for n in (band.low, band.high)}
    tests = []
    for test in plan.tests:
        if test.scope != "where":
            return
        if isinstance(test.value, Literal) and test.value.kind == "number":
            n = literal_sql(test.value)
            if Decimal(n) in endpoints and not re.search(
                r"(?<![.\d])" + re.escape(n) + r"(?!\d|\.\d)", other
            ):
                continue
            # A native scalar vote may identify one endpoint of an explicit
            # range. Require the field and value to match the same interval.
            options = [
                s
                for s in _numbers_for(test.field, other)
                if " BETWEEN " in s and n in s.rsplit(" BETWEEN ", 1)[1].split(" AND ")
            ]
            if len(options) == 1:
                tests.append(options[0])
                continue
        tests.append(test.sql())
    return [("where", sql) for sql in dict.fromkeys(tests)]


def candidates(fields, raw, question):
    """Use the native Jev roles for dimensions, input tests, ordering and join path."""
    text = _QUOTED.sub(" ", question.casefold())
    if not _COUNT.search(text) or not (series := ranges(text)):
        return
    start, end, bands = series
    first = next((plan for plan, _ in raw if isinstance(plan, Plan)), None)
    if (
        not first
        or first.join != "inner"
        or first.combine != "and"
        or any(
            (
                first.distinct,
                first.window,
                first.set_op,
                first.relations,
                first.reduce_by,
                first.having,
                first.rollup,
            )
        )
    ):
        return
    keys = [o for o in first.outputs if not o.aggregate]
    measures = first.outputs[len(keys) :]
    if (
        tuple(keys) != first.outputs[: len(keys)]
        or len(measures) < 2
        or any(o.op != "count" or o.field is not None for o in measures)
        or len(keys) + len(bands) > 32
        or any(i > len(keys) + len(bands) for i, _ in first.order)
    ):
        return
    labels = _labels(keys, text)
    try:
        common = _filters(first, text[:start] + " " + text[end:], bands)
    except InvalidPlan:
        return
    if labels is None or common is None:
        return
    outputs = (*labels, *(Output(None, "count") for _ in bands))
    base = replace(first, outputs=outputs, tests=())
    for expr in _measures(fields, first, text[:start], text[end:]):
        filters = [
            *common,
            *((f"o{i}", band.test(expr)) for i, band in enumerate(bands, len(keys) + 1)),
        ]
        yield Report(base, tuple(filters), False, (), False), {"interval_counts": len(bands)}
