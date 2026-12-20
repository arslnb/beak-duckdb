"""Correlated row restrictions over discovered relationships and peer groups.

The inner relation is either a branch of a catalog join tree, or another
instance of one table. The outer query keeps its original grain, even when
many related rows qualify. No relation names or values come from model text.
"""

from dataclasses import dataclass, replace

from .algebra import (
    AGGREGATES,
    COMPARISONS,
    Field,
    InvalidPlan,
    Output,
    Test,
    ident,
    literal_sql,
)
from .choices import COMPARE, OPS
from .literals import Literal
from .schema import Edge

SHAPE_TASKS = {
    "relation": (
        (
            "Is there a separate population that only determines which main rows qualify? "
            "Ignore ordinary lookup joins, output measures and filters on individual fields. "
            "Do not use a separate population for comparing already grouped results."
        ),
        {
            "none": "No, including ordinary GROUP BY, HAVING and ranking",
            "present": "Require at least one related record, without multiplying the main rows",
            "absent": "Require NO matching records, possibly after restricting related rows",
            "compare": "Compare a main row's field with a statistic over other rows or a population",
            "threshold": "Only keep entities whose related records have an aggregate meeting a literal threshold. This aggregate is not an output.",
        },
    )
}


@dataclass(frozen=True)
class Related:
    """EXISTS, NOT EXISTS or a scalar comparison with a correlated aggregate."""

    root: str
    tree: tuple[Edge, ...]
    # (outer field, inner field, comparison), including all components of an FK.
    links: tuple[tuple[Field, Field, str], ...]
    tests: tuple[Test, ...] = ()
    mode: str = "present"
    metric: Output | None = None
    op: str = "eq"
    operand: Field | Literal | None = None
    factor: Literal | None = None
    combine: str = "and"
    outer_tables: tuple[str, ...] = ()

    @property
    def tables(self):
        return (self.root, *(e.right for e in self.tree))

    def sql(self):
        aliases = {}
        reserved = {name.casefold() for name in self.outer_tables}
        reserved.update(a.table.casefold() for a, _, _ in self.links)
        if isinstance(self.operand, Field):
            reserved.add(self.operand.table.casefold())
        for i, table in enumerate(self.tables):
            name = f"__related_{i}"
            while name.casefold() in reserved:
                name += "_"
            aliases[table] = name

        def inner(field):
            if field.table not in aliases:
                raise InvalidPlan("Unbound column in related population")
            return replace(field, table=aliases[field.table])

        source = f"{ident(self.root)} AS {ident(aliases[self.root])}"
        for edge in self.tree:
            keys = [
                f"{ident(aliases[edge.left])}.{ident(a)} = {ident(aliases[edge.right])}.{ident(b)}"
                for a, b in edge.pairs
            ]
            source += f" JOIN {ident(edge.right)} AS {ident(aliases[edge.right])} ON "
            source += " AND ".join(keys)
        conditions = []
        for outer, peer, op in self.links:
            if op not in COMPARISONS:
                raise InvalidPlan("Invalid correlation")
            conditions.append(f"{outer.sql} {COMPARISONS[op]} {inner(peer).sql}")

        grouped = {}
        for test in self.tests:
            rhs = inner(test.value) if isinstance(test.value, Field) else test.value
            check = replace(test, field=inner(test.field), value=rhs)
            grouped.setdefault(test.field, []).append(check)
        filters = []
        for tests in grouped.values():
            any_match = self.combine == "or" or (
                self.combine == "values" and all(test.op == "eq" for test in tests)
            )
            filters.append(
                "(" + (" OR " if any_match else " AND ").join(t.sql() for t in tests) + ")"
            )
        if filters:
            conditions.append(
                "(" + (" OR " if self.combine == "or" else " AND ").join(filters) + ")"
            )

        tail = f" FROM {source}"
        if conditions:
            tail += " WHERE " + " AND ".join(conditions)
        if self.mode in {"present", "absent"}:
            if not any(op == "eq" for _, _, op in self.links):
                raise InvalidPlan("Membership needs a relationship or shared key")
            keyword = "NOT EXISTS" if self.mode == "absent" else "EXISTS"
            return f"{keyword} (SELECT 1{tail})"

        if not self.metric or self.metric.op not in AGGREGATES or self.op not in COMPARISONS:
            raise InvalidPlan("Expected an aggregate comparison")
        measure = replace(
            self.metric,
            field=inner(self.metric.field) if self.metric.field else None,
            other=inner(self.metric.other) if self.metric.other else None,
        )
        scalar = f"(SELECT {measure.expr()}{tail})"
        if self.mode == "threshold" and isinstance(self.operand, Literal):
            if self.operand.kind != "number" or not self.links:
                raise InvalidPlan("Expected a per-entity numeric threshold")
            return f"{scalar} {COMPARISONS[self.op]} {literal_sql(self.operand)}"
        if self.mode != "compare" or not isinstance(self.operand, Field):
            raise InvalidPlan("Expected a row field for the comparison")
        if self.factor:
            if self.factor.kind != "number":
                raise InvalidPlan("Expected a numeric multiplier")
            scalar = f"{literal_sql(self.factor)} * {scalar}"
        return f"{self.operand.sql} {COMPARISONS[self.op]} {scalar}"


def _sources(fields, trees):
    branches = {edge.right for tree in trees for edge in tree}
    names = sorted({field.table for field in fields.values()} | branches)
    return {f"r{i}": name for i, name in enumerate(names)}


def questions(shape, fields, values, trees):
    """Build bounded relation choices alongside the planner's ordinary field choices."""
    mode = shape.get("relation", "none")
    if mode == "none":
        return {}
    cols = {key: field.label for key, field in fields.items()}
    numbers = {key: value.label for key, value in values.items() if value.kind == "number"}
    # Distinguish a second instance of the main table from the first
    # relationship in a path. IDs stay stable across alternative join trees.
    labels = {}
    for tree in trees:
        for edge in tree:
            match = " AND ".join(f"{edge.left}.{a}={edge.right}.{b}" for a, b in edge.pairs)
            labels.setdefault(edge.right, f"related through {match}")
    tasks = {
        "rsource": (
            (
                "Identify the table INSIDE the subquery. Which records are counted or "
                "aggregated to test the condition? Ignore records returned by the main query. "
                "For a path, choose the first relationship into that population."
            ),
            {
                key: f"{table} ({labels.get(table, 'other rows of the same table')})"
                for key, table in _sources(fields, trees).items()
            },
        ),
        "rkey": (
            (
                "For comparisons within ONE table, what field must be the same on both rows? "
                "Use all for a global reference or a relationship across tables."
            ),
            {"all": "All rows or use the catalog relationship"} | cols,
        ),
        "rdifferent": (
            "Do peer rows explicitly need a DIFFERENT identity or attribute than the main row?",
            {"none": "No explicit inequality"} | cols,
        ),
    }
    if mode in {"compare", "threshold"}:
        tasks["rkey2"] = (
            "For comparison within ONE table, must a SECOND, distinct grouping field also match? Default to none.",
            {"none": "No additional key"} | cols,
        )
    for i in range(1, int(shape["filters"]) + 1):
        tasks[f"rfilter{i}"] = (
            f"Where does row restriction #{i} in mention order apply? Ignore join conditions and comparisons with aggregates.",
            {
                "outer": "Main rows only",
                "inner": "Related or reference records only",
                "both": "Both the main population and its reference population",
            },
        )
    if mode in {"compare", "threshold"}:
        tasks["rarg"] = (
            "Which field is aggregated within the related or reference population?",
            cols | {"rows": "Count all related rows"},
        )
        tasks["rop"] = (
            "Which statistic of the related or reference records is used as a filter?",
            {key: value for key, value in OPS.items() if key in AGGREGATES},
        )
        tasks["rcmp"] = (
            "Compare the main field (left) to the reference aggregate (right)?"
            if mode == "compare"
            else "Compare the aggregate of related records (left) to the literal threshold (right)?",
            COMPARE,
        )
    if mode == "threshold":
        tasks["rvalue"] = (
            "Which threshold on the related aggregate?",
            numbers | {"none": "Missing"},
        )
    if mode == "compare":
        tasks["rfield"] = ("Which main field is compared to the reference statistic?", cols)
        tasks["rfactor"] = (
            "Does a stated fraction or multiplier scale the reference statistic?",
            {"none": "No scaling"} | numbers,
        )
    return tasks


def _split(tree, root):
    """Separate the subtree at root from its parent, preserving composite keys."""
    cut = None
    inside = {root}
    inner, outer = [], []
    for edge in tree:
        if edge.right == root:
            cut = edge
        elif edge.left in inside:
            inside.add(edge.right)
            inner.append(edge)
        else:
            outer.append(edge)
    return cut, tuple(inner), tuple(outer), inside


def apply(plan, shape, fields, values, chosen, trees):
    """Move a qualifying branch out of the outer FROM, retaining all its conditions."""
    mode = shape.get("relation", "none")
    if mode == "none":
        return plan
    if plan.set_op:
        raise InvalidPlan("Separate relationship scopes across set branches are unavailable")
    root = _sources(fields, trees)[chosen["rsource"]]
    cut, tree, outer, inside = _split(plan.tree, root)
    links = []
    if cut is not None:
        for a, b in cut.pairs:
            links.append((Field(cut.left, a, ""), Field(root, b, ""), "eq"))
    elif root == plan.root:
        # A self-comparison uses a fresh alias and keeps every original outer join.
        tree, outer, inside = (), plan.tree, {root}
        for key, op in (("rkey", "eq"), ("rkey2", "eq"), ("rdifferent", "ne")):
            col = fields.get(chosen.get(key))
            if col:
                if col.table != root:
                    raise InvalidPlan("A peer key must belong to the repeated table")
                if (col, col, op) not in links:
                    links.append((col, col, op))
    else:
        raise InvalidPlan("Missing qualifying relationship")
    tests, inner_tests = [], []
    slots = iter(i for i in range(1, int(shape["filters"]) + 1) if chosen[f"val{i}"] != "absent")
    for test in plan.tests:
        index = next(slots, None)
        if cut is not None:
            scope = "inner" if test.field.table in inside else "outer"
        else:
            scope = chosen.get(f"rfilter{index}", "outer")
        if scope != "inner":
            tests.append(test)
        if scope != "outer":
            if test.scope != "where":
                raise InvalidPlan("Unbound related restriction")
            inner_tests.append(test)

    metric = operand = None
    if mode in {"threshold", "compare"}:
        metric = Output(fields.get(chosen["rarg"]), chosen["rop"])
        if mode == "threshold":
            operand = values.get(chosen["rvalue"])
        else:
            operand = fields[chosen["rfield"]]
            if cut and operand.table in inside:
                raise InvalidPlan("Comparison must use a main row field")
    related = Related(
        root,
        tree,
        tuple(links),
        tuple(inner_tests),
        mode,
        metric,
        chosen.get("rcmp", "eq"),
        operand,
        values.get(chosen.get("rfactor")),
        plan.combine,
        (plan.root, *(e.right for e in outer)),
    )
    # The same comparison may have been independently identified as a window or HAVING.
    window = plan.window
    if mode == "compare" and window and window.kind in {"above", "below"}:
        window = None
    having = plan.having
    if having and mode in {"compare", "threshold"}:
        # An independently proposed HAVING can duplicate the same aggregate
        # or mistake the scalar multiplier for the group's numeric threshold.
        target, check = having
        reference = related.factor if mode == "compare" else related.operand
        if target == metric and check.value == reference:
            having = None
    return replace(
        plan,
        tree=outer,
        join="inner" if plan.join == "anti" or not outer else plan.join,
        tests=tuple(tests),
        relations=(*plan.relations, related),
        window=window,
        having=having,
    )
