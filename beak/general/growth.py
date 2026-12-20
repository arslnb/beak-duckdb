"""Compare growth at a shared entity grain without joining individual observations."""

import re
from dataclasses import replace
from itertools import combinations, permutations

from .algebra import COMPARISONS, Field, InvalidPlan, Output, Plan, numeric, temporal
from .branches import AlignedPlan
from .choices import alternatives, ask, best
from .comparison import _full_year, _month_grain, _pair, _predicate, _recurring_months
from .formulas import Formula, Measure
from .literals import _QUOTED, limits
from .metrics import _ROWS, _output
from .pooled import _roles
from .ranges import _calendar
from .report import Report, _order_options, _sort, constraints
from .streams import _paths

_SIGNAL = re.compile(
    r"\b(?:growth|grew|grow\w*|outpac\w*|faster|slower|increas\w*|declin\w*|"
    r"(?:relative|percentage|percent) change|change rates?|ratios?)\b",
    re.IGNORECASE,
)
_RESULTS = {
    "base": "Starting aggregate",
    "current": "Ending aggregate",
    "delta": "Absolute change",
    "factor": "Ending / starting value",
    "growth": "Relative growth as a fraction",
    "pct": "Relative growth multiplied by 100",
}


def _dates(fields, spans, recurring):
    calendars = {}
    for key, f in fields.items():
        if temporal(f.kind):
            calendars[key] = (f, None)
        elif (part := _calendar(f)) and part[1] == "year":
            if all(map(_full_year, spans)) and not recurring:
                calendars[key] = (f, None)
            elif all(map(_month_grain, spans)):
                for k, month in fields.items():
                    if month.table == f.table and _calendar(month) == (part[0], "month"):
                        calendars[f"{key}_{k}"] = (f, month)
    return calendars


def _branch(owner, paths, groups, measure, calendar, spans, recurring, filters):
    event, month = calendar
    required = {event.table, *(g.table for g in groups), *(f.table for f, _ in filters)}
    if measure.field:
        required.add(measure.field.table)
    required.update(f.table for _, f in measure.steps)
    if not required <= paths.keys() or (measure.field and measure.field.table != owner):
        raise InvalidPlan("Unbound growth calculation")
    tree = tuple(dict.fromkeys(e for t in sorted(required) for e in paths[t]))
    a, b = (_predicate(event, p, month) for p in spans)
    conditions = [("where", f"({a} OR {b})")]
    if recurring:
        arg = month.sql if month else f"month({event.sql})"
        conditions.append(("where", f"{arg} IN ({', '.join(map(str, recurring))})"))
    conditions.extend(("where", sql) for _, sql in filters)
    # Distinguish absent events from a legitimate zero COUNT on nullable values.
    conditions.extend(("having", f"count(*) FILTER (WHERE {p}) > 0") for p in (a, b))
    outputs = tuple(Output(f) for f in groups) + tuple(
        Formula("value", replace(measure, condition=p)) for p in (a, b)
    )
    return Report(Plan(owner, tree, outputs), tuple(conditions), False, (), False)


def _terms(i):
    a, b = f"base{i}", f"current{i}"
    change = f"({b} - {a})"
    rate = f"({change} / nullif({a}, 0))"
    return {
        "base": a,
        "current": b,
        "delta": change,
        "factor": f"({b} / nullif({a}, 0))",
        "growth": rate,
        "pct": f"(100.0 * {rate})",
    }


def _keys(schema, paths):
    # Keep the full identity, even if only a possibly non-unique label is displayed.
    shared = set.intersection(*(set(p) for p in paths))
    result = {}
    for table in sorted(shared):
        declared = schema.unique_keys.get(table) or schema.indexed_keys.get(table)
        targets = {tuple(b for _, b in p[table][-1].pairs) for p in paths}
        if not declared and len(targets) != 1:
            continue
        for names in declared or sorted(targets):
            key = tuple(Field(table, c, schema.tables[table][c]) for c in names)
            if key:
                result[f"k{len(result)}"] = key
    return result


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Select two to four event populations, comparing two observed periods in each."""
    if not trees or len(fields) > 65 or not _SIGNAL.search(_QUOTED.sub(" ", question)):
        return
    tables = {f.table for f in fields.values()}
    allowed = {root, *tables, *(e.right for tree in trees for e in tree)}
    leaves = sorted(tables - {e.right for e in schema.edges if e.left in allowed})
    if not 2 <= len(leaves) <= 10 or not 1 <= int(shape["width"]) <= 12:
        return
    text, recurring = _recurring_months(question)
    spans, items = _pair(text, today)
    if not spans:
        # Other growth verbs can leave two named endpoints merged into one interval.
        split = re.sub(
            r"(?<=\d{4})\s*(?:to|through|[-–—])\s*(?=\d{4}\b)", " vs ", text, flags=re.IGNORECASE
        )
        if split != text:
            spans, items = _pair(split, today)
    if not spans or (recurring and not all(map(_full_year, spans))):
        return
    spans = tuple(sorted(spans, key=lambda p: p.start))
    calendars = _dates(fields, spans, recurring)
    if not calendars:
        return
    dated = {f.table for f, _ in calendars.values()}
    possible = [set(_paths(schema, t, leaves, allowed, trees[0])) for t in leaves]
    if not any(a & dated and b & dated and a & b for a, b in combinations(possible, 2)):
        return
    width = int(shape["width"])
    state = request + "\nSchema:\n" + schema.describe(allowed)
    state += f"\nStart period {spans[0].label}. End period {spans[1].label}. Common months: {recurring or 'all'}."
    first = {
        "layout": (
            "Are changes compared across independently aggregated sources for the same entities?",
            {
                "skip": "No",
                "list": "Show qualifying entities or measures",
                "count": "Count qualifying entities",
            },
        ),
        "tree": (
            "Which relationships identify the shared entities and time roles?",
            {
                str(i): ", ".join(f"{e.left}.{a}={e.right}.{b}" for e in tree for a, b in e.pairs)
                for i, tree in enumerate(trees)
            },
        ),
    }
    for i, t in enumerate(leaves):
        first[f"use{i}"] = (
            f"Compute a separate growth measure for {t}?",
            {"no": "No", "yes": "Yes"},
        )
    focus = best(ask(client, state, first))
    owners = [t for i, t in enumerate(leaves) if focus[f"use{i}"] == "yes"]
    if focus["layout"] == "skip" or not 2 <= len(owners) <= 4:
        return
    tree = tuple(trees[int(focus["tree"])])
    bound = {root, *(e.right for e in tree)}
    if not set(owners) <= bound:
        return
    paths = [_paths(schema, t, owners, bound, tree) for t in owners]
    for (target, _), links in _roles(client, schema, owners, bound - set(owners), state).items():
        for path, link in zip(paths, links, strict=True):
            path[target] = (link,)
    identities = _keys(schema, paths)
    if not identities:
        return
    tasks = {
        "key": (
            "At what shared entity identity is each source aggregated? Preserve complete composite keys.",
            {k: ", ".join(f.label for f in group) for k, group in identities.items()},
        ),
        "basis": (
            "Compare how the measures change between periods.",
            {"growth": "Relative growth rates", "delta": "Absolute changes"},
        ),
        "baseline": (
            "Which starting values are eligible for every source?",
            {
                "positive": "Strictly positive starting aggregates",
                "nonzero": "Nonzero including negative starting values",
                "present": "All non-null starting aggregates",
            },
        ),
    }
    for i, owner in enumerate(owners):
        own = {k: f.label for k, f in fields.items() if f.table == owner}
        dates = {
            k: a.label + (" and " + b.label if b else "")
            for k, (a, b) in calendars.items()
            if a.table in paths[i]
        }
        if not dates:
            return
        tasks[f"date{i}"] = (f"Date or calendar for both periods of {owner}?", dates)
        tasks[f"op{i}"] = (
            f"Which statistic within each period of {owner}?",
            {
                "rows": "Count rows",
                "unique": "Count distinct",
                "sum": "Total",
                "avg": "Mean",
                "count": "Non-null count",
            },
        )
        tasks[f"x{i}"] = (f"Which field begins the calculation on each {owner} record?", own)
        if any(numeric(fields[k].kind) for k in own):
            tasks[f"calc{i}"] = (
                f"Row arithmetic within the aggregate for {owner}? Ignore growth calculations.",
                {k: v[0] for k, v in _ROWS.items()},
            )
    tests = {}
    for k, f in fields.items():
        if temporal(f.kind) or _calendar(f):
            continue
        options = list(dict.fromkeys(constraints(f, items, text.casefold())))[:40]
        if options:
            tests[k] = {f"v{i}": v for i, v in enumerate(options)}
            tasks["filter_" + k] = (
                f"Explicit row restriction on {f.label} in both periods? Ignore growth conditions. Positive totals or nonzero baselines are aggregate conditions and must NOT filter individual events.",
                {"no": "None"} | tests[k],
            )
    second = ask(client, state, tasks)
    chosen = best(second)
    ids = identities[chosen["key"]]
    attrs = {k: f for k, f in fields.items() if f.table == ids[0].table}
    for i, field in enumerate(ids):
        if field not in attrs.values():
            attrs[f"id{i}"] = field
    labels = {k: f.label for k, f in attrs.items()}
    detail = {}
    for i, owner in enumerate(owners):
        if chosen[f"op{i}"] != "rows":
            template, steps = _ROWS[chosen.get(f"calc{i}", "plain")]
            for j in range(len(steps)):
                detail[f"arg{i}_{j}"] = (
                    f"{owner}: for {template}, X={fields[chosen[f'x{i}']].label}, choose {'YZW'[j]}.",
                    {k: f.label for k, f in fields.items() if f.table == owner and numeric(f.kind)},
                )
        labels.update({k + str(i): f"{v} for {owner}" for k, v in _RESULTS.items()})
    comparisons = {
        f"{i}_{op}_{j}": (i, op, j)
        for i, j in permutations(range(len(owners)), 2)
        for op in ("gt", "ge", "eq")
    }
    for i in range(len(owners) - 1):
        detail[f"test{i}"] = (
            f"Required comparison of {chosen['basis']} #{i + 1}? Ignore thresholds on the initial values.",
            {"no": "No further comparison"}
            | {
                k: f"{owners[a]} {COMPARISONS[op]} {owners[b]}"
                for k, (a, op, b) in comparisons.items()
            },
        )
    if len(owners) > 2:
        detail["combine"] = (
            "How do the growth comparisons combine?",
            {"and": "All must hold", "or": "Any may hold"},
        )
    ns = limits(text)
    if focus["layout"] == "list":
        for i in range(width):
            detail[f"out{i}"] = (
                f"Displayed column {i + 1} of {width}, excluding fields used only in comparisons?",
                labels,
            )
        for j in range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1):
            detail[f"s{j}"] = (
                f"Final sorting criterion #{j}?",
                {"stop": "None"} | _order_options(width),
            )
        detail["limit"] = (
            "Maximum displayed groups?",
            {"no": "All", "one": "One winner"} | {k: str(v) for k, v in ns.items() if v > 1},
        )
    votes = {k: v for k, v in second.items() if k != "key"} | ask(client, state, detail)
    for picked, changes in alternatives(votes, limit=40):
        try:
            count = focus["layout"] == "count"
            names = [] if count else [picked[f"out{i}"] for i in range(width)]
            if len(set(names)) != len(names):
                continue
            groups = tuple(dict.fromkeys((*ids, *(attrs[k] for k in names if k in attrs))))
            keys = tuple(f"key{i}" for i in range(len(groups)))
            prefix = "_growth"
            while any(t.casefold().startswith(prefix) for t in schema.tables):
                prefix += "_"
            expressions = {
                k: f"{prefix}0.{keys[groups.index(f)]}" for k, f in attrs.items() if f in groups
            }
            inputs, checks = [], []
            filters = [
                (fields[k], opts[picked["filter_" + k]])
                for k, opts in tests.items()
                if picked["filter_" + k] != "no"
            ]
            if any(not any(f.table in p for p in paths) for f, _ in filters):
                continue
            for i, owner in enumerate(owners):
                out = _output(i, fields, picked)
                metric = out.left if isinstance(out, Formula) else Measure(out.field, out.op)
                branch = _branch(
                    owner,
                    paths[i],
                    groups,
                    metric,
                    calendars[picked[f"date{i}"]],
                    spans,
                    recurring,
                    [(f, v) for f, v in filters if f.table in paths[i]],
                )
                inputs.append((f"{prefix}{i}", (f"base{i}", f"current{i}"), branch))
                expressions.update({k + str(i): v for k, v in _terms(i).items()})
                checks.extend((f"base{i} IS NOT NULL", f"current{i} IS NOT NULL"))
                if picked["baseline"] != "present":
                    checks.append(f"base{i} {'>' if picked['baseline'] == 'positive' else '<>'} 0")
            basis = picked["basis"]
            conditions = []
            for i in range(len(owners) - 1):
                if test := comparisons.get(picked[f"test{i}"]):
                    a, op, b = test
                    conditions.append(
                        f"{expressions[basis + str(a)]} {COMPARISONS[op]} {expressions[basis + str(b)]}"
                    )
            if conditions:
                checks.append(
                    "("
                    + (" OR " if picked.get("combine") == "or" else " AND ").join(conditions)
                    + ")"
                )
            elif count or all(k in attrs for k in names):
                continue
            columns = ("count(*)",) if count else tuple(expressions[k] for k in names)
            limit = ns.get(picked.get("limit"), 1 if picked.get("limit") == "one" else None)
            yield (
                AlignedPlan(
                    root,
                    tree,
                    tuple(inputs),
                    keys,
                    columns,
                    "inner",
                    _sort(picked, width),
                    limit,
                    " AND ".join(checks),
                ),
                {"growth": owners, "choices": changes},
            )
        except InvalidPlan:
            continue
