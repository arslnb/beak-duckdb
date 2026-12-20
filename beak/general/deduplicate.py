"""Aggregate distinct group memberships, preserving equal-valued observations."""

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from itertools import combinations, islice

from .algebra import Field, InvalidPlan, Output, Plan, Test, ident, numeric
from .choices import OPS, alternatives, ask
from .literals import Literal, limits
from .ranges import composite_constraints
from .report import _order_options, _sort, constraints, periods

_EXPLICIT = re.compile(
    r"\b(?:distinct|unique|once|duplicates?|deduplicat\w*|multiple|regardless|only one)\b",
    re.IGNORECASE,
)
_AGGREGATE = re.compile(
    r"\b(?:averages?|avg|mean|median|totals?|sum|counts?|number|how many|how much)\b", re.IGNORECASE
)


@dataclass(frozen=True)
class _Grain:
    keys: tuple[Field, ...]
    owners: tuple[str, ...]


def _grains(schema, root, tree, explicit):
    """Use the catalog direction even when the join tree visits the lookup first."""
    selected = {*tree, *(edge.reverse() for edge in tree)}
    edges = [e for e in schema.edges if e in selected]
    references = defaultdict(list)
    visible = dict.fromkeys((root, *(edge.right for edge in tree)))
    # An explicit request for distinct pairs can need only the bridge itself.
    # Its other endpoint tables need not be joined to count the key tuples.
    for edge in schema.edges if explicit else edges:
        if edge.left in visible:
            references[edge.left].append(edge)
    if not explicit and not any(len(es) > 1 for es in references.values()):
        return

    def field(table, column):
        return Field(table, column, schema.tables[table][column])

    # A detail table may have no incoming references at all, yet a join
    # through its parent can repeat each detail once per matching sibling.
    # Use whole catalog keys, even when the projection omits their columns.
    identities = {}
    if tree:
        for table in visible:
            for catalog in (schema.unique_keys, schema.indexed_keys):
                for key in catalog.get(table, ()):
                    if key:
                        identities[table, tuple(key)] = None
    for edge in edges:
        identities[edge.right, tuple(b for _, b in edge.pairs)] = None
    for table, key in identities:
        yield _Grain(tuple(field(table, col) for col in key), (table,))
    for bridge, links in references.items():
        for a, b in combinations(links, 2):
            # Keep every component of both foreign keys, including shared components.
            keys = dict.fromkeys(field(bridge, col) for e in (a, b) for col, _ in e.pairs)
            yield _Grain(tuple(keys), (a.right, b.right))


@dataclass(frozen=True)
class Deduplicated:
    plan: Plan
    grain: _Grain
    filters: tuple[str, ...]

    @property
    def root(self):
        return self.plan.root

    @property
    def tree(self):
        return self.plan.tree

    def sql(self):
        plan = self.plan
        if not self.grain.keys or not any(o.aggregate for o in plan.outputs):
            raise InvalidPlan("Missing membership key or aggregate")
        if (
            plan.window
            or plan.reduce_by
            or plan.set_op
            or plan.rollup
            or plan.relations
            or plan.having
            or plan.tests
            or plan.join not in {"inner", "left"}
        ):
            raise InvalidPlan("Unsupported membership aggregation")
        alias = "_members"
        tables = {self.root.casefold(), *(e.right.casefold() for e in self.tree)}
        while alias in tables:
            alias += "_"
        columns = {}

        def project(field):
            name = columns.setdefault(field, f"v{len(columns)}_{field.column}")
            return Field(alias, name, field.kind)

        # Establish identity before projecting measures. Distinctness by value alone
        # would merge different observations with the same numeric reading.
        identity = [project(key) for key in self.grain.keys]
        outputs = []
        for out in plan.outputs:
            if out.calc != "plain":
                raise InvalidPlan("Expected a simple field or statistic")
            if not out.field:
                if out.op != "count":
                    raise InvalidPlan("Missing operand")
                outputs.append(out)
                continue
            if (
                out.aggregate
                and out.field.table not in self.grain.owners
                and out.field not in self.grain.keys
            ):
                raise InvalidPlan("Measure may vary within a membership")
            outputs.append(replace(out, field=project(out.field)))

        inner = Plan(
            self.root, self.tree, tuple(Output(f) for f in columns), distinct=True, join=plan.join
        ).sql()
        if self.filters:
            inner += "\nWHERE " + " AND ".join(f"({test})" for test in self.filters)
        # Retain groups with no complete member, without counting the placeholder
        # produced by a left join or a partially null composite foreign key.
        tests = tuple(
            Test(key, "ne", Literal("Missing", "null", "null"), f"metric{i}")
            for i, out in enumerate(outputs, 1)
            if out.aggregate
            for key in identity
        )
        outer = Plan(
            alias, (), tuple(outputs), tests, order=plan.order, limit=plan.limit, zero=plan.zero
        )
        names = ", ".join(ident(c) for c in columns.values())
        return f"WITH {ident(alias)} ({names}) AS (\n{inner}\n)\n{outer.sql()}"


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Offer key-based alternatives only for plausible duplicate-producing joins."""
    width = int(shape["width"])
    if not trees or not fields or len(fields) > 65 or not 1 <= width <= 9:
        return
    if any(shape.get(key, "none") != "none" for key in ("set", "window")):
        return
    if shape.get("join") == "anti" or shape.get("having") == "yes" or shape.get("rollup") == "yes":
        return
    explicit = bool(_EXPLICIT.search(question))
    # A provisional two-stage interpretation can be a single aggregate over
    # distinct records. Build it independently, without carrying a reduction.
    if not explicit and (shape.get("reduce", "none") != "none" or not _AGGREGATE.search(question)):
        return
    grains = {}
    descriptions = {}
    paths = []
    for i, tree in enumerate(trees[:3]):
        roles = ", ".join(f"{e.left}.{a}={e.right}.{b}" for e in tree for a, b in e.pairs)
        paths.append(f"Path {i + 1}: {roles or root}")
        choices = dict.fromkeys(islice(_grains(schema, root, tree, explicit), 20))
        for grain in choices:
            key = f"d{len(grains)}"
            grains[key] = tuple(tree), grain
            names = ", ".join(f.label for f in grain.keys)
            descriptions[key] = f"One contribution per ({names}) in each group on path {i + 1}"
    if not grains:
        return
    tasks = {
        "unit": (
            "Which entity or relationship must contribute only once within each output group, even if linked through several matching rows? Keep distinct records with equal measured values.",
            {"no": "Count every matching row, no deduplication needed"} | descriptions,
        )
    }
    labels = {k: f"{f.label} ({f.kind})" for k, f in fields.items()}
    for i in range(1, width + 1):
        tasks[f"op{i}"] = (
            f"Operation for output column {i} of {width}, in requested order. Default keys first.",
            OPS | {"rows": "Count memberships, once per identifier or pair"},
        )
        tasks[f"x{i}"] = (
            f"Field for output {i}, including the operand of the requested statistic. Ignored for membership counts.",
            labels,
        )
    items, text = periods(question, today), question.casefold()
    joint = composite_constraints(fields, items, text)
    for key, field in fields.items():
        options = dict.fromkeys([*joint.get(key, ()), *constraints(field, items, text)])
        if options:
            tasks["where_" + key] = (
                f"Which restriction applies to {field.label} before identifying distinct memberships?",
                {"no": "No restriction"} | {f"w{i}": t for i, t in enumerate(list(options)[:60])},
            )
    for i in range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1):
        tasks[f"s{i}"] = (
            f"Final sort key #{i}, including tie breakers?",
            {"stop": "No further ordering"} | _order_options(width),
        )
    ns = limits(question)
    tasks["limit"] = (
        "Maximum result rows? Ignore restrictions, dates and the word once.",
        {"no": "No maximum", "one": "One winner"} | {k: str(n) for k, n in ns.items() if n != 1},
    )
    state = request + "\nSchema:\n" + schema.describe({f.table for f in fields.values()})
    state += "\n" + "\n".join(paths)
    votes = ask(client, state, tasks)
    if votes["unit"]["choice"] == "no":
        return
    for chosen, changes in alternatives(votes, limit=32):
        if chosen["unit"] == "no":
            continue
        tree, grain = grains[chosen["unit"]]
        outputs = []
        for i in range(1, width + 1):
            op = chosen[f"op{i}"]
            field = fields[chosen[f"x{i}"]]
            if op == "rows":
                outputs.append(Output(None, "count"))
            elif op in {"raw", "min", "max", "count", "unique"} or numeric(field.kind):
                outputs.append(Output(field, op))
        if len(outputs) != width or not any(o.aggregate for o in outputs):
            continue
        filters = tuple(
            tasks[k][1][v] for k, v in chosen.items() if k.startswith("where_") and v != "no"
        )
        limit = ns.get(chosen["limit"], 1 if chosen["limit"] == "one" else None)
        plan = Plan(
            root,
            tree,
            tuple(outputs),
            order=_sort(chosen, width),
            limit=limit,
            join=shape.get("join", "inner") if tree else "inner",
            zero=shape.get("zero", False),
        )
        yield (
            Deduplicated(plan, grain, filters),
            {"deduplicate": [key.label for key in grain.keys], "changes": changes},
        )
