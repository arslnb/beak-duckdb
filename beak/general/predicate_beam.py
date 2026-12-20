"""Search incompatible filter slots together without spending the global edit budget."""

import math
from collections import defaultdict
from dataclasses import replace
from heapq import nsmallest

from . import calendar_keys
from .algebra import InvalidPlan, Plan, Test
from .choices import alternatives, best, distinct_slots


def _checked(schema, plan, test):
    """Use exactly the calendar and type checks that the selected join path will use."""
    tests = calendar_keys.ground(schema, replace(plan, tests=(test,))).tests
    try:
        for item in tests:
            item.sql()
    except InvalidPlan:
        return ()
    return tests


def _top(vote, count):
    ranked = sorted(vote["probabilities"].items(), key=lambda item: -item[1])
    return [(key, -math.log(p)) for key, p in ranked[:count] if p > 0]


def _slot(schema, plan, shape, fields, votes, test, i):
    """Rank supported replacements within this slot's original population."""
    related = shape.get("relation", "none") != "none"
    fixed_owner = related or shape.get("join") == "anti"
    tables = {plan.root, *(edge.right for edge in plan.tree)}
    lhs, cmp = f"lhs{i}", f"cmp{i}"
    comparisons = _top(votes[cmp], 3)
    if test.value.kind == "period":
        # A resolved interval already encodes both endpoints.
        comparisons = [(op, p) for op, p in comparisons if op == "eq"]
    for key, cost in _top(votes[lhs], 8):
        field = fields[key]
        if field.table not in tables or (fixed_owner and field.table != test.field.table):
            continue
        for op, penalty in comparisons:
            checked = _checked(schema, plan, replace(test, field=field, op=op))
            if not checked or (related and len(checked) != 1):
                continue
            if fixed_owner and any(t.field.table != test.field.table for t in checked):
                continue
            edits = {k: v for k, v in ((lhs, key), (cmp, op)) if v != votes[k]["choice"]}
            yield cost + penalty, edits, checked
            if op == test.op:
                break


def _projections(votes, base, limit):
    """Resolve collisions among plain projections at the same aggregation grain.

    Two identical measures with different metric filters are distinct outputs.
    Leave conditional, window, nested and calculated outputs to the native planner.
    """
    groups = defaultdict(list)
    conditional = {value for key, value in base.items() if key.startswith(("scope", "flag_"))}
    for key in votes:
        if not key.startswith("out") or not key[3:].isdigit():
            continue
        i = key[3:]
        if (
            base.get("calc" + i, "plain") != "plain"
            or base.get("wslot") == i
            or ("inner" in base and f"out{int(i) + 1}" not in base)
            or {"metric" + i, "yes" + i, "no" + i} & conditional
        ):
            continue
        groups[base["op" + i], base.get("digits" + i)].append(key)
    duplicates = [keys for keys in groups.values() if len({base[k] for k in keys}) < len(keys)]
    if not duplicates:
        yield 0, {}
        return
    menu = {key: votes[key] for keys in duplicates for key in keys}
    for keys in duplicates:
        menu = distinct_slots(menu, keys)
    for chosen, _ in alternatives(menu, limit=limit):
        if all(len({chosen[k] for k in keys}) == len(keys) for keys in duplicates):
            score = -sum(math.log(votes[k]["probabilities"][v]) for k, v in chosen.items())
            yield score, {k: v for k, v in chosen.items() if base[k] != v}


def projections(votes, *, limit=8):
    """Resolve repeated output expressions even when every filter already binds."""
    base = best(votes)
    for _, changes in _projections(votes, base, limit):
        if changes:
            yield base | changes, changes


def repairs(schema, shape, root, trees, fields, values, votes, *, limit=8):
    """Yield additional (choices, edits) for the native planner, never the original path.

    Keep the chosen operand, including quoted values, whole periods and column
    references. Only repair fields and incompatible operators with model support.
    A candidate must resolve *every* invalid slot without dropping a restriction.
    """
    count = int(shape["filters"])
    if not count or limit <= 0:
        return
    base = best(votes)
    tree = tuple(trees[int(base.get("path", "p0")[1:])])
    plan = Plan(root, tree, (), combine=base.get("combine", "and"))
    related = shape.get("relation", "none") != "none"
    pending = []
    occupied = set()
    for i in range(1, count + 1):
        literal = base[f"val{i}"]
        if literal == "absent":
            continue
        value = fields.get(base.get(f"other{i}")) if literal == "field" else values.get(literal)
        if value is None:
            return
        scope = base.get(f"scope{i}", "where")
        test = Test(fields[base[f"lhs{i}"]], base[f"cmp{i}"], value, scope)
        owner = base.get(f"rfilter{i}", "outer")
        if checked := _checked(schema, plan, test):
            # A multi-bound calendar expansion can shift peer ownership by a slot.
            if related and len(checked) != 1:
                return
            occupied.add((owner, checked))
            continue
        if scope != "where" and not scope.startswith("metric"):
            return

        candidates = [
            (cost, edits, (owner, checks))
            for cost, edits, checks in _slot(schema, plan, shape, fields, votes, test, i)
        ]
        if not candidates:
            return
        pending.append(candidates)

    if not pending:
        return
    beam = [(score, changes, occupied) for score, changes in _projections(votes, base, limit)]
    for candidates in pending:
        expanded = (
            (score + cost, changes | edits, seen | {condition})
            for score, changes, seen in beam
            for cost, edits, condition in candidates
            if condition not in seen
        )
        beam = nsmallest(limit, expanded, key=lambda item: item[0])
    for _, changes, _ in beam:
        yield base | changes, changes
