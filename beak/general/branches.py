"""Align measures at the requested grain before combining independent sources.

A regular join of two sets of children repeats every measure once per matching
sibling. Build one aggregate per source instead, following only catalog edges
towards lookup keys. Keep the original proposal available for row-level intent.
"""

import heapq
from collections import defaultdict
from dataclasses import dataclass, replace

from .algebra import GRAINS, Field, InvalidPlan, Output, Plan, Test, ident, numeric
from .schema import Edge, Schema


@dataclass(frozen=True)
class AlignedPlan:
    # The original tree supplies the table allowlist to bind() even when an
    # input only needs a small part of it.
    root: str
    tree: tuple[Edge, ...]
    inputs: tuple[tuple[str, tuple[str, ...], Plan], ...]
    keys: tuple[str, ...]
    columns: tuple[str, ...]
    join: str
    order: tuple[tuple[int, bool], ...]
    limit: int | None
    predicate: str | None

    def sql(self):
        ctes = []
        sources = []
        for name, measures, plan in self.inputs:
            names = ", ".join(self.keys + measures)
            ctes.append(f"{name} ({names}) AS (\n{plan.sql()}\n)")
            if not sources:
                sources.append(name)
            elif self.keys:
                how = "LEFT JOIN" if self.join == "left" else "JOIN"
                # GROUP BY puts missing labels in a single bucket. Match those
                # buckets too, without changing the underlying foreign-key joins.
                match = " AND ".join(
                    f"{sources[0]}.{key} IS NOT DISTINCT FROM {name}.{key}" for key in self.keys
                )
                sources.append(f"{how} {name} ON {match}")
            else:
                sources.append(f"CROSS JOIN {name}")
        sql = "WITH " + ",\n".join(ctes)
        sql += "\nSELECT " + ", ".join(self.columns) + "\nFROM " + "\n".join(sources)
        if self.predicate:
            sql += "\nWHERE " + self.predicate
        if self.order:
            sql += "\nORDER BY " + ", ".join(
                f"{int(i)} {'DESC' if desc else 'ASC'}" for i, desc in self.order
            )
        if self.limit is not None:
            sql += "\nLIMIT " + str(int(self.limit))
        return sql


def _paths(schema, plan, root):
    """Prefer selected relationship roles. Add only unambiguous missing links.

    A spanning tree may include a shared dimension via only one source, even
    though both have references to it. Never reverse a reference to get there.
    """
    tables = {plan.root, *(e.right for e in plan.tree)}
    chosen = {*plan.tree, *(e.reverse() for e in plan.tree)}
    links = defaultdict(list)
    for edge in schema.edges:
        if edge.left in tables and edge.right in tables:
            links[edge.left, edge.right].append(edge)
    graph = defaultdict(list)
    for edges in links.values():
        selected = [e for e in edges if e in chosen]
        if len(selected or edges) == 1:
            edge = (selected or edges)[0]
            graph[edge.left].append(edge)
    paths = {root: ()}
    # A shorter, unselected reference can encode a different role. Prefer
    # paths entirely in the chosen tree before minimizing lookup hops.
    costs = {root: (0, 0)}
    queue = [(0, 0, root)]
    while queue:
        added, hops, table = heapq.heappop(queue)
        if costs[table] != (added, hops):
            continue
        for edge in graph[table]:
            cost = (added + int(edge not in chosen), hops + 1)
            if edge.right not in costs or cost < costs[edge.right]:
                costs[edge.right] = cost
                paths[edge.right] = (*paths[table], edge)
                heapq.heappush(queue, (*cost, edge.right))
    return paths


def _operands(out, filtered=False):
    if out.calc == "plain":
        # A provisional second operand is irrelevant to a plain aggregate.
        return (replace(out, other=None),)
    if not out.other or not out.field or out.field == out.other:
        return (out,)
    # FILTER belongs on each SUM, never on the division of two aggregates.
    if out.field.table == out.other.table and not (filtered and out.calc == "ratio"):
        return (out,)
    # Per-row products and averages of differences have no unambiguous
    # meaning after alignment. Only combine independently additive terms.
    if out.calc not in {"add", "sub", "div", "ratio"} or (out.op != "sum" and out.calc != "ratio"):
        raise InvalidPlan("Unsupported cross-source calculation")
    return Output(out.field, "sum"), Output(out.other, "sum")


def _formula(out, terms):
    if len(terms) == 1:
        return terms[0]
    a, b = terms
    if out.calc in {"div", "ratio"}:
        expr = f"{a} / nullif({b}, 0)"
    else:
        expr = f"{a} {'+' if out.calc == 'add' else '-'} {b}"
    return expr if out.digits is None else f"round({expr}, {int(out.digits)})"


def _test_tables(test):
    tables = {test.field.table}
    if isinstance(test.value, Field):
        tables.add(test.value.table)
    return tables


@dataclass(frozen=True)
class _AnyOf(Test):
    """A single disjunction within an aggregate's conjunction of tests."""

    others: tuple[Test, ...] = ()

    def sql(self, lhs=None):
        terms = [super().sql(lhs), *(test.sql(lhs) for test in self.others)]
        return "(" + " OR ".join(terms) + ")"


def _combine_local(tests, combine):
    """Match the ordinary plan's OR and alternative-equality semantics inside FILTER."""
    groups = defaultdict(list)
    for test in tests:
        if test.scope == "where" or combine == "and":
            yield test
        else:
            groups[test.scope, None if combine == "or" else test.field].append(test)
    for group in groups.values():
        if len(group) > 1 and (combine == "or" or all(test.op == "eq" for test in group)):
            first, *rest = group
            yield _AnyOf(first.field, first.op, first.value, first.scope, tuple(rest))
        else:
            yield from group


def _align(schema: Schema, plan: Plan, *, zero: bool):
    groups = {}
    metrics = defaultdict(dict)
    columns = []
    used_scopes = {"where"}
    paths = {}
    prefix = "_grouped"
    while any(table.casefold().startswith(prefix) for table in schema.tables):
        prefix += "_"

    def lookups(owner):
        if owner not in paths:
            paths[owner] = _paths(schema, plan, owner)
        return paths[owner]

    def register(out, scope):
        terms = []
        local = [t for t in plan.tests if t.scope == scope]
        operands = _operands(out, bool(local))
        origins = [op.field.table if op.field else plan.root for op in operands]
        if not out.field and out.op == "count" and local:
            # A scoped COUNT(*) can count child rows. Require one referenced
            # source that can apply the entire condition via lookup edges.
            required = set().union(*(_test_tables(test) for test in local))
            if not required <= lookups(plan.root).keys():
                possible = [t for t in required if required <= lookups(t).keys()]
                if len(possible) != 1:
                    raise InvalidPlan("Ambiguous conditional count")
                origins = possible
        # A difference or ratio can reference two independently filtered
        # measures. Apply a shared condition to both; a local one only where
        # it is meaningful. Never discard an unreachable condition.
        scoped = defaultdict(list)
        owners = set(origins)
        for test in local:
            targets = [t for t in owners if _test_tables(test) <= lookups(t).keys()]
            if not targets:
                raise InvalidPlan("Unreachable aggregate filter")
            if plan.combine == "or" and len(local) > 1 and len(targets) != len(owners):
                raise InvalidPlan("Cannot split a disjunction across sources")
            for owner in targets:
                scoped[owner].append(replace(test, scope="metric"))
        for operand, owner in zip(operands, origins, strict=True):
            key = operand, tuple(scoped[owner])
            if key not in metrics[owner]:
                metrics[owner][key] = f"m{sum(map(len, metrics.values()))}"
            term = metrics[owner][key]
            # Restore absent inputs before arithmetic or threshold checks.
            # Ratios still yield NULL for a zero denominator.
            if (plan.join == "left" and operand.op in ("count", "unique")) or (
                zero and operand.field and numeric(operand.field.kind) and operand.calc != "ratio"
            ):
                term = f"coalesce({term}, 0)"
            terms.append(term)
        return _formula(out, terms)

    for i, out in enumerate(plan.outputs, 1):
        if out.aggregate:
            scope = f"metric{i}"
            used_scopes.add(scope)
            columns.append(register(out, scope))
        elif out.field and out.calc in GRAINS | {
            "plain",
            "day_num",
            "month_num",
            "quarter_num",
            "year_num",
        }:
            name = f"k{len(groups)}"
            groups[i] = out
            columns.append(f"{prefix}0.{name} AS {ident(out.field.column)}")
        else:
            raise InvalidPlan("Unsupported grouping expression")
    if any(t.scope not in used_scopes for t in plan.tests):
        raise InvalidPlan("Unbound aggregate test")
    predicate = None
    if plan.having:
        target, check = plan.having
        if isinstance(check.value, Field):
            raise InvalidPlan("Expected a literal aggregate threshold")
        predicate = check.sql("(" + register(target, None) + ")")
    owners = list(metrics)
    # A left join with a dimension as root needs a separate distinct domain
    # to preserve even groups with no measurements on either side.
    if plan.join == "left" and groups and owners:
        owners = [plan.root, *(t for t in owners if t != plan.root)]
    if len(owners) < 2:
        raise InvalidPlan("No independent measures")
    common = set.intersection(*(set(lookups(t)) for t in owners))
    local_keys = set()
    for i, out in groups.items():
        if out.field.table in common:
            continue
        # A grouped FK may be projected from the equivalent shared key.
        matches = {
            (e.right, b)
            for edge in plan.tree
            for e in (edge, edge.reverse())
            if e.left == out.field.table and e.right in common
            for a, b in e.pairs
            if a == out.field.column
        }
        # Some related facts carry the same denormalized dimension label.
        # Offer an alignment on that label only with a shared parent, matching
        # names and types on every fact. No direct fact-to-fact join.
        if (
            not matches
            and common
            and out.field.table in owners
            and out.field.kind == "VARCHAR"
            and all(
                schema.tables[owner].get(out.field.column) == out.field.kind for owner in owners
            )
        ):
            local_keys.add(i)
            continue
        if len(matches) != 1:
            raise InvalidPlan("No common grouping grain")
        table, column = matches.pop()
        groups[i] = replace(out, field=Field(table, column, schema.tables[table][column]))

    filters = defaultdict(list)
    for t in plan.tests:
        if t.scope != "where":
            continue
        required = _test_tables(t)
        recipients = [owner for owner in owners if required <= paths[owner].keys()]
        if not recipients or (plan.combine == "or" and len(recipients) != len(owners)):
            raise InvalidPlan("Cannot distribute this filter safely")
        for owner in recipients:
            filters[owner].append(t)

    inputs = []
    for index, owner in enumerate(owners):
        terms = metrics[owner]
        tests = list(filters[owner])
        outputs = [
            replace(out, field=replace(out.field, table=owner)) if i in local_keys else out
            for i, out in groups.items()
        ]
        for operand, local in terms:
            outputs.append(operand)
            tests.extend(replace(t, scope=f"metric{len(outputs)}") for t in local)
        needed = {o.field.table for o in outputs if o.field}
        needed.update(o.other.table for o in outputs if o.other and o.calc != "plain")
        for test in tests:
            needed.update(_test_tables(test))
        if not needed <= paths[owner].keys():
            raise InvalidPlan("Missing a many-to-one lookup path")
        tree = dict.fromkeys(e for table in sorted(needed) for e in paths[owner][table])
        branch = Plan(
            owner,
            tuple(tree),
            tuple(outputs),
            tuple(_combine_local(tests, plan.combine)),
            join="left" if owner == plan.root and tree and plan.join == "left" else "inner",
            distinct=not terms,
            combine=plan.combine,
        )
        inputs.append((f"{prefix}{index}", tuple(terms.values()), branch))
    order = list(plan.order)
    if order or plan.limit is not None:
        specified = {i for i, _ in order}
        order.extend((i, False) for i in groups if i not in specified)
    keys = tuple(f"k{i}" for i in range(len(groups)))
    return AlignedPlan(
        plan.root,
        plan.tree,
        tuple(inputs),
        keys,
        tuple(columns),
        plan.join,
        tuple(order),
        plan.limit,
        predicate,
    )


def branch_candidates(schema: Schema, plan: Plan, changes, *, zero=False):
    """Generate an additional typed proposal for intent verification."""
    if (
        not plan.tree
        or plan.join not in ("inner", "left")
        or plan.window
        or plan.reduce_by
        or plan.set_op
        or plan.rollup
        or plan.relations
    ):
        return
    try:
        aligned = _align(schema, plan, zero=zero)
    except InvalidPlan:
        return
    yield aligned, changes | {"independent_aggregates": [p.root for _, _, p in aligned.inputs]}
