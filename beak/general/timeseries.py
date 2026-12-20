"""Aggregate observations into periods before comparing or accumulating them."""

import re
from dataclasses import dataclass

from .algebra import AGGREGATES, GRAINS, InvalidPlan, Output, Plan, ident, numeric, temporal
from .choices import OPS, alternatives, ask, best, count
from .literals import limits
from .metrics import _ROWS, _output
from .ranges import composite_constraints
from .report import Report, _order_options, _sort, constraints, periods

_SERIES = re.compile(
    r"\b(?:running|cumulative|accumulat\w*|prior|previous|preceding|lag|lead|delta|"
    r"ytd|qtd|mtd|yoy|mom|qoq|wow|(?:year|quarter|month|week|day)[ -](?:to|on|over)[ -]\w+)\b",
    re.IGNORECASE,
)
_BUCKETS = ("year", "quarter", "month", "week", "day", "plain")
_OPERATIONS = {
    "current": "This period's measure",
    "running": "Cumulative sum through this period",
    "mean": "Running average of period values",
    "lag": "Previous period's measure",
    "lead": "Next period's measure",
    "delta": "Change, current minus previous",
    "relative": "Fractional change, (current - previous) / previous",
    "percent": "Percentage change, 100 * (current - previous) / previous",
}


@dataclass(frozen=True)
class Series:
    inner: Report
    outputs: tuple[str, ...]
    reset: str = "none"
    consecutive: bool = False
    order: tuple = ()
    limit: int | None = None

    @property
    def tree(self):
        return self.inner.tree

    @property
    def root(self):
        return self.inner.root

    def sql(self):
        if not self.inner.plan.outputs:
            raise InvalidPlan("Missing period")
        time, *others = self.inner.plan.outputs
        dims = [o for o in others if not o.aggregate]
        measures = [o for o in others if o.aggregate]
        if (
            not measures
            or any(o.op not in AGGREGATES for o in measures)
            or others != dims + measures
            or time.aggregate
            or time.calc not in _BUCKETS
            or not time.field
        ):
            raise InvalidPlan("Expected period, grouping keys, then aggregates")
        if not temporal(time.field.kind) and (time.calc != "plain" or self.reset != "none"):
            raise InvalidPlan("Calendar windows require dates")
        # Meaningful CTE aliases let the reviewer trace each expression to its source.
        period = time.calc + "_start" if time.calc != "plain" else "period_key"
        groups = [period, *(ident(o.field.column) for o in dims)]
        values = [
            f"period_{o.op}" + (str(i) if len(measures) > 1 else "")
            for i, o in enumerate(measures, 1)
        ]
        names = groups + values
        if len({s.strip('"').casefold() for s in names}) != len(names):
            groups = [period, *(f"series_key{i}" for i in range(len(dims)))]
            names = groups + values
        menu = _catalog(groups, values, time.calc, self.reset, self.consecutive)
        if (
            any(k not in menu for k in self.outputs)
            or len(set(self.outputs)) != len(self.outputs)
            or all(k.startswith(("g", "current")) for k in self.outputs)
        ):
            raise InvalidPlan("Expected distinct columns including a window")
        sql = f"WITH grouped ({', '.join(names)}) AS (\n{self.inner.sql()}\n)\n"
        sql += "SELECT " + ", ".join(menu[k] for k in self.outputs) + "\nFROM grouped"
        if self.order:
            sql += "\nORDER BY " + ", ".join(
                f"{int(i)} {'DESC' if d else 'ASC'}" for i, d in self.order
            )
        if self.limit is not None:
            sql += f"\nLIMIT {int(self.limit)}"
        return sql


def _catalog(groups, values, grain, reset, consecutive):
    period = groups[0]
    partition = groups[1:]
    if reset != "none":
        if reset not in GRAINS or _BUCKETS.index(reset) >= _BUCKETS.index(grain):
            raise InvalidPlan("Reset must be coarser than each period")
        partition.append(f"date_trunc('{reset}', {period})")
    prefix = "PARTITION BY " + ", ".join(partition) + " " if partition else ""
    spec = prefix + "ORDER BY " + period
    window = f"OVER ({spec})"
    frame = f"OVER ({spec} ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)"
    columns = {f"g{i}": g for i, g in enumerate(groups, 1)}
    if grain in GRAINS:
        columns["grain_number"] = f"{grain}({period})"
        if grain != "year":
            columns["grain_year"] = f"year({period})"
    for i, value in enumerate(values, 1):
        previous = f"lag({value}) {window}"
        following = f"lead({value}) {window}"
        if consecutive:
            if grain not in GRAINS:
                raise InvalidPlan("Missing calendar interval")
            before = f"date_diff('{grain}', lag({period}) {window}, {period}) = 1"
            after = f"date_diff('{grain}', {period}, lead({period}) {window}) = 1"
            previous = f"(CASE WHEN {before} THEN {previous} END)"
            following = f"(CASE WHEN {after} THEN {following} END)"
        delta = f"({value} - {previous})"
        ratio = f"{delta} / nullif({previous}, 0)"
        for op, expr in {
            "current": value,
            "running": f"sum({value}) {frame}",
            "mean": f"avg({value}) {frame}",
            "lag": previous,
            "lead": following,
            "delta": delta,
            "relative": ratio,
            "percent": "100.0 * " + ratio,
        }.items():
            columns[f"{op}{i}"] = expr
    return columns


def _inputs(fields, dates, trees, items, text):
    tasks = {
        "time": ("Which field supplies the chronological order of grouped periods?", dates),
        "grain": (
            "Which periods must first be aggregated into one row per period and series? Ignore reset frequency and date filters.",
            {
                "skip": "No grouped series, individual events or unrelated operation",
                "plain": "Use original period identifier or exact date",
            }
            | {k: f"Start of calendar {k}" for k in sorted(GRAINS)},
        ),
        "metrics": (
            "How many independent base aggregates are computed within each period? Count reused measures only once, excluding all windows.",
            count(3, 1),
        ),
        "reset": (
            "Do calculations explicitly restart at a calendar boundary within a series? A date restriction alone is not a reset.",
            {"none": "No calendar resets"} | {k: f"Restart each {k}" for k in sorted(GRAINS)},
        ),
        "tree": (
            "Which joins connect observations and labels?",
            {
                str(i): ", ".join(f"{e.left}.{a}={e.right}.{b}" for e in t for a, b in e.pairs)
                or "Base table"
                for i, t in enumerate(trees)
            },
        ),
    }
    joint = composite_constraints(fields, items, text)
    for k, f in fields.items():
        tasks["by_" + k] = (
            f"Does {f.label} define separate time series? Exclude the time axis itself, calendar resets and fields used only in filtering, calculations or joins.",
            {"no": "No", "yes": "Group and partition by this field"},
        )
        options = dict.fromkeys([*joint.get(k, ()), *constraints(f, items, text)])
        if options:
            tasks["where_" + k] = (
                f"Which restriction applies to {f.label} before grouping? Ignore output limits and window calculations.",
                {"no": "None"} | {f"v{i}": s for i, s in enumerate(list(options)[:60])},
            )
    return tasks


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Build a bounded two-stage plan with independent analytic and display order."""
    if not trees or not fields or not 2 <= int(shape["width"]) <= 14:
        return
    if shape.get("join") == "anti" or shape.get("set", "none") != "none":
        return
    if shape.get("window") not in {"running", "lag", "lead", "delta"} and not _SERIES.search(
        question
    ):
        return
    dates = {k: f.label for k, f in fields.items() if temporal(f.kind)}
    nums = {k: f.label for k, f in fields.items() if numeric(f.kind)}
    if not dates and not nums:
        return
    width = int(shape["width"])
    state = request + "\nSchema:\n" + schema.describe({f.table for f in fields.values()})
    tasks = _inputs(fields, dates or nums, trees, periods(question, today), question.casefold())
    first = ask(client, state, tasks)
    layout = best(first)
    if layout["grain"] == "skip":
        return
    n = int(layout["metrics"])
    parts = {}
    for i in range(1, n + 1):
        prompt = f"Base measure {i} of {n} BEFORE window calculations, in first mention order. "
        parts[f"op{i}"] = (
            prompt + "Which statistic?",
            {k: v for k, v in OPS.items() if k != "raw"}
            | {"rows": "Number of records, COUNT(*)", "count": "Count only non-null field values"},
        )
        parts[f"x{i}"] = (
            prompt + "Which field or initial arithmetic operand X?",
            {k: f.label for k, f in fields.items()},
        )
        if nums:
            parts[f"calc{i}"] = (
                prompt
                + "What row expression is aggregated? Ignore arithmetic across periods. Use X for a simple field or count.",
                {k: v[0] for k, v in _ROWS.items()},
            )
    second = ask(client, state, parts)
    measures = best(second)
    details = {}
    names = {"g1": f"Period ({layout['grain']} of {fields[layout['time']].label})"}
    if layout["grain"] in GRAINS:
        grain = layout["grain"]
        names["g1"] = f"Full date at the start of the {grain}"
        names["grain_number"] = f"{grain.capitalize()} number as an integer"
        if grain != "year":
            names["grain_year"] = "Calendar year as an integer"
    dims = [k for k in fields if layout["by_" + k] == "yes" and k != layout["time"]]
    for j, k in enumerate(dims, 2):
        names[f"g{j}"] = fields[k].label
    for i in range(1, n + 1):
        op = measures[f"op{i}"]
        template, steps = _ROWS[measures.get(f"calc{i}", "plain")]
        label = fields[measures[f"x{i}"]].label
        desc = "count(*)" if op == "rows" else f"{op}({template.replace('X', label)})"
        for j in range(len(steps) if op != "rows" else 0):
            details[f"arg{i}_{j}"] = (f"Select operand {'YZW'[j]} for {desc}.", nums)
        for operation, description in _OPERATIONS.items():
            names[f"{operation}{i}"] = f"{description} for {desc}"
    for i in range(1, width + 1):
        details[f"out{i}"] = (
            f"Final output column {i} of {width} in requested order? Include displayed labels and time buckets.",
            names,
        )
    if layout["grain"] in GRAINS:
        details["gap"] = (
            "Which neighbor should supply a lag or lead if periods are missing?",
            {
                "observed": "Adjacent observed row by default",
                "calendar": "Require consecutive calendar periods, otherwise NULL",
            },
        )
    for i in range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1):
        details[f"s{i}"] = (
            f"Final displayed sort key #{i} including tie breaks? Ignore window ordering.",
            {"stop": "No further keys"} | _order_options(width),
        )
    ns = limits(question)
    if ns:
        details["limit"] = (
            "How many final rows? Ignore period bounds.",
            {"no": "Unlimited"} | {k: str(v) for k, v in ns.items()},
        )
    third = ask(client, state, details)
    votes = (
        {k: v for k, v in first.items() if k != "metrics" and not k.startswith("by_")}
        | second
        | third
    )
    for changeset, changes in alternatives(votes, limit=48):
        chosen = layout | changeset
        grain = chosen["grain"]
        if grain == "skip" or chosen["time"] in dims or (grain != "plain" and not dates):
            continue
        try:
            keys = (Output(fields[chosen["time"]], calc=grain), *(Output(fields[k]) for k in dims))
            outputs = keys + tuple(_output(i, fields, chosen) for i in range(1, n + 1))
            filters = tuple(
                ("where", tasks[k][1][v])
                for k, v in chosen.items()
                if k.startswith("where_") and v != "no"
            )
            plan = Plan(root, tuple(trees[int(chosen["tree"])]), outputs)
            inner = Report(plan, filters, shape.get("join") == "left", (), False)
            outer = tuple(chosen[f"out{i}"] for i in range(1, width + 1))
            yield (
                Series(
                    inner,
                    outer,
                    chosen["reset"],
                    chosen.get("gap") == "calendar",
                    _sort(chosen, width),
                    ns.get(chosen.get("limit")),
                ),
                {"timeseries": changes},
            )
        except InvalidPlan:
            continue
