"""Calculate elapsed time once, then filter or summarize intervals at their own grain."""

import re
from dataclasses import dataclass, replace
from itertools import pairwise

from beak.periods import _PERIOD

from .algebra import COMPARISONS, Field, InvalidPlan, Output, Plan, ident, temporal
from .choices import OPS, TIME, alternatives, ask, best
from .literals import _BOUND, _QUOTED, _numbers, ranking_limits
from .ranges import (
    _AFTER_NUMBER,
    _MILLIS,
    _duration_scale,
    composite_constraints,
    duration_constraints,
)
from .report import Report, _order_options, _sort, constraints, periods
from .sequence import _UNITS

_SIGNAL = re.compile(
    r"\b(?:durations?|elapsed|how long|latenc(?:y|ies)|delays?|turnaround|waiting time|"
    r"time (?:between|until|spent|taken|difference)|spans?|gaps?|last(?:s|ing|ed)|"
    r"(?:milli)?seconds?|minutes?|hours?|msecs?|secs?|mins|hrs?|days? between)\b"
)
_ENDPOINTS = re.compile(
    r"\b(?:first|earliest|oldest)\b.*\b(?:last|latest|newest|most recent)\b", re.DOTALL
)
_OPERATIONS = {k: OPS[k] for k in ("avg", "sum", "min", "max", "median", "stddev_samp")}
_GRAINS = TIME | {
    "weekday": "Weekday name",
    "dow": "Weekday number, Sunday = 0",
    "iso": "Weekday number, Monday = 1 and Sunday = 7",
    "hour": "Hour of day from 0 to 23",
    "clock_hour": "Start of specific calendar hour, including date",
    "month_name": "Month name",
}


@dataclass(frozen=True)
class _Key:
    field: Field
    grain: str
    aggregate = False

    def expr(self, condition=""):
        if (
            condition
            or self.grain not in _GRAINS
            or (self.grain != "plain" and not temporal(self.field.kind))
        ):
            raise InvalidPlan("Invalid elapsed-time grouping")
        if self.grain in TIME:
            return Output(self.field, calc=self.grain).expr()
        col = self.field.sql
        return {
            "weekday": f"dayname({col})",
            "dow": f"dayofweek({col})",
            "iso": f"date_part('isodow', {col})",
            "hour": f"date_part('hour', {col})",
            "clock_hour": f"date_trunc('hour', {col})",
            "month_name": f"monthname({col})",
        }[self.grain]


@dataclass(frozen=True)
class Elapsed:
    source: str
    start: Field
    end: Field | None
    unit: str
    mode: str = "exact"

    @property
    def aggregate(self):
        return self.source == "span"

    def expr(self, condition=""):
        if (
            condition
            or self.unit not in _UNITS
            or self.mode not in {"exact", "whole", "boundaries"}
        ):
            raise InvalidPlan("Invalid duration unit or mode")
        if self.source == "stored":
            scale = _duration_scale(self.start)
            if scale is None or self.mode == "boundaries":
                raise InvalidPlan("Expected a numeric duration with an explicit storage unit")
            divisor = _UNITS[self.unit]
            factor = scale * 1000
            value = self.start.sql
            if divisor > factor:
                value = f"({value} / {divisor // factor})"
            elif divisor < factor:
                value = f"({value} * {factor // divisor}.0)"
        else:
            if (
                self.source not in {"pair", "span"}
                or not self.end
                or not temporal(self.start.kind)
                or not temporal(self.end.kind)
            ):
                raise InvalidPlan("Expected two timestamp expressions")
            a, b = self.start.sql, self.end.sql
            if self.aggregate:
                a, b = f"min({a})", f"max({b})"
            elif self.start == self.end:
                raise InvalidPlan("A row interval needs distinct timestamps")
            if self.mode == "boundaries":
                return f"date_diff('{self.unit}', {a}, {b})"
            # An interval straddling a minute boundary may last only a few microseconds.
            value = f"(date_diff('microseconds', {a}, {b}) / {_UNITS[self.unit]})"
        return f"trunc({value})" if self.mode == "whole" else value


@dataclass(frozen=True)
class DurationReport:
    intervals: Report
    final: Report
    columns: tuple[str, ...]

    @property
    def root(self):
        return self.intervals.root

    @property
    def tree(self):
        return self.intervals.tree

    def sql(self):
        keys = ", ".join(map(ident, self.columns))
        return f"WITH {ident(self.final.root)} ({keys}) AS (\n{self.intervals.sql()}\n)\n{self.final.sql()}"


def _bounds(field, text):
    """Use the same typed unit conversion for stored, paired, and grouped durations."""
    # A following quoted category belongs to the population. Keep calendar
    # offsets such as "days from July" separate from interval comparisons.
    text = _QUOTED.sub(lambda m: "#" if any(c.isalpha() for c in m[0]) else ";", text)
    text = _PERIOD.sub(
        lambda m: "from ;" if m["intro"] == "from" else ";", re.sub(r"\bfrom\s+#", ";", text)
    )
    text = re.sub(r"\bwithin\s+", "at most ", text)
    text = re.sub(r"\bapart\b", "", text)
    yield from duration_constraints(field, text)
    # A trailing unit can apply to both ends of a closed interval.
    for (a, _), (b, _) in pairwise(_numbers(text)):
        unit = _AFTER_NUMBER.match(text, b.end())
        if not unit or not re.search(r"\bbetween\s*$", text[: a.start()]):
            continue
        before = _AFTER_NUMBER.match(text, a.end())
        if text[before.end() if before else a.end() : b.start()].strip() != "and":
            continue
        lower = before[1] if before else unit[1]
        normalized = f"at least {a[0]} {lower} and at most {b[0]} {unit[1]}"
        for sql in duration_constraints(field, normalized):
            if " AND " in sql:
                yield sql


def _sample_bounds(text):
    """Keep observation counts separate from the lengths of the observations."""
    for match, value in _numbers(text):
        if (
            not 1 <= value <= 1_000_000_000
            or value != int(value)
            or match["percent"]
            or _AFTER_NUMBER.match(text, match.end())
        ):
            continue
        cue = _BOUND.search(text[: match.start()])
        if cue and (not cue.start() or not text[cue.start() - 1].isalnum()):
            yield f"count(*) {COMPARISONS[cue.lastgroup]} {int(value)}"


def _build(root, trees, fields, chosen, width, duration, bounds, filters, limits, shape):
    source = chosen["source"]
    start = fields[chosen["stored" if source == "stored" else "start"]]
    end = None if source == "stored" else fields[chosen["end"]]
    interval = Elapsed(source, start, end, chosen["unit"], chosen["mode"])
    inner = {duration.column: interval}
    outer = []
    used = False
    for i in range(1, width + 1):
        kind = chosen[f"out{i}"]
        if kind == "rows":
            outer.append(Output(None, "count"))
        elif kind in {"key", "unique", "first", "last"}:
            alias = f"g{i}"
            field = fields[chosen[f"arg{i}"]]
            if kind in {"first", "last"}:
                if source != "span" or not temporal(field.kind):
                    raise InvalidPlan("Endpoint needs an event span")
                inner[alias] = Output(field, "min" if kind == "first" else "max")
            else:
                inner[alias] = _Key(field, chosen.get(f"grain{i}", "plain"))
            outer.append(
                Output(
                    Field(duration.table, alias, field.kind),
                    "unique" if kind == "unique" else "raw",
                )
            )
        elif kind in _OPERATIONS or kind == "raw":
            used = True
            outer.append(Output(duration, kind))
        else:
            raise InvalidPlan("Invalid interval projection")
    if source == "span" and chosen.get("entity", "none") != "none":
        entity = _Key(fields[chosen["entity"]], "plain")
        if entity not in inner.values():
            inner["entity"] = entity
    conditions = [
        ("where", options[chosen[k]]) for k, options in filters.items() if chosen[k] != "none"
    ]
    tests = []
    if chosen.get("sample", "none") != "none":
        population = conditions if source == "span" else tests
        population.append(("having", bounds[chosen["sample"]]))
    elif source == "span" and chosen.get("repeat") == "yes":
        conditions.append(("having", f"count({start.sql}) >= 2"))
    if (
        not used
        and chosen.get("cutoff", "none") == "none"
        and chosen.get("having", "none") == "none"
    ):
        raise InvalidPlan("No duration referenced")
    tree = tuple(trees[int(chosen["tree"])])
    rows = Report(
        Plan(root, tree, tuple(inner.values())),
        tuple(conditions),
        shape.get("join") == "left",
        (),
        False,
    )
    if chosen.get("cutoff", "none") != "none":
        tests.append(("where", bounds[chosen["cutoff"]]))
    if chosen.get("having", "none") != "none":
        op = chosen["statistic"]
        if op not in _OPERATIONS:
            raise InvalidPlan("Unknown duration threshold statistic")
        # Only replace our fixed, generated CTE field in a compiler-generated comparison.
        check = bounds[chosen["having"]].replace(duration.sql, Output(duration, op).expr())
        tests.append(("having", check))
    limit = limits.get(chosen["limit"], 1 if chosen["limit"] == "one" else None)
    plan = Plan(duration.table, (), tuple(outer), order=_sort(chosen, width), limit=limit)
    final = Report(plan, tuple(tests), False, (), shape.get("zero", False))
    return DurationReport(rows, final, tuple(inner))


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """A grouped-duration retry for one row or one first-to-last span per observation."""
    text = question.casefold()
    plain = _PERIOD.sub(" ", _QUOTED.sub(" ", text))
    width = int(shape["width"])
    if (
        not trees
        or not 1 <= width <= 10
        or len(fields) > 55
        or not (
            _SIGNAL.search(plain)
            or _ENDPOINTS.search(plain)
            or re.search(
                r"\b(?:at least|at most|over|under|within|longer than|shorter than)\s+\w+\s+days?\b",
                plain,
            )
        )
    ):
        return
    if (
        shape.get("join") == "anti"
        or shape.get("set", "none") != "none"
        or shape.get("rollup") == "yes"
    ):
        return
    dates = {k: f.label for k, f in fields.items() if temporal(f.kind)}
    stored = {k: f.label for k, f in fields.items() if _duration_scale(f)}
    sources = {}
    if stored:
        sources["stored"] = "Use an existing numeric duration with a named storage unit"
    if len(dates) >= 2:
        sources["pair"] = "Difference between two timestamps on the same joined row"
    if dates and (
        _ENDPOINTS.search(plain) or re.search(r"\b(?:span|earliest|latest|first to last)\b", plain)
    ):
        sources["span"] = "Earliest start to latest end in each group or entity"
    if not sources:
        return
    state = request + "\nSchema:\n" + schema.describe({f.table for f in fields.values()})
    labels = {k: f.label for k, f in fields.items()}
    tasks = {
        "tree": (
            "Join path for complete observations?",
            {
                str(i): ", ".join(f"{e.left}.{a}={e.right}.{b}" for e in t for a, b in e.pairs)
                or root
                for i, t in enumerate(trees)
            },
        ),
        "source": ("Which single duration should be calculated?", sources),
        "unit": (
            "Displayed elapsed-time unit? Ignore the units of cutoffs when the answer requests a different unit.",
            {k: k + "s" for k in _UNITS if k in _MILLIS},
        ),
        "mode": (
            "How is each duration measured?",
            {
                "exact": "Actual elapsed time, including fractional units (default)",
                "whole": "Completed whole units, truncating each interval toward zero",
                "boundaries": "Count crossed calendar or clock boundaries, e.g. date_diff",
            },
        ),
    }
    if dates:
        tasks["start"] = ("Timestamp at the start of the duration?", dates)
        tasks["end"] = ("Timestamp at the end of the duration?", dates)
    if stored:
        tasks["stored"] = ("Existing numeric duration to convert?", stored)
    columns = {
        "key": "Grouping label, identifier or detail field",
        "raw": "Duration itself, including a single first-to-last span",
        "rows": "Count all eligible rows or entity spans",
        "unique": "Distinct count of a separate field",
        **{op: label + " of durations" for op, label in _OPERATIONS.items()},
    }
    if "span" in sources:
        columns.update(first="Earliest timestamp in the span", last="Latest timestamp in the span")
    for i in range(1, width + 1):
        tasks[f"out{i}"] = (
            f"Final output column {i} of {width}? Use one choice per statistic.",
            columns,
        )
        tasks[f"arg{i}"] = (
            f"Which field is output {i} when it is a key, distinct count or endpoint?",
            labels,
        )
    items = periods(question, today)
    joint = composite_constraints(fields, items, text)
    filters = {}
    for k, field in fields.items():
        if k in stored:
            continue
        tests = dict.fromkeys(
            [*joint.get(k, ()), *constraints(replace(field, terms=()), items, text)]
        )
        if tests:
            key = "where_" + k
            filters[key] = {f"w{i}": test for i, test in enumerate(list(tests)[:40])}
            tasks[key] = (
                f"Restriction on {field.label} before calculating intervals? Ignore duration cutoffs and aggregate conditions.",
                {"none": "No restriction"} | filters[key],
            )
    first = ask(client, state, tasks)
    outline = best(first)
    alias = "_intervals"
    while alias.casefold() in {t.casefold() for t in schema.tables}:
        alias += "_"
    duration = Field(alias, "elapsed_" + outline["unit"] + "s", "DOUBLE")
    bounds = {f"b{i}": b for i, b in enumerate(list(dict.fromkeys(_bounds(duration, text)))[:16])}
    detail = {}
    if bounds:
        options = {"none": "No cutoff"} | bounds
        detail["cutoff"] = (
            "Which cutoff applies to each individual duration before summarizing?",
            options,
        )
        detail["having"] = (
            "Which cutoff applies only to a statistic of the durations after grouping?",
            options,
        )
        detail["statistic"] = ("Which duration statistic must pass that group cutoff?", _OPERATIONS)
    sizes = {f"n{i}": s for i, s in enumerate(list(dict.fromkeys(_sample_bounds(plain)))[:8])}
    if sizes:
        detail["sample"] = (
            "Required number of observations per group or per event span? Ignore unrelated thresholds.",
            {"none": "No sample size requirement"} | sizes,
        )
        bounds.update(sizes)
    if outline["source"] == "span":
        detail["entity"] = (
            "Additional unreturned identifier defining each span before final aggregation? Ignore already displayed group keys.",
            {"none": "Just the displayed groups"} | labels,
        )
        detail["repeat"] = (
            "Require at least two recorded events for a span? A singleton otherwise has zero span.",
            {"no": "Keep singletons", "yes": "Require multiple observations"},
        )
    for i in range(1, width + 1):
        f = outline[f"arg{i}"]
        if outline[f"out{i}"] == "key" and f in dates:
            detail[f"grain{i}"] = (f"Calendar grouping of {labels[f]} in output {i}?", _GRAINS)
    limits = ranking_limits(question, shape.get("row_limit"))
    detail["limit"] = (
        "Final row limit? Ignore interval lengths.",
        {"none": "All rows", "one": "Single winner"}
        | {k: str(v) for k, v in limits.items() if v != 1},
    )
    for i in range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1):
        detail[f"s{i}"] = (
            f"Final sort key {i}?",
            {"stop": "No more ordering"} | _order_options(width),
        )
    second = ask(
        client,
        state + "\nDuration: " + sources[outline["source"]] + " in " + outline["unit"] + "s",
        detail,
    )
    votes = {k: v for k, v in (first | second).items() if k not in {"source", "unit"}}
    for picked, changes in alternatives(votes, limit=32):
        try:
            report = _build(
                root,
                trees,
                fields,
                outline | picked,
                width,
                duration,
                bounds,
                filters,
                limits,
                shape,
            )
            yield (
                report,
                {"duration": outline["source"], "unit": outline["unit"], "changes": changes},
            )
        except InvalidPlan:
            continue
