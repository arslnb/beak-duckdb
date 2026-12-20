"""Keep simple grouped reports on one event clock with stable display defaults."""

import re
from dataclasses import replace

import duckdb

from .algebra import GRAINS, Field, Output, Plan, _check_sql, bind, temporal
from .assemble import _render
from .choices import ask
from .literals import _QUOTED
from .projection import _node

_PERIOD = re.compile(
    r"\b(?:by|per|each|every)\s+(?:calendar\s+)?(year|quarter|month|week|day)s?\b"
    r"|\b(yearly|quarterly|monthly|weekly|daily|annually)\b"
)
_GROUP = re.compile(r"\b(?:by|per|each|every)\b")
_PART = re.compile(
    r"\b(?:of (?:the )?(?:year|month|week)|weekday|seasonal|across years|"
    r"(?:year|month|day|quarter) (?:numbers?|names?|parts?|codes?)|"
    r"numeric|integer|extract|fiscal|iso|yyyy|q[1-4] across)\b"
)
_YEAR = re.compile(
    r"\b(?:return|give|show|list|display|report|output)\s+(?:me\s+)?(?:the\s+)?"
    r"(?:calendar\s+)?year(?=\s+(?:and|then|followed by)\b|[,;.!?]|$)"
    r"|\b(?:year (?:as (?:an? )?)?(?:number|integer)|numeric year|four[- ]digit year)\b"
)
_ORDER = re.compile(
    r"\b(?:sort(?:ing|ed)?|order(?:ed|ing)? (?:the (?:results?|rows?) )?by|"
    r"ascending|descending|asc|desc|alphabet\w*|chronolog\w*|ties|reverse|"
    r"earliest|latest|newest|oldest|(?:first|last) \d+|ranking|rank|top|bottom|limit|"
    r"highest to lowest|lowest to highest|least to most|most to least)\b"
)


def _unit(text):
    if _PART.search(text) or _YEAR.search(text):
        return
    units = set()
    for match in _PERIOD.finditer(text):
        adverb = match[2]
        units.add(
            match[1] or {"daily": "day", "annually": "year"}.get(adverb, adverb.removesuffix("ly"))
        )
    if len(units) == 1:
        return units.pop()


def _simple(plan):
    return (
        isinstance(plan, Plan)
        and len(plan.outputs) == 2
        and all(isinstance(o, Output) for o in plan.outputs)
        and plan.outputs[0].op == "raw"
        and plan.outputs[0].field is not None
        and plan.outputs[1].op in {"min", "max", "sum", "avg", "median", "count", "unique"}
        and plan.join == "inner"
        and not any(
            (
                plan.window,
                plan.set_op,
                plan.relations,
                plan.having,
                plan.rollup,
                plan.reduce_by,
                plan.distinct,
                plan.limit,
                plan.combine == "or",
            )
        )
        and all(t.scope == "where" and not isinstance(t.value, Field) for t in plan.tests)
    )


def _dated(plan):
    """Only a single date interval, with every other attribute on the measured rows."""
    if len(plan.tree) != 1 or plan.tree[0].left != plan.root:
        return
    key, measure = plan.outputs
    inputs = [measure.field, measure.other if measure.calc != "plain" else None]
    if not temporal(key.field.kind):
        inputs.append(key.field)
    dates = []
    for test in plan.tests:
        if temporal(test.field.kind):
            if test.op != "eq" or test.value.kind != "period":
                return
            dates.append(test.field)
        else:
            inputs.append(test.field)
    if len(dates) != 1 or any(f.table != plan.root for f in inputs if f):
        return
    return dates[0]


def _clock(client, schema, request, plans):
    """Recheck disagreement between native event time and a joined record's timestamp."""
    dated = [(plan, field) for plan in plans if (field := _dated(plan))]
    if len(dated) < 2 or len({p.tree for p, _ in dated}) != 1:
        return
    first = dated[0][0]
    root, lookup = first.root, first.tree[0].right
    native = {field for _, field in dated if field.table == root}
    if not native or not any(field.table == lookup for _, field in dated):
        return
    clocks = [
        Field(table, column, kind)
        for table in (root, lookup)
        for column, kind in schema.tables[table].items()
        if temporal(kind)
    ]
    if len(clocks) > 10 or len(request) > 2800:
        return
    fields = {f"d{i}": field for i, field in enumerate(clocks)}
    tasks = {
        "period_owner": (
            (
                "Which event sets the reporting period? Prefer the time of the observations being "
                "measured unless the wording anchors the period to a separate event."
            ),
            {
                "own": f"Measured records in {root}",
                "other": f"Related records in {lookup}",
                "unsure": "Ambiguous or different events for filtering and grouping",
            },
        ),
        "period_clock": (
            (
                "Which one date defines both the period restriction and any calendar buckets? "
                "Distinguish event timing from the date of a related record. Abstain if unclear."
            ),
            {k: f.label for k, f in fields.items()} | {"none": "No single clear event date"},
        ),
    }
    state = request + "\nMeasured table: " + root + "\nSchema:\n" + schema.describe({root, lookup})
    votes = ask(client, state, tasks)
    choice = votes["period_clock"]["choice"]
    if (
        fields.get(choice) in native
        and votes["period_owner"]["probabilities"].get("own", 0) >= 0.75
        and votes["period_clock"]["probabilities"][choice] >= 0.65
    ):
        return fields[choice]


def refine(client, schema, request, question, shape, bound):
    """Rebind only changed native proposals, retaining originals if binding fails."""
    if not bound or len(question) > 280 or shape.get("row_limit"):
        return bound
    text = _QUOTED.sub(" ", question.casefold())
    unit = _unit(text)
    if not unit and not _GROUP.search(text):
        return bound
    plans = [p for p, _ in bound.values() if _simple(p)]
    if not plans:
        return bound
    clock = _clock(client, schema, request, plans)
    default = shape.get("sorts") == "0" and not _ORDER.search(text)
    changes = []
    unchanged = {}
    for sql, (original, meta) in bound.items():
        if not _simple(original):
            unchanged[sql] = (original, meta)
            continue
        key, measure = original.outputs
        tests, order = original.tests, original.order
        updated = {}
        if clock and (dated := _dated(original)):
            tests = tuple(replace(t, field=clock) if t.field == dated else t for t in tests)
            if temporal(key.field.kind):
                key = replace(key, field=clock)
            if tests != original.tests or key != original.outputs[0]:
                updated["period_clock"] = clock.label
        # Use the same period starts and grouped-report order as the base
        # compiler. A month number alone collapses January across all years.
        dated_key = temporal(key.field.kind)
        if dated_key and unit and key.calc in {"plain", unit + "_num"}:
            key = replace(key, calc=unit)
            updated["calendar_bucket"] = unit
        if default and (not dated_key or key.calc in GRAINS):
            policy = ((1, False),) if dated_key else ((2, True), (1, False))
            if order != policy:
                order = policy
                updated["display_order"] = "calendar" if dated_key else "measure"
        if not updated:
            unchanged[sql] = (original, meta)
            continue
        proposal = replace(original, outputs=(key, measure), tests=tests, order=order)
        changes.append((proposal, (proposal, meta | updated)))
    if not changes:
        return bound
    rebuilt = bind(schema, changes, max_plans=len(changes), nulls=shape.get("nulls"))
    return (rebuilt | unchanged) if rebuilt else bound


def year_labels(schema, question, batch):
    """Render a requested year label independently of how groups were computed."""
    text = _QUOTED.sub(" ", question.casefold())
    if not batch or not _YEAR.search(text) or "fiscal" in text:
        return
    if not any("date_trunc('year'," in sql.casefold() for sql in batch):
        return
    names = {t.lower() for t in schema.tables}
    made = set()
    with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as con:
        for sql, detail in list(batch.items())[:12]:
            try:
                _check_sql(con, schema, sql, schema.tables, made, names)
                node = _node(con, sql)
                projection = node.get("select_list", [])
                if len(projection) != 2 or not node.get("group_expressions"):
                    continue
                key = projection[0]
                if (
                    key.get("class") != "CAST"
                    or key.get("type_expr", {}).get("type_name") != "DATE"
                ):
                    continue
                child = key["child"]
                if child.get("function_name") != "date_trunc":
                    continue
                unit, value = (arg["expression"] for arg in child["arguments"])
                if unit.get("literal", {}).get("text") != "year" or not value.get("column_names"):
                    continue
                year = _node(con, "SELECT year(x)")["select_list"][0]
                year["arguments"][0]["expression"] = value
                if key.get("alias"):
                    year["alias"] = key["alias"]
                projection[0] = year
                candidate = _render(con, node)
                _check_sql(con, schema, candidate, (), made, names)
                del batch[sql]
                batch[candidate] = detail | {"year_label": "number"}
            except (KeyError, ValueError, duckdb.Error):
                continue
