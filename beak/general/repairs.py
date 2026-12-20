"""Propose small, typed corrections to a rejected projection and its filters."""

import re
from dataclasses import replace

from .algebra import Field, Output, Plan, Test, numeric
from .literals import _QUOTED, thresholds
from .text_predicates import _clauses


def _lists(plan, question):
    """Resolve a repeated field vote against one complete list in the question."""
    if plan.combine == "or" or any(t.scope != "where" for t in plan.tests):
        return
    for clause in _clauses(question, ()):
        if clause.op != "eq" or clause.negative or len(clause.values) < 2:
            continue
        labels = {v.value.casefold() for v in clause.values}
        for field in dict.fromkeys(t.field for t in plan.tests if t.field.kind == "VARCHAR"):
            current = [t for t in plan.tests if t.field == field]
            if len(current) < 2 or any(
                isinstance(t.value, Field)
                or t.value.kind != "text"
                or t.value.value.casefold() not in labels
                or t.op not in {"eq", "le", "ge", "lt", "gt"}
                for t in current
            ):
                continue
            # Do not turn unrelated conjunctions on another field into ORs.
            other = [t for t in plan.tests if t.field != field]
            if plan.combine != "values" and len({t.field for t in other}) != len(other):
                continue
            tests = (*other, *(Test(field, "eq", v) for v in clause.values))
            yield replace(plan, tests=tests, combine="values")


def _visible_measure(plan):
    """A requested aggregate and its contribution to a total occupy two columns."""
    w, slot = plan.window, plan.window_slot
    if (
        not slot
        or not w
        or w.kind not in {"share", "percent", "running", "delta", "lag", "lead"}
        or w.aggregate == "raw"
        or len(plan.outputs) >= 32
        or any(t.scope != "where" for t in plan.tests)
    ):
        return
    value = Output(w.field, w.aggregate)
    if any(o.expr() == value.expr() for i, o in enumerate(plan.outputs, 1) if i != slot):
        return
    i = slot - 1
    outputs = (*plan.outputs[:i], value, *plan.outputs[i:])
    order = tuple((k + (k >= slot), desc) for k, desc in plan.order)
    yield replace(plan, outputs=outputs, window_slot=slot + 1, order=order)


def _scoped_threshold(plan, question):
    """Bind an unaccounted bound to one of several measures over a shared value."""
    if plan.window or plan.having or any(t.scope != "where" for t in plan.tests):
        return
    measures = [
        (i, out) for i, out in enumerate(plan.outputs, 1) if out.aggregate and out.calc == "plain"
    ]
    if len(measures) < 2:
        return
    fields = {o.field for _, o in measures if o.field}
    if len(fields) != 1:
        return
    field = next(iter(fields))
    bounds = list(thresholds(question))
    if not numeric(field.kind) or len(bounds) != 1 or any(t.field == field for t in plan.tests):
        return
    op, value = bounds[0]
    for i, _ in measures:
        test = Test(field, op, value, f"metric{i}")
        yield replace(plan, tests=(*plan.tests, test))


def _relative_difference(plan, question):
    """An explicit row comparison may refer to the operands of a difference."""
    if (
        plan.having
        or plan.combine == "or"
        or any(isinstance(t.value, Field) or t.scope != "where" for t in plan.tests)
    ):
        return
    if not re.search(
        r"\b(?:more|fewer|less|greater|higher|lower|larger|smaller)\b[^.!?;]{0,64}\bthan\b",
        _QUOTED.sub("", question),
        re.IGNORECASE,
    ) or any(thresholds(question)):
        return
    for out in plan.outputs:
        if out.calc == "sub" and out.field and out.other and out.field != out.other:
            tests = tuple(dict.fromkeys(plan.tests))
            for op in ("gt", "lt"):
                yield replace(plan, tests=(*tests, Test(out.field, op, out.other)))


def candidates(plan, question):
    """All repairs are optional and must bind in DuckDB and pass Jev verification."""
    if not isinstance(plan, Plan) or plan.set_op or plan.relations or plan.reduce_by:
        return
    initials = tuple(
        replace(t, value=replace(t.value, kind="initial"))
        if t.op in ("eq", "ne") and t.field.admits_initial(t.value)
        else t
        for t in plan.tests
    )
    if initials != plan.tests:
        yield replace(plan, tests=initials), {"repair": "initials"}
    for fixed in _lists(plan, question):
        yield fixed, {"repair": "list"}
        for visible in _visible_measure(fixed):
            yield visible, {"repair": "list_and_measure"}
    for revised in _visible_measure(plan):
        yield revised, {"repair": "measure"}
    for revised in _scoped_threshold(plan, question):
        yield revised, {"repair": "metric_filter"}
    for revised in _relative_difference(plan, question):
        yield revised, {"repair": "row_comparison"}
