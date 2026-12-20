"""Complete alternatives for a single predicate slot of a staged SELECT."""

import re
from itertools import islice, pairwise

from beak.periods import _PERIOD

from .algebra import numeric
from .literals import _ISO, _QUOTED, _numbers, filter_text
from .ranges import _decimal, _numbers_for
from .report_filters import _TOKEN, Categories, category_lists
from .text_predicates import _clauses

_LINK = re.compile(r"\s*(?:,\s*(?:or\s+)?|or\s+)(?:between\s+|from\s+)?")
_GROUP = re.compile(
    r"\b(?:groups?|counts?|number|totals?|sums?|averages?|means?|medians?|minimum|maximum|distinct)\b"
    r"|\b(?:having|keep(?:ing)?|retain(?:ing)?|with)\s+(?:only\s+)?(?:(?:between|from)\s+)?$"
)


def _intervals(text):
    # Mask quoted values and dates before recognizing dashes as range links.
    clean = _PERIOD.sub(";", _ISO.sub(";", _QUOTED.sub(";", filter_text(text))))
    clean = re.sub(r"(?<=\d)\s*[-–—]\s*(?=\d)", " to ", clean)
    chains = []
    for (a, x), (b, y) in pairwise(_numbers(clean)):
        link = clean[a.end() : b.start()].strip()
        between = link == "and" and re.search(r"\bbetween\s*$", clean[: a.start()])
        if not between and link not in ("to", "through", "-", "–", "—"):
            continue
        if a["percent"] and not b["percent"]:
            continue
        if b["percent"] and not a["percent"]:
            x /= 100
        if not chains or not _LINK.fullmatch(clean[chains[-1][-1][1] : a.start()]):
            chains.append([])
        chains[-1].append((a.start(), b.end(), x, y))
    for chain in chains[:8]:
        if len(chain) > 6:
            continue
        start, end = chain[0][0], chain[-1][1]
        if len(chain) > 1 and not re.search(r"\bor\b", clean[start:end]):
            continue
        if re.match(r"\s*(?:exclusive\w*|of\b|times\b)", clean[end:]):
            continue
        intervals = [(x, y) for _, _, x, y in chain]
        if any(x > y for x, y in intervals) or any(
            a[1] >= b[0] for a, b in pairwise(sorted(intervals))
        ):
            continue
        pairs = [(_decimal(x), _decimal(y)) for x, y in intervals]
        if all(lo and hi for lo, hi in pairs):
            yield clean[:start], clean[start : chain[0][1]], pairs


def _numeric(expr, text, field=None):
    for prefix, first, pairs in _intervals(text):
        # Adjacent alternatives may omit the field after its first mention.
        terms = [f"{expr} BETWEEN {lo} AND {hi}" for lo, hi in pairs]
        clause = re.split(r"[,;!?]|\.(?!\d)|\b(?:and|where|whose|for)\b", prefix)[-1]
        if field:
            if len(terms) < 2 or terms[0] not in _numbers_for(field, clause + first):
                continue
        elif not _GROUP.search(clause):
            continue
        yield terms[0] if len(terms) == 1 else "(" + " OR ".join(terms) + ")"


def _categories(field, items, text):
    if any(c.negative or c.op != "eq" for c in _clauses(text, items)):
        return  # Pattern and exclusion tests already have dedicated menus.
    known = {v.casefold() for v in field.terms}
    labels = {
        v.value.casefold(): v.value
        for v in items
        if v.kind == "text" and (v.quoted or v.value.isupper() or v.value.casefold() in known)
    }

    def label(m):
        # Preserve quoted phrases and code spelling. Mask prose that could be
        # mistaken for the last element after a comma introducing a new clause.
        word = m[m.lastindex] if m.lastindex else m[0]
        if word not in labels:
            return word if word in ("or", "and") else ";"
        if m.lastindex:
            return m[0][0] + labels[word] + m[0][-1]
        return '"' + labels[word] + '"' if len(word) == 1 else labels[word]

    for group in islice(category_lists(_TOKEN.sub(label, text)), 6):
        if len(group.names) > 1 and all(
            v.casefold() in labels and "\x00" not in v for v in group.names
        ):
            exact = Categories(group.names, tuple((name.lower(),) for name in group.names))
            yield exact.predicate(field, "where")[1]


def rows(field, items, text):
    """Supply whole row restrictions before the ordinary one-bound options."""
    if numeric(field.kind):
        # A previous SELECT's aggregate becomes an ordinary numeric column.
        summary = re.match(r"stage_\d+_", field.table) and re.match(
            r"(?:count|unique|avg|sum|min|max|median)_\d+_", field.column
        )
        yield from _numeric(field.sql, text, None if summary else field)
    elif field.kind == "VARCHAR":
        yield from _categories(field, items, text)


def having(out, text):
    """Use the completed aggregate expression without changing the projection."""
    if out.aggregate and (out.op in {"count", "unique"} or numeric(out.field.kind)):
        yield from _numeric(out.expr(), text)
