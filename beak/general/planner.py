"""A catalog-independent sequence of Jev decisions for relational reports."""

import json
import re
from dataclasses import replace
from datetime import date
from itertools import chain

import duckdb

from beak.jev import JevClient

from . import (
    aliases,
    align,
    arithmetic,
    assemble,
    bands,
    bundles,
    calendar_keys,
    calendar_pivot,
    caps,
    cohorts,
    comparison,
    conditional,
    deduplicate,
    durations,
    eligibility,
    entities,
    event_links,
    event_match,
    extrema,
    filter_ownership,
    filters,
    formulas,
    frequency,
    grain_review,
    group_gate,
    growth,
    identity,
    join_search,
    layers,
    membership,
    metrics,
    nested,
    normalizers,
    ordering,
    parallel_aggregates,
    peers,
    pooled,
    population,
    precision,
    predicate_beam,
    projection,
    quantified,
    reconcile,
    relations,
    repairs,
    report,
    roles,
    sequence,
    sets,
    source_review,
    source_support,
    stage_search,
    stages,
    streams,
    subtotals,
    summaries,
    timeseries,
)
from .algebra import (
    Field,
    InvalidPlan,
    Output,
    Plan,
    Test,
    Window,
    bind,
    bind_physical,
    numeric,
    temporal,
)
from .branches import branch_candidates
from .choices import CALC, COMPARE, JOIN, OPS, SETS, TIME, WINDOW, alternatives, ask, best, count
from .literals import _QUOTED, final_limit, limits, literals, ranking_limits
from .schema import Schema


def _decline(reason):
    return {"status": "unsupported", "message": reason}


def _clarify(key, schema):
    options = {
        "dataset": {t: t for t in schema.tables},
        "aggregate": {k: OPS[k] for k in ("sum", "avg", "min", "max", "count")},
        "measure": {
            c: c for cols in schema.tables.values() for c, kind in cols.items() if numeric(kind)
        }
        | {"rows": "Count records"},
        "group": {
            "none": "Overall",
            **{c: c for cols in schema.tables.values() for c in cols},
            **{t: t for t in ("month", "year", "week", "day", "quarter")},
        },
    }[key]
    message = {
        "dataset": "Which dataset should I use?",
        "aggregate": "How should I summarize the values?",
        "group": "How should I break down the result?",
        "measure": "Which quantity should I measure?",
    }[key]
    return {"status": "clarify", "message": message, "key": key, "options": options}


def _shape(client, schema, request, choices):
    tables = {f"t{i}": name for i, name in enumerate(schema.tables)}
    tasks = {
        **relations.SHAPE_TASKS,
        "root": (
            "Which table supplies the primary records being counted, aggregated or listed? Choose the main outer table to keep, ignoring data used only in comparisons or qualifying events.",
            tables,
        ),
        "width": (
            "Exactly how many columns in the final SELECT, counting each requested group label, attribute and measure once? Ignore filters and unrequested calculations.",
            count(32, 1) | {"many": "More than 32 columns"},
        ),
        "filters": (
            "How many individual row restrictions? Count each literal or column comparison once and a calendar interval once. Include conditional and inner row filters. Exclude JOIN keys, HAVING, top N, ranking and comparisons to aggregates.",
            count(20) | {"many": "More than 20"},
        ),
        "sorts": (
            "Number of final ORDER BY keys requested, including tie breaks and implied ranking. Zero if unspecified.",
            count(16),
        ),
        "join": ("How should unmatched records be treated?", JOIN),
        "distinct": (
            "Is SELECT DISTINCT needed to deduplicate output rows? Not needed for GROUP BY or count distinct.",
            {"no": "No", "yes": "Yes"},
        ),
        "having": (
            "Is a threshold on a per-group aggregate requested? Ignore row filters, comparisons with means, and ordering.",
            {"no": "No", "yes": "Yes, HAVING"},
        ),
        "window": ("Which window operation is needed, if any?", WINDOW),
        "set": ("Does the question require a set operation?", SETS),
        "ambiguity": (
            "Is the user missing a crucial choice? Use normal meanings and implied choices where clear. Absence of a filter or grouping is fine.",
            {
                "none": "Specific enough to answer or structurally complex",
                "dataset": "Unclear which of multiple plausible base datasets",
                "measure": "No indication of what quantity to measure",
                "aggregate": "Unclear which statistic to compute",
                "group": "A breakdown is explicitly required but by what is missing",
            },
        ),
    }
    if re.search(r"\b(roll[ -]?up|subtotals?|grand total)\b", request, re.IGNORECASE):
        tasks["rollup"] = (
            "Include subtotal rows for each prefix and a grand total?",
            {"yes": "ROLLUP", "no": "Ordinary groups"},
        )
    aggregates = re.findall(
        r"\b(?:average|mean|total|sum|count|number|maximum|minimum|median|max|min)s?\b",
        request,
        re.IGNORECASE,
    )
    if len(aggregates) >= 2:
        tasks["reduce"] = (
            "Does a single measure require re-aggregating the results of an inner GROUP BY? Multiple side-by-side metrics do not. Ignore ranking, percentages and comparisons.",
            {
                "none": "No, one level of aggregation",
                "avg": "Average of group metrics",
                "sum": "Sum of group metrics",
                "min": "Smallest group metric",
                "max": "Largest group metric",
                "median": "Median of group metrics",
                "count": "Count groups",
            },
        )
    for key, t in tables.items():
        tasks[key] = (
            f"Is table {t} needed for any part of this answer? Include fields for restrictions and lookups. Do not add lookups if a foreign key suffices.",
            {"yes": "Required", "no": "Unnecessary"},
        )
    desc = "\n".join(f"{t}({', '.join(cols)})" for t, cols in schema.tables.items())
    votes = ask(client, "Available tables and columns:\n" + desc + "\n" + request, tasks)
    shape = best(votes)
    root = choices.get("dataset", tables[shape["root"]])
    if (
        shape["ambiguity"] == "dataset"
        and "dataset" not in choices
        and len(tables) > 1
        and votes["root"]["probabilities"][shape["root"]] >= 0.85
    ):
        # Re-evaluate apparent ambiguity with relationship information. Require
        # two independent judgments to agree before suppressing a clarification.
        check = ask(
            client,
            request + "\nSchema and links:\n" + schema.describe(),
            {
                "confirm": (
                    "Which table's records are requested? Interpret terms by their ordinary sense and prefer the table whose fields best support that meaning. Ignore tables used only for descriptive lookups.",
                    tables | {"unsure": "The type of record is genuinely ambiguous or missing."},
                ),
                "support": (
                    "Does the user identify a source through their choice of event, action or object? A bare total, an amount or a shared dimension alone is insufficient.",
                    {
                        "yes": "Event type or record source is specified or clearly implied.",
                        "no": "Would have to guess.",
                    },
                ),
            },
        )
        supported = check["support"]["probabilities"]["yes"] >= 0.65
        confirmed = check["confirm"]["probabilities"].get(shape["root"], 0) >= 0.8
        if supported and not confirmed and max(check["confirm"]["probabilities"].values()) < 0.8:
            # A dense join graph can make the supporting lookup look like
            # the requested source. Check the event independently of links.
            menu = {key: f"{t}: {', '.join(schema.tables[t])}" for key, t in tables.items()}
            only_request = request.partition("User report request: ")[2].split("\n")[0]
            event = ask(
                client,
                "User report: " + only_request,
                {
                    "source": (
                        "Based on the action or event being measured, which table is the most natural fit? Distinguish completed activity from requests, records and metadata. A metric or group name alone is insufficient.",
                        menu | {"none": "No clear event specified"},
                    )
                },
            )["source"]
            confirmed = event["probabilities"].get(shape["root"], 0) >= 0.90
        if (
            (supported and confirmed)
            or source_review.resolved(client, schema, request, choices, votes, check)
            or source_support.resolved(client, schema, request, choices, votes, check)
        ):
            shape["ambiguity"] = "none"
    selected = {name for k, name in tables.items() if shape[k] == "yes"} | {root}
    if shape["join"] == "anti" and len(selected) > 1:
        # Absence of a related record already means zero matches.
        shape["having"] = "no"
        shape["set"] = "none"
    shape["zero"] = bool(
        re.search(
            r"\bzero\b|\b0 (?:if|when|for)\b",
            request.split("User report request:")[-1],
            re.IGNORECASE,
        )
    )
    shape["chronology"] = report.chronology(request.split("User report request:")[-1])
    return shape, root, selected


def _fields(client, schema, selected, request):
    fields = {
        f"f{i}": Field(t, c, kind, schema.terms.get((t, c), ()))
        for i, (t, c, kind) in enumerate(
            (t, c, kind)
            for t, cols in schema.tables.items()
            if t in selected
            for c, kind in cols.items()
        )
    }
    if len(fields) <= 54:
        return fields
    tasks = {
        k: (
            f"Is {field.label} needed in SELECT, filters, grouping or ordering? Ignore keys needed only for joins.",
            {"yes": "Use", "no": "Omit"},
        )
        for k, field in fields.items()
    }
    votes = ask(client, request, tasks)
    ranked = sorted(fields, key=lambda k: -votes[k]["probabilities"]["yes"])
    return {k: fields[k] for k in ranked[:54]}


def _outline(shape, fields, values, ns, question, trees):
    cols = {k: f.label for k, f in fields.items()}
    tasks = {}
    for i in range(1, int(shape["width"]) + 1):
        slot = f"final SELECT column #{i} (1-based), including grouping fields"
        tasks[f"out{i}"] = (
            f"Main field for {slot}? Follow explicit return order, otherwise group keys before measures. Choose left operand for a formula.",
            cols | {"rows": "Row count COUNT(*)"},
        )
        tasks[f"op{i}"] = (f"How is {slot} calculated? Use the requested output order.", OPS)
        if re.search(r"\bround(?:ed|ing)?\b|decimal places", question, re.IGNORECASE):
            tasks[f"digits{i}"] = (
                f"Decimal places for explicit rounding of {slot}?",
                {"no": "No rounding"} | count(8),
            )
    for i in range(1, int(shape["filters"]) + 1):
        slot = f"row restriction #{i} in order of mention, 1-based. Include conditional aggregate tests. Ignore join keys, group thresholds and limits"
        tasks[f"lhs{i}"] = (f"Which field is restricted by {slot}?", cols)
        tasks[f"cmp{i}"] = (
            f"Comparison for {slot}?",
            COMPARE
            | {
                "contains": "Contains text",
                "starts_with": "Starts with",
                "ends_with": "Ends with",
                "excludes": "Does not contain",
            },
        )
        tasks[f"val{i}"] = (
            f"Which literal for {slot}? Prefer a full resolved interval for dates.",
            {k: v.label for k, v in values.items()}
            | {"field": "Compare with another column", "absent": "No such restriction"},
        )
    if int(shape["filters"]) > 1:
        tasks["combine"] = (
            "How should multiple filters be combined?",
            {
                "and": "All must hold, including range bounds",
                "values": "OR alternative equalities on same attribute, AND across attributes",
                "or": "At least one of all conditions",
            },
        )
    if shape.get("reduce", "none") != "none":
        tasks["entity"] = (
            "Which extra entity key defines the inner groups before they are aggregated again?",
            cols,
        )
        tasks["inner"] = (
            "Which operation calculates the INNER metric per entity?",
            {k: v for k, v in OPS.items() if k != "raw"},
        )
        tasks["arg"] = (
            "Which field is the argument of the INNER aggregate?",
            cols | {"rows": "Count rows"},
        )
    if shape["having"] == "yes":
        tasks["harg"] = ("Main field of the aggregate in HAVING?", cols | {"rows": "Count rows"})
        tasks["hop"] = (
            "Aggregation for the HAVING threshold?",
            {k: v for k, v in OPS.items() if k != "raw"},
        )
        tasks["hcmp"] = ("Comparison for HAVING?", COMPARE)
        tasks["hval"] = (
            "Numeric HAVING threshold?",
            {k: v.label for k, v in values.items() if v.kind == "number"}
            | {"absent": "Not stated"},
        )
    if shape["window"] != "none":
        tasks["warg"] = ("Main value being compared, accumulated or ranked?", cols)
        tasks["wpart"] = (
            "Which column defines the partition, i.e. restart the comparison or ranking for each value of this field?",
            cols | {"all": "Entire population"},
        )
        tasks["wop"] = ("How to aggregate the main value BEFORE applying the window?", OPS)
        if shape["window"] not in ("percent", "share", "above", "below"):
            tasks["worder"] = (
                "Sort within the window by which field? Choose metric for ordering by the calculated measure itself.",
                cols | {"metric": "Window's main value or aggregated metric"},
            )
            tasks["wdir"] = (
                "Ordering inside the window?",
                {"asc": "Smallest or earliest first", "desc": "Largest or latest first"},
            )
        if shape["window"] not in ("above", "below", "top"):
            tasks["wslot"] = (
                "Which 1-based output position contains the window calculation?",
                count(int(shape["width"]), 1),
            )
    if len(trees) > 1:
        tasks["path"] = (
            "Select the most appropriate join path including the correct roles.",
            {f"p{i}": _path_label(tree) for i, tree in enumerate(trees)},
        )
    tasks["limit"] = (
        "What is the explicit or implied maximum number of result rows? Ignore thresholds on a field. For top per group select the per-group count.",
        {"no": "All matching rows", "one": "Return the single highest or lowest"}
        | {k: f"Top or bottom {n} rows" for k, n in ns.items() if n != 1},
    )
    tasks.update(relations.questions(shape, fields, values, trees))
    return tasks


def _path_label(tree):
    return ", ".join(f"{e.left}.{a}={e.right}.{b}" for e in tree for a, b in e.pairs)


def _details(shape, fields, outline, values):
    cols = {k: f.label for k, f in fields.items()}
    tasks = {}
    outputs = {}
    for i in range(1, int(shape["width"]) + 1):
        field = fields.get(outline[f"out{i}"])
        op = outline[f"op{i}"]
        label = f"#{i} {op}({field.label if field else '*'})"
        outputs[f"o{i}"] = label
        if field:
            tasks[f"confirm{i}"] = (
                f"Given that output #{i} uses {field.label}, which operation on this field is requested? Use raw for labels or grouping keys. Treat provisional operations as fallible.",
                OPS,
            )
        if field and temporal(field.kind):
            tasks[f"calc{i}"] = (
                f"Which time transformation for output {label}?",
                TIME | {"days": CALC["days"]},
            )
        elif field and numeric(field.kind) and op not in ("unique", "count"):
            tasks[f"calc{i}"] = (
                f"Does output {label} require a formula? A = {field.label}. Use plain for a stored measure or label.",
                CALC,
            )
        if f"calc{i}" in tasks:
            others = {
                k: other.label
                for k, other in fields.items()
                if other != field
                and (temporal(other.kind) if temporal(field.kind) else numeric(other.kind))
            }
            tasks[f"rhs{i}"] = (
                f"Second operand if output {label} uses a formula? Assume a formula only if needed.",
                others | {"none": "No other operand"},
            )
    for i in range(1, int(shape["filters"]) + 1):
        lhs = outline[f"lhs{i}"]
        value = outline[f"val{i}"]
        if value == "field":
            tasks[f"other{i}"] = (
                f"Which second column to compare with {cols[lhs]} in restriction #{i}?",
                cols,
            )
        if value == "absent":
            continue
        v = values[value].label if value in values else value
        scopes = {"where": "Restrict all rows before aggregation"}
        if shape["set"] != "none":
            scopes |= {"first": "First set only", "second": "Second set only"}
        if len(outputs) > 1:
            scopes.update(
                {
                    f"metric{i}": "Conditional aggregate only for " + label
                    for i, label in enumerate(outputs.values(), 1)
                    if outline[f"op{i}"] != "raw"
                }
            )
        if len(scopes) > 1:
            tasks[f"scope{i}"] = (
                f"Where does restriction #{i} ({cols[lhs]} and {v}) apply? Only use a conditional aggregate if the other metrics use DIFFERENT subsets.",
                scopes,
            )
    sort_count = int(shape["sorts"])
    if outline["limit"] != "no" and shape["window"] != "top":
        sort_count = max(sort_count, 1)
    for i in range(1, min(sort_count, len(outputs)) + 1):
        tasks[f"sort{i}"] = (
            f"Which output is sort key #{i} in the final ORDER BY? Honor tie-breaking instructions.",
            outputs,
        )
        tasks[f"dir{i}"] = (
            f"Direction of sort key #{i} in final ORDER BY? Default to ascending for dates, names and ties.",
            {"asc": "Ascending", "desc": "Descending"},
        )
    for key, field in fields.items():
        if field.kind == "BOOLEAN" and key not in outline.values():
            scopes = {
                "ignore": "Not a constraint",
                "all_true": "True for all rows",
                "all_false": "False for all rows",
            }
            for i, label in enumerate(outputs.values(), 1):
                if outline[f"op{i}"] != "raw" and len(outputs) > 1:
                    scopes[f"yes{i}"] = f"True only within {label}"
                    scopes[f"no{i}"] = f"False only within {label}"
            tasks["flag_" + key] = (
                f"Does the question restrict {field.label}? Require an explicit reference to this property.",
                scopes,
            )
    return tasks, outputs


def _dependencies(shape, votes):
    # Unused operands and absent restrictions otherwise crowd out real SQL
    # variants, especially when Jev assigns several answers equal weight.
    slots = {}
    for i in range(1, int(shape["width"]) + 1):
        if f"calc{i}" in votes:
            slots[f"rhs{i}"] = (f"calc{i}", CALC.keys() - {"plain"})
    for i in range(1, int(shape["filters"]) + 1):
        key = f"val{i}"
        for prefix in ("lhs", "cmp", "scope"):
            slots[prefix + str(i)] = (key, votes[key]["probabilities"].keys() - {"absent"})
        slots[f"other{i}"] = (key, {"field"})
    return slots


def _plans(schema, shape, root, trees, fields, values, ns, votes, *, limit=48):
    ordinary = alternatives(votes, limit=limit, dependencies=_dependencies(shape, votes))
    compatible = predicate_beam.repairs(schema, shape, root, trees, fields, values, votes)
    for chosen, changes in chain(ordinary, compatible, predicate_beam.projections(votes)):
        try:
            outputs = []
            for i in range(1, int(shape["width"]) + 1):
                field = fields.get(chosen[f"out{i}"])
                op = chosen[f"op{i}"]
                if not field and op != "count":
                    raise InvalidPlan("Missing field")
                digits = chosen.get(f"digits{i}", "no")
                calc = chosen.get(f"calc{i}", "plain")
                outputs.append(
                    Output(
                        field,
                        op,
                        calc,
                        fields.get(chosen.get(f"rhs{i}")),
                        int(digits) if digits != "no" else None,
                    )
                )
            tests = []
            for i in range(1, int(shape["filters"]) + 1):
                literal = chosen[f"val{i}"]
                if literal == "absent":
                    continue
                value = (
                    fields.get(chosen.get(f"other{i}")) if literal == "field" else values[literal]
                )
                if not value:
                    raise InvalidPlan("Missing comparison operand")
                tests.append(
                    Test(
                        fields[chosen[f"lhs{i}"]],
                        chosen[f"cmp{i}"],
                        value,
                        chosen.get(f"scope{i}", "where"),
                    )
                )
            for key, scope in chosen.items():
                if not key.startswith("flag_") or scope == "ignore":
                    continue
                truth = "true" if scope.startswith("yes") or scope == "all_true" else "false"
                flag = next(
                    (v for v in values.values() if v.kind == "bool" and v.value == truth), None
                )
                target = "where" if scope.startswith("all_") else "metric" + scope.lstrip("yesno")
                if flag:
                    tests.append(Test(fields[key[5:]], "eq", flag, target))
            having = None
            if shape["having"] == "yes":
                field = fields.get(chosen["harg"])
                if chosen["hval"] == "absent":
                    raise InvalidPlan("Missing threshold")
                having = (
                    Output(field, chosen["hop"]),
                    Test(
                        field or next(iter(fields.values())),
                        chosen["hcmp"],
                        values[chosen["hval"]],
                        "having",
                    ),
                )
            order = []
            for i in range(1, len(outputs) + 1):
                if f"sort{i}" not in chosen:
                    break
                index = int(chosen[f"sort{i}"][1:])
                if index not in {n for n, _ in order}:
                    order.append((index, chosen[f"dir{i}"] == "desc"))
            n = ns.get(chosen["limit"], 1 if chosen["limit"] == "one" else None)
            win = None
            if shape["window"] != "none":
                win = Window(
                    shape["window"],
                    fields.get(chosen["wpart"]),
                    fields[chosen["warg"]],
                    fields.get(chosen.get("worder")),
                    chosen.get("wdir") == "desc",
                    chosen["wop"],
                    n or 1,
                    shape.get("include_ties", False),
                )
                if win.kind == "top":
                    n = None
                    if (direction := shape.get("chronology")) and win.aggregate == "raw":
                        dates = [o.field for o in outputs if o.field and temporal(o.field.kind)]
                        if len(dates) == 1:
                            win = replace(win, order=dates[0], desc=direction == "desc")
            tree = trees[int(chosen.get("path", "p0")[1:])]
            join = shape["join"] if tree else "inner"
            if "inner" in chosen:
                outputs[-1] = Output(fields.get(chosen["arg"]), chosen["inner"])
                entity = fields.get(chosen.get("entity"))
                measure = outputs[-1]
                if (
                    shape.get("once")
                    and measure.op == "sum"
                    and entity
                    and measure.field
                    and entity.table == measure.field.table
                    and any(
                        (entity.column,) in keys.get(entity.table, ())
                        for keys in (schema.unique_keys, schema.indexed_keys)
                    )
                ):
                    # A verified record has a single value. An intervening
                    # many-to-many join may have repeated that same value.
                    outputs[-1] = replace(measure, op="max")
            plan = Plan(
                root,
                tuple(tree),
                tuple(outputs),
                tuple(tests),
                tuple(order),
                n,
                shape["distinct"] == "yes",
                join,
                chosen.get("combine", "and"),
                having,
                win,
                int(chosen["wslot"]) if "wslot" in chosen else None,
                shape["set"] if shape["set"] != "none" else None,
                reduce_by=fields.get(chosen.get("entity")),
                reduce_op=shape.get("reduce"),
                rollup=shape.get("rollup") == "yes",
                reverse_rollup=shape.get("reverse_rollup", False),
                zero=shape.get("zero", False),
            )
            plan = calendar_keys.ground(schema, plan)
            if plan.rollup and shape.get("sort_groups") and order:
                dimensions = [(i, False) for i, out in enumerate(outputs, 1) if not out.aggregate]
                scores = [(i, desc) for i, desc in order if outputs[i - 1].aggregate]
                if scores:
                    plan = replace(plan, order=(*scores, *dimensions))
            if len(outputs) == 1 and outputs[0].aggregate and not win and not plan.set_op:
                plan = replace(plan, limit=None, order=())
            if not order and not plan.set_op:
                # Grouped reports share a deterministic output policy with the catalog compiler.
                groups = [
                    i for i, o in enumerate(outputs, 1) if not o.aggregate and plan.window_slot != i
                ]
                metrics = [i for i, o in enumerate(outputs, 1) if o.aggregate]
                if groups and metrics:
                    period = any(
                        outputs[i - 1].calc in {"year", "quarter", "month", "week", "day"}
                        for i in groups
                    )
                    ordering = [] if period else [(metrics[0], True)]
                    plan = replace(plan, order=(*ordering, *((i, False) for i in groups)))
            if shape.get("relation", "none") != "none":
                try:
                    correlated = relations.apply(plan, shape, fields, values, chosen, trees)
                    yield correlated, changes | {"relation": shape["relation"]}
                except InvalidPlan:
                    pass
            if (
                shape.get("zero")
                and len({o.field.table for o in outputs if o.field and o.aggregate}) > 1
            ):
                yield from branch_candidates(schema, replace(plan, join="left"), changes, zero=True)
            yield from branch_candidates(schema, plan, changes, zero=shape.get("zero", False))
            yield plan, changes
            if plan.reduce_by:
                yield replace(plan, reduce_by=None, reduce_op=None), changes | {"reduce": "none"}
            if len(order) > 1 and (not changes or any(k.startswith("op") for k in changes)):
                # Positional sort choices often carry one direction across a tie-break.
                for first in (True, False):
                    by_key = ((order[0][0], first), *((i, False) for i, _ in order[1:]))
                    if by_key != tuple(order):
                        yield replace(plan, order=by_key), {"order": by_key}
            if plan.window and plan.window.aggregate != "raw":
                yield (
                    replace(plan, window=replace(plan.window, aggregate="raw")),
                    changes | {"wop": "raw"},
                )
        except InvalidPlan:
            continue


def _combine(initial, focused):
    # Combine a positional vote and a second vote conditioned on the field name.
    a, b = initial["probabilities"], focused["probabilities"]
    probs = {k: 0.4 * a[k] + 0.6 * b[k] for k in a}
    return {"choice": max(probs, key=probs.get), "probabilities": probs}


def _include_ties(question):
    return bool(
        re.search(
            r"\b(?:(?:keep|include|retain|show|return|including) (?:all )?|with (?:all )?)ties\b",
            question,
            re.IGNORECASE,
        )
    )


def _display(question):
    text = _QUOTED.sub(" ", question).casefold()
    placement = set(re.findall(r"\bnulls? (?:come |placed )?(first|last)\b", text))
    return {
        "include_ties": _include_ties(text),
        "once": bool(
            re.search(
                r"\b(?:once per|exactly once|only once|regardless of (?:the )?(?:number|count))\b",
                text,
            )
        ),
        "nulls": placement.pop() if len(placement) == 1 else None,
        # Standard ROLLUP removes the rightmost column first. Reverse only
        # when the requested order explicitly starts by dropping the left.
        "reverse_rollup": bool(
            re.search(r"\b(?:subtotals?|roll[ -]?up) (?:from )?left[ -]to[ -]right\b", text)
            or re.search(
                r"\b(?:drop|remove|collapse) (?:the )?leftmost (?:key|field|column) first\b", text
            )
        ),
        "sort_groups": bool(
            re.search(r"\bthen (?:by )?all (?:the )?group(?:ing)? (?:fields|keys|columns)\b", text)
        ),
    }


def _review_one(client, state, sql):
    """Require agreement across three independent checks of one ambiguous candidate."""
    criteria = {
        "population": "Does the SQL use the right base records, include all requested groups and avoid duplicating observations across joins? Check distinct keys and handling of missing records.",
        "restriction": "Are all and only the requested restrictions present, in the proper scope? Check time boundaries, conditional counts, thresholds and negation.",
        "output": "Do the expressions, grouping level, units, requested column sequence, sorting, ties and row limit answer the original question exactly?",
    }
    checks = ask(
        client,
        state + "\nProposed DuckDB query:\n" + sql,
        {
            k: (prompt, {"fail": "Material problem or unclear", "pass": "Satisfied"})
            for k, prompt in criteria.items()
        },
    )
    support = {k: answer["probabilities"]["pass"] for k, answer in checks.items()}
    return {"choice": "q0" if min(support.values()) >= 0.85 else "reject", "checks": support}


def _components(client, request, sql, explicit_match=False):
    """Judge the selected SQL on its own without competing plans or prior scores."""
    grain = (
        "Are all and only the requested match keys and lookup links present? Explicit event matches intentionally contribute one row per matching combination. Include every requested event source."
        if explicit_match else
        "Does the query keep precisely the requested records, join on the right keys and avoid double counting? Check unmatched rows, repeated records and how independent measures are combined."
    )
    checks = {
        "keys": grain,
        "dates": "Check all restrictions against the source they constrain. Are all required date ranges and category filters present with no additional constraints?",
        "projection": "Does the SELECT return all and only the requested measures and identifiers in the exact order with the requested arithmetic and grouping? Check only these expressions.",
        "sort": "Are ordering, tie breaking and maximum result size as requested?",
    }
    answers = ask(
        client, request + "\nCandidate SQL:\n" + sql,
        {k: (q, {"fail": "No or unclear", "pass": "Yes"}) for k, q in checks.items()},
    )
    support = {k: answer["probabilities"]["pass"] for k, answer in answers.items()}
    return {"choice": "q0" if min(support.values()) >= 0.85 else "reject", "checks": support}


def _attach(schema, batch, expand, attach, metadata):
    """Bind at physical scope, widening the vote search only if nothing binds."""
    def batches():
        yield batch
        yield from expand(set(batch))

    for options in batches():
        result = {}
        for statement, changes in options.items():
            sql = attach(statement)
            if bind_physical(schema, sql):
                result[sql] = metadata | {"outer": changes}
        if result:
            return result
    return {}


class Planner:
    """Plan from schema metadata, natural language and explicit user replies alone."""

    def __init__(
        self, schema: Schema, *, client=None, today=None, context="", record_offers=False,
        category_menu=False, retry_stage_terms=False,
    ):
        self.schema = schema
        self.category_menu = category_menu
        self.retry_stage_terms = retry_stage_terms
        self.context = context
        self.offers = [] if record_offers else None
        self.client = client or JevClient()
        self.today = today or date.today()

    def decide(self, question, choices=None):
        schema = self.schema
        choices = choices or {}
        if (
            not schema.tables
            or len(schema.tables) > 150
            or not question.strip()
            or len(question) > 6000
        ):
            return _decline("Expected a report question and 1–150 tables.")
        for key, value in choices.items():
            if (
                key not in ("dataset", "aggregate", "group", "measure")
                or value not in _clarify(key, schema)["options"]
            ):
                return _decline("Invalid clarification.")
        request = f"Today: {self.today}. User report request: {json.dumps(question)}"
        if self.context:
            defined = "\n".join(
                line for line in self.context.splitlines() if not re.match(r"^\w+\(", line)
            )
            request = defined + "\n" + request
        if choices:
            request += "\nThe user's explicit selections take priority: " + json.dumps(choices)
        shape, root, selected = _shape(self.client, schema, request, choices)
        ambiguity = shape["ambiguity"]
        if (
            ambiguity != "none"
            and ambiguity not in choices
            and (ambiguity != "dataset" or len(schema.tables) > 1)
        ):
            return _clarify(ambiguity, schema)
        if shape["width"] == "many":
            return _decline("The request exceeds 32 output columns.")
        selected = calendar_keys.enrich(
            self.client, schema, selected, root, request, question, self.today
        )
        for graph, tables, anchor, rewrite in roles.expand(
            schema, selected, root, request, self.client
        ):
            result = self._propose(graph, tables, anchor, request, question, shape, rewrite)
            if graph is schema:
                return result
            if result["status"] == "ok":
                physical = rewrite(result["sql"])
                if bind_physical(schema, physical):
                    result["sql"] = physical
                    result["decisions"]["lookup_roles"] = sorted(set(tables) - schema.tables.keys())
                    return result
        return _decline("No valid lookup paths.")

    def _propose(self, schema, selected, root, request, question, shape, rewrite):
        trees = schema.trees(root, selected)
        offered = event_links.additional(self.client, schema, selected, root, request, question)
        if offered:
            trees = [*offered, *(tree for tree in trees if tree not in offered)]
        fields = _fields(self.client, schema, selected, request)
        if not fields:
            return _decline("No fields in the selected tables.")
        # Individual row predicates need slots. Multi-value ranges and lists
        # in the specialized generators use one choice per field instead.
        shape["row_limit"] = final_limit(question)
        shape.update(_display(question))
        candidates, base, expand = {}, None, None
        if trees and shape["filters"] != "many":
            candidates, base, expand = self._native(
                schema, selected, root, request, question, shape, trees, fields
            )
            # Include competing readings of the same measure in the first
            # review. The verifier can otherwise accept a plausible fraction
            # without ever seeing the requested numerator alongside it.
            if base is not None:
                candidates.update(
                    bind(
                        schema,
                        repairs.candidates(base, question),
                        max_plans=3,
                        row_limit=shape["row_limit"],
                        nulls=shape["nulls"],
                        exclude=candidates,
                    )
                )

                if self.category_menu and not any(t.field.kind == "VARCHAR" for t in base.tests):
                    candidates.update(
                        bind(
                            schema,
                            entities.candidates(
                                self.client, schema, fields, request, question, base, enabled=True
                            ),
                            max_plans=1,
                            row_limit=shape["row_limit"],
                            nulls=shape["nulls"],
                            exclude=candidates,
                        )
                    )

        labels = entities.Resolutions(
            self.client, schema, fields, request, question, enabled=self.category_menu
        )
        close = {}
        reviewed = {}
        leaders = {}

        def verify(batch):
            grain_review.year_labels(schema, question, batch)
            batch.update(labels.alternatives(batch))
            batch.update(filter_ownership.alternatives(schema, batch))
            batch.update(normalizers.alternatives(schema, question, batch))
            batch.update(precision.alternatives(schema, question, batch))
            if shape["row_limit"] is None:
                batch.update(caps.alternatives(question, batch))
            reviewed.update(batch)
            options = {f"q{i}": sql for i, sql in enumerate(batch)}
            if not options:
                return options, {"choice": "reject"}
            code_fields = [
                f.label for f in fields.values() if f.initials and any(f.sql in s for s in batch)
            ]
            notes = ""
            if code_fields:
                notes = (
                    "\nSampled values of these columns are single-letter codes. Check the filter encoding: "
                    + ", ".join(code_fields)
                )
            notes += labels.evidence(batch)
            review = ask(
                self.client,
                request + "\nSchema:\n" + schema.describe(selected) + notes,
                {
                    "verify": (
                        "Choose the SQL that answers the original request most faithfully. Check output order, group grain, joins, date bounds, arithmetic, filters and sorting. Aggregate independent child tables separately to avoid multiplying measures. Reject if every candidate omits a material requirement or has a wrong calculation.",
                        options | {"reject": "No faithful query"},
                    )
                },
            )["verify"]
            if review["choice"] == "reject":
                # Retain close runners-up for a single, independent review
                # after the search is exhausted. Never execute to break a tie.
                probabilities = review["probabilities"]
                key = max(options, key=probabilities.get)
                sql = options[key]
                leaders[sql] = probabilities[key]
                if probabilities["reject"] <= 0.72 and probabilities[key] >= 0.18:
                    close[sql] = (probabilities[key], batch[sql], notes)
            if self.offers is not None:
                # Audit only after voting. Execution always requires a separate
                # validator and remains outside this decision process.
                self.offers.append(
                    {
                        "sql": [rewrite(sql) for sql in options.values()],
                        "choice": review["choice"],
                    }
                )
            return options, review

        options, review = verify(candidates)
        attempts = []
        seen = set(candidates)
        if candidates:
            attempts.append(
                {"operation": "relational", "bound": len(candidates), "verdict": review["choice"]}
            )
        for generate in (
            reconcile.candidates,
            event_match.candidates,
            align.candidates,
            streams.candidates,
            sets.candidates,
            membership.candidates,
            bundles.candidates,
            filters.candidates,
            aliases.candidates,
            calendar_pivot.candidates,
            growth.candidates,
            comparison.candidates,
            quantified.candidates,
            cohorts.candidates,
            frequency.candidates,
            deduplicate.candidates,
            timeseries.candidates,
            durations.candidates,
            sequence.candidates,
            conditional.candidates,
            arithmetic.candidates,
            subtotals.candidates,
            metrics.candidates,
            population.candidates,
            peers.candidates,
            formulas.candidates,
            report.candidates,
            extrema.candidates,
            layers.candidates,
        ):
            if review["choice"] != "reject":
                break
            if generate in (reconcile.candidates, filters.candidates) and base is None:
                continue
            if not trees and generate not in (
                event_match.candidates,
                align.candidates,
                streams.candidates,
                sets.candidates,
                membership.candidates,
            ):
                break
            if generate is reconcile.candidates:
                proposals = generate(self.client, fields, request, question, base)
            elif generate is bundles.candidates:
                proposals = generate(
                    self.client, schema, root, trees, fields, request, question, shape, self.today,
                    base=base,
                )
            elif generate is filters.candidates:
                proposals = generate(self.client, fields, request, question, base, self.today)
            else:
                proposals = generate(
                    self.client, schema, root, trees, fields, request, question, shape, self.today
                )
            retry = bind(
                schema,
                proposals,
                max_plans=8,
                row_limit=shape["row_limit"],
                nulls=shape["nulls"],
                exclude=seen,
            )
            if retry:
                candidates = retry
                seen.update(retry)
                options, review = verify(candidates)
                attempts.append(
                    {
                        "operation": generate.__module__.rsplit(".", 1)[-1],
                        "bound": len(retry),
                        "verdict": review["choice"],
                    }
                )
        if review["choice"] == "reject":
            combined = self._pooled(schema, selected, request, question, shape["row_limit"])
            if combined:
                candidates = combined
                options, review = verify(candidates)
                attempts.append(
                    {"operation": "pooled", "bound": len(candidates), "verdict": review["choice"]}
                )
        if review["choice"] == "reject":
            composed = self._summaries(schema, fields, request, question, shape["row_limit"])
            if composed:
                candidates = composed
                options, review = verify(candidates)
                attempts.append(
                    {
                        "operation": "summaries",
                        "bound": len(candidates),
                        "verdict": review["choice"],
                    }
                )
        # Expand exactly the same Jev votes only after a veto. The first
        # viable plan still goes through the original independent check.
        if review["choice"] == "reject" and expand is not None:
            for retry in expand(seen):
                candidates = retry
                options, review = verify(candidates)
                attempts.append(
                    {
                        "operation": "expanded",
                        "bound": len(candidates),
                        "verdict": review["choice"],
                    }
                )
                if review["choice"] != "reject":
                    break
        if review["choice"] == "reject":
            retry = bind(
                schema,
                assemble.candidates(
                    self.client, schema, root, trees, request, question, shape, reviewed
                ),
                max_plans=7,
                row_limit=shape["row_limit"],
                nulls=shape["nulls"],
                exclude=reviewed,
            )
            if retry:
                candidates = retry
                options, review = verify(candidates)
                attempts.append(
                    {"operation": "assemble", "bound": len(retry), "verdict": review["choice"]}
                )
        if review["choice"] == "reject":
            retry = projection.proposals(
                self.client, schema, fields, request, question, leaders
            )
            if retry:
                candidates = retry
                options, review = verify(candidates)
                attempts.append(
                    {"operation": "projection", "bound": len(retry), "verdict": review["choice"]}
                )
        if review["choice"] == "reject" and close:
            sql = max(close, key=lambda s: close[s][0])
            _, detail, notes = close[sql]
            unique = [
                f"{t}({', '.join(key)})"
                for t in sorted(selected)
                for catalog in (schema.unique_keys, schema.indexed_keys)
                for key in catalog.get(t, ())
            ]
            if unique:
                notes += "\nUnique keys for this snapshot: " + ", ".join(unique)
            decision = _review_one(
                self.client, request + "\nSchema:\n" + schema.describe(selected) + notes, sql
            )
            verdict = decision["choice"]
            attempts.append({"operation": "focused_review", "bound": 1, "verdict": verdict})
            if self.offers is not None:
                self.offers.append({"sql": [rewrite(sql)], "choice": verdict})
            if verdict == "q0":
                candidates, options, review = {sql: detail}, {"q0": sql}, decision
        if review["choice"] == "reject":
            # Only reconsider a positively supported batch leader. A candidate
            # that already failed focused review cannot keep requesting votes.
            remaining = [
                sql for sql, support in leaders.items() if sql not in close and support >= 0.05
            ]
            if remaining:
                sql = max(remaining, key=leaders.get)
                detail = reviewed[sql]
                decision = _components(self.client, request, sql, "event_match" in detail)
                verdict = decision["choice"]
                attempts.append({"operation": "component_review", "bound": 1, "verdict": verdict})
                if self.offers is not None:
                    self.offers.append({"sql": [rewrite(sql)], "choice": verdict})
                if verdict == "q0":
                    candidates, options, review = {sql: detail}, {"q0": sql}, decision
        if review["choice"] == "reject":
            retry = join_search.proposals(self.client, schema, request, question, leaders, reviewed)
            if retry:
                candidates = retry
                options, review = verify(candidates)
                attempts.append(
                    {"operation": "join_search", "bound": len(retry), "verdict": review["choice"]}
                )
        for operation, generate in (
            ("eligibility", eligibility.proposals),
            ("group_gate", group_gate.proposals),
        ):
            if review["choice"] != "reject":
                break
            retry = generate(self.client, schema, fields, request, question, leaders, reviewed)
            if retry:
                candidates = retry
                options, review = verify(candidates)
                attempts.append(
                    {"operation": operation, "bound": len(retry), "verdict": review["choice"]}
                )
        route = stage_search.Route(self.client)
        # These searches can start from the grain of a derived relation even
        # when the physical tables have no single suitable spanning tree.
        for operation, proposals in (
            (
                "parallel_aggregates",
                parallel_aggregates.candidates(
                    self.client, schema, root, trees, fields, request, question, shape, self.today
                ),
            ),
            (
                "nested",
                nested.candidates(
                    self.client, schema, root, trees, fields, request, question, shape, self.today
                ),
            ),
            (
                "stages",
                stages.candidates(
                    route, schema, selected, request, question, shape, self.today
                ),
            ),
        ):
            if review["choice"] != "reject":
                break
            retry = bind(
                schema,
                proposals,
                max_plans=6,
                row_limit=shape["row_limit"],
                nulls=shape["nulls"],
                exclude=reviewed,
            )
            if retry:
                candidates = retry
                options, review = verify(candidates)
                attempts.append(
                    {"operation": operation, "bound": len(retry), "verdict": review["choice"]}
                )
        if review["choice"] == "reject" and route.turns:
            previous = max(
                (q for q in leaders if "stages" in reviewed[q]), key=leaders.get, default=""
            )
            for edit in route.explore(request + "\nSchema:\n" + schema.describe(selected), previous):
                retry = bind(
                    schema,
                    stages.candidates(
                        route, schema, selected, request, question, shape, self.today
                    ),
                    max_plans=5,
                    row_limit=shape["row_limit"],
                    nulls=shape["nulls"],
                    exclude=reviewed,
                )
                if retry:
                    candidates = {q: meta | {"revision": edit.label} for q, meta in retry.items()}
                    options, review = verify(candidates)
                    attempts.append(
                        {"operation": "stage_revision", "bound": len(retry), "verdict": review["choice"]}
                    )
        for operation, repair in (
            ("identity", identity.proposals),
            ("ordering", ordering.proposals),
        ):
            if review["choice"] != "reject":
                break
            retry = repair(self.client, schema, request, question, leaders, reviewed)
            if retry:
                candidates = retry
                options, review = verify(candidates)
                attempts.append(
                    {"operation": operation, "bound": len(retry), "verdict": review["choice"]}
                )
        if self.retry_stage_terms and review["choice"] == "reject" and route.seen:
            # Start again at the original grain. Unchanged requests share
            # their exact votes, including the intermediate relation layout.
            route.edit = None
            retry = bind(
                schema,
                stages.candidates(
                    route, schema, selected, request, question, shape, self.today, refine=True
                ),
                max_plans=5,
                row_limit=shape["row_limit"],
                nulls=shape["nulls"],
                exclude=reviewed,
            )
            if retry:
                candidates = retry
                options, review = verify(candidates)
                attempts.append(
                    {"operation": "stage_terms", "bound": len(retry), "verdict": review["choice"]}
                )
        diagnosis = {
            "root": root,
            "tables": sorted(selected),
            "outputs": shape["width"],
            "filters": shape["filters"],
            "attempts": attempts,
        }
        if not candidates:
            reason = (
                "No type-correct combination of fields, expressions and conditions bound in DuckDB."
            )
            if not trees:
                reason = (
                    "No connected join path or compatible union between "
                    + ", ".join(sorted(selected))
                    + "."
                )
            return _decline(reason) | {"decisions": diagnosis}
        if review["choice"] == "reject":
            return _decline("Jev rejected all bound candidates during intent verification.") | {
                "decisions": diagnosis
            }
        sql = options[review["choice"]]
        return {
            "status": "ok",
            "sql": sql,
            "decisions": {
                **diagnosis,
                "relation": shape.get("relation"),
                "window": shape["window"],
                "set": shape["set"],
                "candidates": len(candidates),
                "alternatives_used": candidates[sql],
                "verification": review,
            },
        }

    def _pooled(self, schema, selected, request, question, row_limit):
        pool = pooled.prepare(self.client, schema, selected, request, question)
        if not pool:
            return {}
        virtual, root = pool.schema, pool.root
        state = (
            request + f"\nEvents from {', '.join(pool.sources)} are already combined in {root}."
            " Every row is one event. All shared filters and calculations remain to be applied."
            " Plan just the outer query, using the common measures and lookup keys."
        )
        shape, _, inputs = _shape(self.client, virtual, state, {"dataset": root})
        if shape["width"] == "many" or shape["filters"] == "many":
            return {}
        shape.update(_display(question), row_limit=row_limit, set="none")
        trees = virtual.trees(root, inputs)
        if not trees:
            return {}
        fields = _fields(self.client, virtual, inputs, state)
        first, _, expand = self._native(virtual, inputs, root, state, question, shape, trees, fields)
        more = report.candidates(
            self.client, virtual, root, trees, fields, state, question, shape, self.today
        )
        batch = dict(list(first.items())[:4])
        batch.update(
            bind(
                virtual, more, max_plans=4, row_limit=row_limit, nulls=shape["nulls"], exclude=batch
            )
        )
        return _attach(schema, batch, expand, pool.attach, {"pooled": list(pool.sources)})

    def _summaries(self, schema, fields, request, question, row_limit):
        """One compositional retry, never a recursive fallback or executed subquery."""
        try:
            prepared = summaries.prepare(self.client, schema, fields, request, question, self.today)
        except (ValueError, duckdb.Error):
            return {}
        if not prepared:
            return {}
        virtual, definitions = prepared
        state = (
            request
            + "\nAlready computed intermediate tables:\nWITH "
            + definitions
            + "\nPlan only the remaining SELECT using the available tables. "
            "Do not repeat calculations, filters or joins performed inside those tables. "
            "A threshold on an existing aggregate column is an ordinary row filter."
        )
        shape, root, _ = _shape(self.client, virtual, state, {})
        if shape["width"] == "many" or shape["filters"] == "many":
            return {}
        selected = set(virtual.tables)
        trees = virtual.trees(root, selected)
        if not trees:
            return {}
        outer = _fields(self.client, virtual, selected, state)
        shape["row_limit"] = row_limit
        shape.update(_display(question))
        batch, _, expand = self._native(virtual, selected, root, state, question, shape, trees, outer)

        def attach(statement):
            # Nested WITH clauses share a single comma-separated definition list.
            if statement.startswith("WITH "):
                return f"WITH {definitions},\n{statement[5:]}"
            return f"WITH {definitions}\n{statement}"

        return _attach(schema, batch, expand, attach, {"derived": sorted(selected)})

    def _native(self, schema, selected, root, request, question, shape, trees, fields):
        ns = (
            ranking_limits(question, shape.get("row_limit"))
            if shape["window"] == "top"
            else limits(question)
        )
        values = literals(question, self.today)
        if re.search(
            r"\b(positive|negative|nonzero|nonnegative|non-zero)\b", question, re.IGNORECASE
        ):
            from .literals import Literal

            values["zero"] = Literal("Zero", "number", "0")
        state = f"DuckDB schema:\n{schema.describe(selected)}\n{request}\nBase table: {root}. Output columns: {shape['width']}."
        tasks = _outline(shape, fields, values, ns, question, trees)
        votes = ask(self.client, state, tasks)
        details, outputs = _details(shape, fields, best(votes), values)
        votes.update(
            ask(
                self.client,
                state + "\nProvisional columns: " + ", ".join(outputs.values()),
                details,
            )
        )
        for i in range(1, int(shape["width"]) + 1):
            confirmed = votes.pop(f"confirm{i}", None)
            if confirmed:
                votes[f"op{i}"] = _combine(votes[f"op{i}"], confirmed)

        # Retain the original typed plan for a bounded predicate repair on veto.
        def proposed():
            def native_plans():
                return _plans(schema, shape, root, trees, fields, values, ns, votes)

            for plan, changes in chain(
                bands.candidates(fields, native_plans(), question),
                calendar_pivot.repeated(fields, native_plans(), question),
                native_plans(),
            ):
                yield plan, (plan, changes)

        bound = bind(
            schema, proposed(), max_plans=7, row_limit=shape["row_limit"], nulls=shape.get("nulls")
        )
        bound = grain_review.refine(self.client, schema, request, question, shape, bound)
        base = next((p for p, _ in bound.values() if isinstance(p, Plan)), None)

        def expand(seen):
            # Keep later binding lazy. An early acceptance need not pay for
            # either the remaining DuckDB checks or another model call.
            pool = chain(
                repairs.candidates(base, question),
                _plans(schema, shape, root, trees, fields, values, ns, votes, limit=256),
            )
            excluded = set(seen)
            for _ in range(3):
                more = bind(
                    schema,
                    pool,
                    max_plans=8,
                    row_limit=shape["row_limit"],
                    nulls=shape.get("nulls"),
                    exclude=excluded,
                )
                if not more:
                    break
                excluded.update(more)
                yield more

        return {sql: detail for sql, (_, detail) in bound.items()}, base, expand
