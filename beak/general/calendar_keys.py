"""Confirm calendar lookups and ground period votes using catalog metadata only."""

import re
from dataclasses import replace

from beak.periods import _PERIOD, extract_period

from .algebra import Field, numeric, temporal
from .choices import ask
from .literals import _QUOTED, Literal
from .ranges import _calendar
from .schema import _words

_UNIT = re.compile(r"\b(?:by|per|each|every)\s+(?:calendar\s+)?(month|quarter|year)\b")
_NUMBERED = re.compile(
    r"\b(?:(?:first|second|third|fourth|1st|2nd|3rd|4th) quarter|"
    r"quarter [1-4]|month (?:[1-9]|1[0-2]))\b(?: (?:of )?((?:19|20|21)\d{2})\b)?"
)
_YEAR_PREFIX = re.compile(r"\b(?:years?|dated|within)\s*(?:is|[=<>:]+)?\s*$")
_LOOKUP_WORDS = {"date", "dates", "day", "days", "calendar"}


def _units(text, today):
    """A bare four-digit number, range of quantities or ranked count is ambiguous."""
    units = set(_UNIT.findall(text))
    for match in _NUMBERED.finditer(text):
        units.add("month" if match[0].startswith("month") else "quarter")
        if match[1]:
            units.add("year")
    for match in _PERIOD.finditer(text):
        start = match["start"]
        if not start:
            continue
        try:
            extract_period(match[0], today)
        except ValueError:
            continue
        if start.isdigit():
            if not (
                match["intro"] in {"in", "during", "for", "on"}
                or (match["intro"] == "from" and not match["end"])
                or match["operator"] in {"since", "before", "after", "until", "through"}
                or _YEAR_PREFIX.search(text[: match.start()])
            ):
                continue
            if re.match(
                r"\s*(?:%|[€£$]|(?:percent|units?|thousand|million|billion|dollars?|euros?|pounds?)\b)",
                text[match.end() :],
            ):
                continue
            units.add("year")
        else:
            if start == "may" and re.match(r"\s+(?:not|be|have|also)\b", text[match.end() :]):
                continue
            units.add("quarter" if start.startswith("q") else "month")
            if re.search(r"\d{4}", start):
                units.add("year")
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", start):
                units.add("day")
    return units


def _covered(table, columns, needed):
    # A DATE or TIMESTAMP is sufficient even if its name is unfamiliar.
    parts = {}
    for name, kind in columns.items():
        if temporal(kind):
            return True
        if role := _calendar(Field(table, name, kind)):
            prefix, unit = role
            parts.setdefault(prefix, set()).add(unit)
    return any(needed <= available for available in parts.values())


def _calendar_columns(edge, columns):
    dates = [name for name, kind in columns.items() if temporal(kind)]
    if not dates:
        return ()
    # Exclude ordinary lookups that happen to have a historical timestamp.
    words = {word for name in columns for word in _words(name)}
    path = [edge.right, *(a for a, _ in edge.pairs), *(b for _, b in edge.pairs)]
    if (
        any(_LOOKUP_WORDS.intersection(_words(name)) for name in path)
        or any(
            _words(name) in (["date"], ["day"], ["full", "date"], ["calendar", "date"])
            for name in dates
        )
        or ("year" in words and words.intersection({"month", "quarter"}))
    ):
        return dates
    return ()


def _year_bounds(test, span):
    """Translate whole-year intervals without comparing a year number to a date."""
    start, end = span.start, span.end
    if any(d and (d.month, d.day) != (1, 1) for d in (start, end)):
        return

    def bound(op, year):
        return replace(test, op=op, value=Literal(str(year), "number", str(year)))

    if start and end:
        if start.year + 1 == end.year:
            return (bound("eq", start.year),)
        if start < end:
            return bound("ge", start.year), bound("lt", end.year)
    elif start:
        return (bound("ge", start.year),)
    elif end:
        return (bound("lt", end.year),)


def _period_field(schema, tree, field):
    # Only follow the actual key the model chose, in the current join path.
    # Multiple dates on an account or product do not establish a calendar.
    targets = set()
    for link in tree:
        edge = link if field.table == link.left else link.reverse()
        if (
            edge.left != field.table
            or len(edge.pairs) != 1
            or edge.pairs[0][0] != field.column
            or not schema.is_lookup(edge)
        ):
            continue
        columns = schema.tables[edge.right]
        for name in _calendar_columns(edge, columns):
            targets.add(Field(edge.right, name, columns[name]))
    if len(targets) == 1:
        return targets.pop()


def _resolve(schema, plan, test):
    span, field = test.value, test.field
    if not (
        isinstance(span, Literal)
        and span.kind == "period"
        and numeric(field.kind)
        and test.op == "eq"
    ):
        return
    role = _calendar(field)
    if not role:
        date_field = _period_field(schema, plan.tree, field)
        if date_field:
            return (replace(test, field=date_field),)
        return

    prefix, unit = role
    if unit == "year" and (bounds := _year_bounds(test, span)):
        if len(bounds) == 1 or plan.combine == "and":
            return bounds
        return

    # A partial year needs a full date of the same role. Never reduce it to
    # its year alone or move it to another timestamp from the same record.
    dates = [
        Field(field.table, column, kind)
        for column, kind in schema.tables[field.table].items()
        if temporal(kind) and tuple(_words(column)) in {(*prefix, "date"), (*prefix, "day")}
    ]
    if len(dates) == 1:
        return (replace(test, field=dates[0]),)


def ground(schema, plan):
    """Keep the original restriction scope, including each conditional count."""
    tests = []
    for test in plan.tests:
        tests.extend(_resolve(schema, plan, test) or (test,))
    return replace(plan, tests=tuple(tests)) if tuple(tests) != plan.tests else plan


def enrich(client, schema, selected, root, request, question, today):
    """Add at most one missing lookup. Leave role selection to the join planner."""
    result = set(selected)
    if root not in result or root not in schema.tables:
        return result
    text = _QUOTED.sub(" ", question).casefold()
    needed = _units(text, today)
    if not needed or _covered(root, schema.tables[root], needed):
        return result
    options = {}
    for edge in schema.edges:
        if edge.left != root or not schema.is_lookup(edge):
            continue
        dates = _calendar_columns(edge, schema.tables[edge.right])
        if not dates:
            continue
        # A timestamp on an unrelated lookup describes the lookup, not
        # necessarily the event. Only skip a genuine selected calendar.
        if edge.right in result:
            return result
        join = " AND ".join(f"{root}.{a}={edge.right}.{b}" for a, b in edge.pairs)
        label = f"{join} (dates on {', '.join(dates[:4])})"
        options.setdefault(edge.right, []).append(label)
    if not options or len(options) > 8:
        return result
    tables = {f"t{i}": name for i, name in enumerate(sorted(options))}
    # Do not forward cached category terms or surrounding context.
    masked = re.sub(r"\d+", "#", _PERIOD.sub("[period]", text))
    state = f"Report: {masked}\nRequested calendar units: {', '.join(sorted(needed))}.\nBase table: {root}."
    task = (
        "Is a missing calendar lookup needed to interpret the event time of the base records? Choose only a direct calendar relationship. Decline for numeric amounts, unrelated attributes or unclear roles.",
        {"none": "No additional lookup"}
        | {k: " OR ".join(options[t][:4]) for k, t in tables.items()},
    )
    choice = ask(client, state, {"calendar": task})["calendar"]["choice"]
    if choice in tables:
        result.add(tables[choice])
    return result
