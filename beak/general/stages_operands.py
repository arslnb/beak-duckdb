"""Bounded comparisons for numeric fields in composed reports."""

import re
from decimal import Decimal
from itertools import chain, islice, pairwise

from .algebra import COMPARISONS, InvalidPlan, literal_sql, numeric
from .literals import _QUOTED, Literal, _numbers, thresholds

_LIMIT = 160
_ORDER = (">", "<", ">=", "<=")


def _unique(items):
    seen = set()
    for item in items:
        if item not in seen:
            seen.add(item)
            yield item


def _factors(text):
    """Prioritize explicit multipliers over incidental years, ranks and row counts."""
    for pattern, n in ((r"\bhalf\b", "0.5"), (r"\b(?:twice|double)\b", "2")):
        if re.search(pattern, text):
            yield n
    for m, value in _numbers(text):
        if m["percent"] or re.match(r"\s*times\b", text[m.end() :]):
            raw = format(value, "f")
            if "." in raw:
                raw = raw.rstrip("0").rstrip(".")
            try:
                yield literal_sql(Literal("", "number", raw))
            except InvalidPlan:
                continue


def _relative(col, others, text):
    # Keep both ends of a relative range in one choice. Each column gets a
    # single predicate slot, so two independent choices cannot express this.
    for (a, lo), (b, hi) in pairwise(_numbers(text)):
        if not (a["percent"] and b["percent"] and lo < hi):
            continue
        if text[a.end() : b.start()].strip() not in ("to", "through", "–", "—", "-", "and"):
            continue
        try:
            x, y = (literal_sql(Literal("", "number", format(n, "f"))) for n in (lo, hi))
        except InvalidPlan:
            continue
        for other in others:
            yield f"{col} BETWEEN {x} * {other} AND {y} * {other}"
        break

    if not re.search(r"\b(?:deviat\w*|differ\w* by|above or below)\b", text):
        return
    divided = re.search(r"\babsolute (?:deviations?|differences?) (?:divided by|over)\b", text)
    for op, bound in thresholds(text):
        if not 0 < Decimal(bound.value) < 1:
            continue
        for other in others:
            diff = f"({col} - {other})"
            base = f"nullif({other}, 0)"
            ratio = f"abs{diff} / {base}" if divided else f"abs({diff} / {base})"
            yield f"{ratio} {COMPARISONS[op]} {literal_sql(bound)}"
        break


def comparisons(field, ordinary, text, values, operands):
    """Preserve small menus. Reserve space for every operand in wider menus."""
    literals = list(islice(_unique(ordinary), _LIMIT))
    others = list(dict.fromkeys(g.sql for g in operands))
    if not others:
        return literals
    col = field.sql
    factors, extra, preferred = [], [], []
    if numeric(field.kind):
        text = _QUOTED.sub(" ", text)
        factors = list(dict.fromkeys(values))
        preferred = list(islice(_unique(_factors(text)), 4))
        factors.extend(x for x in preferred if x not in factors)
        extra = list(_relative(col, others, text))
    count = len(others) * (len(COMPARISONS) + len(factors) * len(_ORDER))
    if len(literals) + len(extra) + count <= _LIMIT:
        for other in others:
            literals.extend(f"{col} {op} {other}" for op in COMPARISONS.values())
            literals.extend(f"{col} {op} {n} * {other}" for n in factors for op in _ORDER)
        return list(_unique(chain(literals, extra)))

    # With at most 12 operands, six plain comparisons and one full set of
    # scaled inequalities per operand still leave 40 slots for other tests.
    plain = [f"{col} {op} {other}" for op in COMPARISONS.values() for other in others]
    budget = _LIMIT - len(plain) - len(extra)
    reserve = min(4 * len(others), budget) if factors else 0
    prefix = min(len(literals), max(0, budget - reserve))
    # When several explicit ratios compete, include their requested directions
    # before considering other interpretations of the first multiplier.
    explicit = {
        (COMPARISONS[op], n): None
        for op, bound in thresholds(text)
        for n in preferred
        if Decimal(bound.value) == Decimal(n)
    }
    pairs = chain(explicit, ((op, n) for n in [*preferred, *factors] for op in _ORDER))
    scaled = (f"{col} {op} {n} * {other}" for op, n in _unique(pairs) for other in others)
    order = chain(literals[:prefix], plain, extra, scaled, literals[prefix:])
    return list(islice(_unique(order), _LIMIT))
