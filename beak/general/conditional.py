"""Independently scoped group measures with an explicit population denominator."""

import re
from dataclasses import dataclass

from .algebra import (
    COMPARISONS,
    Field,
    InvalidPlan,
    Output,
    Plan,
    ident,
    literal_sql,
    numeric,
    temporal,
)
from .branches import AlignedPlan, _paths
from .choices import TIME, alternatives, ask, best
from .literals import limits, thresholds
from .ranges import composite_constraints
from .report import Report, _order_options, _sort, constraints, periods

_RATE = re.compile(
    r"%|\b(?:percent\w*|rates?|fractions?|share\w*|proportion\w*|ratios?)\b", re.IGNORECASE
)
_LOCAL = re.compile(
    r"\b(?:only|when|among|includ\w*|conditional\w*|separate\w*|those|zero|without|at least|matching|qualifying)\b",
    re.IGNORECASE,
)
_OPS = {
    "raw": "Grouping key or label",
    "count": "Count records or non-null values",
    "unique": "Count distinct identifiers",
    "sum": "Sum of values",
    "avg": "Average of matching non-null values",
}


@dataclass(frozen=True)
class Condition:
    field: Field
    # Always selected from constraints(), never from model text.
    sql: str


@dataclass(frozen=True)
class Metric:
    owner: str
    value: Output
    local: tuple[Condition, ...] = ()
    witness: str | None = None
    absent: bool = False
    scale: str = "value"
    denominator: int | None = None


def _scope(schema, base, measure, common, paths):
    """Test related events without repeating the measured parent for each match."""
    local = [t for t in measure.local if t.field.table in paths]
    remote = [t for t in measure.local if t.field.table not in paths]
    witnesses = {t.field.table for t in remote}
    if measure.witness:
        witnesses.add(measure.witness)
    checks = [t.sql for t in local]
    if witnesses:
        if len(witnesses) != 1:
            raise InvalidPlan("Expected a single related event source")
        event = witnesses.pop()
        link = _paths(schema, base, event).get(measure.owner, ())
        if len(link) != 1:
            raise InvalidPlan("Expected a direct event-to-population link")
        terms = [
            f"{ident(event)}.{ident(a)} = {ident(measure.owner)}.{ident(b)}"
            for a, b in link[0].pairs
        ]
        terms.extend(f"({t.sql})" for t in (*common, *remote) if t.field.table == event)
        test = f"EXISTS (SELECT 1 FROM {ident(event)} WHERE {' AND '.join(terms)})"
        checks.append("NOT " + test if measure.absent else test)
    elif measure.absent:
        raise InvalidPlan("No related source for absence")
    return " AND ".join(f"({s})" for s in checks), {t.field.table for t in local}


def _assemble(schema, base, population, outputs, common, bounds, zero):
    keys = tuple(o for o in outputs if isinstance(o, Output))
    names = tuple(f"k{i}" for i in range(len(keys)))
    terms = {population: {}}
    used = set()
    owners = {population, *(o.owner for o in outputs if isinstance(o, Metric))}
    paths = {t: _paths(schema, base, t) for t in owners}
    needed = {t: {k.field.table for k in keys} for t in owners}
    prefix = "_population"
    while any(t.casefold().startswith(prefix) for t in schema.tables):
        prefix += "_"

    def register(m, filtered=True):
        owner = m.owner
        if not m.value.aggregate or (m.value.field and m.value.field.table != owner):
            raise InvalidPlan("Invalid aggregate source")
        if not filtered:
            test = ""
        else:
            test, tables = _scope(schema, base, m, common, paths[owner])
            needed[owner].update(tables)
            used.update(t.field.table for t in m.local)
            if m.witness:
                used.add(m.witness)
        group = terms.setdefault(owner, {})
        alias = group.setdefault((m.value, test), f"m{sum(map(len, terms.values()))}")
        if m.value.op in {"count", "unique"} or (zero and m.value.op in {"sum", "avg"}):
            return f"coalesce({alias}, 0)"
        return alias

    columns = []
    for i, o in enumerate(outputs, 1):
        if isinstance(o, Output):
            columns.append(f"{prefix}0.{names[keys.index(o)]}")
            continue
        expr = register(o)
        if o.scale in {"percent", "fraction"}:
            if o.value.op == "sum" and not zero:
                expr = f"coalesce({expr}, 0)"
            if o.denominator is None:
                if not o.local and not o.witness:
                    raise InvalidPlan("Rate has no qualifying condition")
                denominator = register(o, False)
            else:
                if not 1 <= o.denominator <= len(outputs) or i == o.denominator:
                    raise InvalidPlan("Invalid denominator")
                other = outputs[o.denominator - 1]
                if not isinstance(other, Metric) or other.scale != "value":
                    raise InvalidPlan("Denominator must be a base measure")
                denominator = register(other)
            factor = "100.0" if o.scale == "percent" else "1.0"
            expr = f"({factor} * {expr} / nullif({denominator}, 0))"
        columns.append(expr)
    if not terms.get(population):
        # The domain supplies exactly one row per requested group even when
        # every displayed measure comes from a different event source.
        terms[population][(Output(None, "count"), "")] = "population_size"
    if len(set(columns)) != len(columns):
        raise InvalidPlan("Repeated column")
    inputs = []
    for n, (owner, aggregates) in enumerate(terms.items()):
        filters = []
        for t in common:
            if t.field.table in paths[owner]:
                filters.append(("where", t.sql))
                needed[owner].add(t.field.table)
                used.add(t.field.table)
        if not needed[owner] <= paths[owner].keys():
            raise InvalidPlan("Grouping requires crossing into another population")
        tree = tuple(dict.fromkeys(e for t in sorted(needed[owner]) for e in paths[owner][t]))
        values = list(keys)
        for value, test in aggregates:
            values.append(value)
            if test:
                filters.append((f"o{len(values)}", test))
        report = Report(Plan(owner, tree, tuple(values)), tuple(filters), False, (), False)
        inputs.append((f"{prefix}{n}", tuple(aggregates.values()), report))
    if any(t.field.table not in used for t in common):
        raise InvalidPlan("Unused population restriction")
    checks = []
    for i, op, v in bounds:
        m = outputs[i - 1]
        if not isinstance(m, Metric) or v.kind != "number":
            raise InvalidPlan("Group thresholds require measures")
        rhs = literal_sql(v)
        if m.scale == "percent" and re.search(r"%|percent", v.label, re.IGNORECASE):
            rhs = f"(100.0 * {rhs})"
        checks.append(f"{columns[i - 1]} {COMPARISONS[op]} {rhs}")
    return AlignedPlan(
        base.root,
        base.tree,
        tuple(inputs),
        names,
        tuple(columns),
        "left",
        base.order,
        base.limit,
        " AND ".join(checks) or None,
    )


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Decompose the scope of every predicate independently for each metric."""
    if not trees or not fields or len(fields) > 65 or not 1 <= int(shape["width"]) <= 10:
        return
    rate = _RATE.search(question)
    multiple = int(shape["width"]) >= 3 and shape.get("filters", "0") not in ("0", 0)
    if not (rate or multiple or shape.get("join") == "left" or _LOCAL.search(question)):
        return
    if shape.get("set", "none") != "none" or shape.get("window", "none") != "none":
        return
    width = int(shape["width"])
    sources = {f"t{i}": t for i, t in enumerate(sorted({f.table for f in fields.values()}))}
    args = {k: f.label for k, f in fields.items()} | {
        "rows_" + k: f"Rows of {t}, COUNT(*)" for k, t in sources.items()
    }
    state = request + "\nSchema:\n" + schema.describe(set(sources.values()))
    text = question.casefold()
    items = periods(question, today)
    joint = composite_constraints(fields, items, text)
    tests = {}
    tasks = {
        "population": (
            "Which population defines all reported groups, including groups with no qualifying observations?",
            {"skip": "No conditional measures or population denominators"} | sources,
        ),
        "tree": (
            "Which relationships connect these measures?",
            {
                str(i): ", ".join(f"{e.left}.{a}={e.right}.{b}" for e in edges for a, b in e.pairs)
                or root
                for i, edges in enumerate(trees)
            },
        ),
    }
    for k, f in fields.items():
        options = dict.fromkeys([*joint.get(k, ()), *constraints(f, items, text)])
        if options:
            tests[k] = {f"v{i}": s for i, s in enumerate(list(options)[:45])}
            tasks["scope_" + k] = (
                f"Does {f.label} restrict any records? Ignore thresholds on aggregates and result limits.",
                {
                    "no": "No",
                    "base": "Common restriction on this source",
                    "local": "Specific to one or more individual metrics or numerators",
                    "both": "Common and measure-specific restrictions",
                },
            )
    if not tests and len(sources) == 1:
        return
    for i in range(1, width + 1):
        prompt = f"Column {i} of {width}, before division for a percentage. "
        tasks[f"op{i}"] = (prompt + "Which aggregation?", _OPS)
        tasks[f"x{i}"] = (
            prompt
            + "Which field or table of records is being measured? For an entity with a qualifying event use the entity itself.",
            args,
        )
    first = ask(client, state, tasks)
    initial = best(first)
    if initial["population"] == "skip":
        return
    state += "\nPopulation to preserve: " + sources[initial["population"]]
    details = {}
    labels = {}
    for k, opts in tests.items():
        if initial["scope_" + k] in {"base", "both"}:
            details["base_" + k] = (
                f"Shared restriction on {fields[k].label}?",
                {"no": "None"} | opts,
            )
    for i in range(1, width + 1):
        op, arg = initial[f"op{i}"], initial[f"x{i}"]
        name = f"Column {i}, {op} of {args[arg]}"
        if op == "raw":
            if arg in fields and temporal(fields[arg].kind):
                details[f"grain{i}"] = (name + ". Which calendar grain?", TIME)
            continue
        labels[str(i)] = name
        for k, opts in tests.items():
            if initial["scope_" + k] in {"local", "both"}:
                details[f"local{i}_{k}"] = (
                    f"{name}. Restriction on {fields[k].label} for this measure or numerator only?",
                    {"no": "No local restriction"} | opts,
                )
        owner = fields[arg].table if arg in fields else sources[arg.removeprefix("rows_")]
        children = {e.left for e in schema.edges if e.right == owner}
        if children:
            details[f"event{i}"] = (
                f"{name}. Does it require existence or absence of related events? Do not count the same entity twice.",
                {"no": "Measure these records directly"}
                | {
                    mode + k: f"{label} {t}"
                    for k, t in sources.items()
                    if t in children
                    for mode, label in (("yes", "At least one related"), ("not", "No related"))
                },
            )
    if not labels:
        return
    if rate:
        for key, name in labels.items():
            details["scale" + key] = (
                name + ". What is returned?",
                {
                    "value": "Raw measure",
                    "fraction": "Fraction 0 to 1",
                    "percent": "Percentage 0 to 100",
                },
            )
            details["den" + key] = (
                name + ". Denominator if a fraction or percentage?",
                {"same": "Same measure without its specific conditions"}
                | {k: v for k, v in labels.items() if k != key},
            )
    bounds = list(thresholds(question))[:4]
    for j, (op, v) in enumerate(bounds):
        details[f"having{j}"] = (
            f"Which result must satisfy {COMPARISONS[op]} {v.label} AFTER grouping?",
            {"no": "Not a group threshold"} | labels,
        )
    ns = limits(question)
    details["limit"] = (
        "Final row limit, ignoring thresholds?",
        {"no": "Unlimited"} | {k: str(v) for k, v in ns.items()},
    )
    for i in range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1):
        details[f"s{i}"] = (f"Final sort key #{i}?", {"stop": "None"} | _order_options(width))
    votes = {
        k: v for k, v in first.items() if not k.startswith("scope_") and k != "population"
    } | ask(client, state, details)
    for chosen, changes in alternatives(votes, limit=40):

        def restrictions(prefix, chosen=chosen):
            return tuple(
                Condition(fields[k], opts[chosen[prefix + k]])
                for k, opts in tests.items()
                if chosen.get(prefix + k) in opts
            )

        outputs = []
        try:
            for i in range(1, width + 1):
                op, arg = chosen[f"op{i}"], chosen[f"x{i}"]
                f = fields.get(arg)
                if (op == "raw") != (str(i) not in labels) or (not f and op != "count"):
                    raise InvalidPlan("Invalid output")
                if op in {"sum", "avg"} and not numeric(f.kind):
                    raise InvalidPlan("Expected numeric measure")
                value = Output(f, op, chosen.get(f"grain{i}", "plain"))
                if op == "raw":
                    outputs.append(value)
                    continue
                event = chosen.get(f"event{i}", "no")
                den = chosen.get(f"den{i}", "same")
                outputs.append(
                    Metric(
                        f.table if f else sources[arg.removeprefix("rows_")],
                        value,
                        restrictions(f"local{i}_"),
                        sources.get(event[3:]),
                        event.startswith("not"),
                        chosen.get(f"scale{i}", "value"),
                        None if den == "same" else int(den),
                    )
                )
            checks = tuple(
                (int(chosen[f"having{j}"]), op, v)
                for j, (op, v) in enumerate(bounds)
                if chosen[f"having{j}"] != "no"
            )
            plan = Plan(
                root,
                tuple(trees[int(chosen["tree"])]),
                (),
                order=_sort(chosen, width),
                limit=ns.get(chosen["limit"]),
            )
            yield (
                _assemble(
                    schema,
                    plan,
                    sources[initial["population"]],
                    outputs,
                    restrictions("base_"),
                    checks,
                    shape.get("zero", False),
                ),
                {"conditional": changes},
            )
        except InvalidPlan:
            continue
