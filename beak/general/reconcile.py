"""Revisit rejected row restrictions without giving the model an SQL editor."""

import re
from dataclasses import replace
from itertools import islice

from .algebra import COMPARISONS, Field, Plan, Test, numeric, temporal
from .choices import alternatives, ask
from .literals import Literal, thresholds
from .report import _sort

_COMPARE = re.compile(
    r"\b(?:after|before|earlier|later|more|greater|fewer|less|larger|smaller|"
    r"above|below|exceed\w*|higher|lower|different|equal|same|match\w*|unequal)\b|[<>]",
    re.IGNORECASE,
)


def _matches(fields, question):
    """Include labels present in the request, never advertise the entire index."""
    for f in fields.values():
        for value in f.terms:
            if len(value) < 2:
                continue
            match = re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", question, re.IGNORECASE)
            if match:
                yield Test(f, "eq", Literal(match[0], "text", match[0], quoted=True))


def _tasks(plan, fields, question):
    tests = list(dict.fromkeys(t for t in plan.tests if t.scope == "where"))
    by_sql = {t.sql(): t for t in tests}
    for test in _matches(fields, question):
        by_sql.setdefault(test.sql(), test)
    tasks = {}
    choices = {}
    for i, test in enumerate(list(by_sql.values())[:36]):
        name = f"condition{i}"
        choices[name] = {"keep": test}
        choices[name]["drop"] = None
        if (
            test.op in {"eq", "ne"}
            and not isinstance(test.value, Field)
            and test.value.kind in {"bool", "text", "null"}
        ):
            choices[name]["invert"] = replace(test, op="ne" if test.op == "eq" else "eq")
        tasks[name] = (
            (
                f"Does the original question require this exact restriction on every row? "
                f"Ignore other fields even if a date or label could apply to multiple columns. "
                f"Distinguish an event described relative to another column from an absolute date restriction. "
                f"Check: {test.sql()}"
            ),
            {k: opt.sql() if opt else "Omit this restriction" for k, opt in choices[name].items()},
        )
    # Tie each possible additional restriction to its affected aggregate.
    # Keeping these independent of the initial predicate count lets a second
    # pass recover a missing conditional measure without narrowing all rows.
    metrics = {
        f"metric{i}": out.expr()
        for i, out in enumerate(plan.outputs, 1)
        if out.aggregate and i != plan.window_slot and out.calc != "ratio"
    }
    if len(metrics) > 1:
        for i, (op, value) in enumerate(islice(thresholds(question), 5)):
            name = f"bound{i}"
            opts = {"skip": None} | {
                k: Test(f, op, value) for k, f in fields.items() if numeric(f.kind)
            }
            tasks[name] = (
                f"Which per-record comparison is implied by {COMPARISONS[op]} {value.value}? Skip aggregate thresholds and ranking limits.",
                {k: t.sql() if t else "No row test" for k, t in opts.items()},
            )
            tasks[name + "_scope"] = (
                f"Which measure, if any, counts or uses only records {COMPARISONS[op]} {value.value}? Preserve every other metric and the full set of groups.",
                {"skip": "No conditional measure"} | metrics,
            )
            choices[name] = opts
    if _COMPARE.search(question):
        for kind, check in (("date", temporal), ("value", numeric)):
            cols = {k: f.label for k, f in fields.items() if check(f.kind)}
            if len(cols) < 2:
                continue
            tasks[kind + "_left"] = (
                f"Which {kind} field is the subject of an explicit comparison to ANOTHER field on the same joined record? Ignore sorting, magnitude thresholds, joins and aggregate comparisons.",
                {"skip": "No such comparison"} | cols,
            )
            tasks[kind + "_right"] = (
                f"What is the second {kind} field in that row comparison? Do not infer a comparison from a calculation.",
                {"skip": "No such comparison"} | cols,
            )
    return tasks, choices


def candidates(client, fields, request, question, plan):
    """Repair one bound projection. Keep other branches and conditional filters intact."""
    if not isinstance(plan, Plan) or plan.set_op or plan.relations or plan.reduce_by:
        return
    tasks, choices = _tasks(plan, fields, question)
    if not tasks:
        return
    state = request + "\nProvisional SQL, possibly missing or inventing conditions:\n" + plan.sql()
    decisions = ask(client, state, tasks)
    follow = {}
    for kind in ("date", "value"):
        left = decisions.pop(kind + "_left", {}).get("probabilities", {})
        right = decisions.pop(kind + "_right", {}).get("probabilities", {})
        # Ambiguous on one side is common, especially when another filter
        # mentions the same field. Vote again on complete typed comparisons.
        pairs = sorted(
            (
                (p * q, a, b)
                for a, p in left.items()
                for b, q in right.items()
                if a != b and a in fields and b in fields and p * q >= 0.005
            ),
            reverse=True,
        )
        if not pairs:
            continue
        options = {"drop": None}
        seen = set()
        for _, a, b in pairs:
            if frozenset((a, b)) in seen:
                continue
            seen.add(frozenset((a, b)))
            options.update(
                {f"{op}{len(seen)}": Test(fields[a], op, fields[b]) for op in COMPARISONS}
            )
            if len(seen) >= 3:
                break
        choices[kind] = options
        follow[kind] = (
            "Which row restriction between two fields is requested? Include comparisons described by verbs and relative timing. Choose none for aggregate comparisons, ordering or output formulas alone.",
            {k: opt.sql() if opt else "No row comparison" for k, opt in options.items()},
        )
    labels = {
        j: plan.window_sql() if plan.window and plan.window_slot == j else out.expr()
        for j, out in enumerate(plan.outputs, 1)
    }
    for i in range(1, len(plan.order) + 1):
        follow[f"s{i}"] = (
            f"What is final sort key #{i}, including its direction? Follow the user's priority and tie breakers. Use ascending for names by default.",
            {"stop": "No more sort keys"}
            | {
                str(j) + d: f"Column {j}: {expr} {direction}"
                for j, expr in labels.items()
                for d, direction in (("asc", "ascending"), ("desc", "descending"))
            },
        )
    decisions.update(ask(client, state, follow))
    scoped = [t for t in plan.tests if t.scope != "where"]
    for chosen, changes in alternatives(decisions, limit=20):
        tests = []
        for k, opts in choices.items():
            test = opts[chosen[k]]
            if k.startswith("bound"):
                scope = chosen[k + "_scope"]
                if not test or scope == "skip":
                    continue
                test = replace(test, scope=scope)
            tests.append(test)
        selected = tuple(dict.fromkeys([*scoped, *(t for t in tests if t)]))
        order = _sort(chosen, len(plan.outputs))
        revised = replace(plan, tests=selected, order=order)
        if revised != plan:
            yield revised, {"reconciled": True, **changes}
