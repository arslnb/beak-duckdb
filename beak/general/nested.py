"""Qualify grouped facts before looking up attributes or changing the report grain."""

import re
from collections import defaultdict
from dataclasses import dataclass
from itertools import islice

import duckdb

from .algebra import (
    COMPARISONS,
    Field,
    InvalidPlan,
    Output,
    Plan,
    Test,
    ident,
    literal_sql,
    numeric,
)
from .choices import COMPARE, alternatives, ask, best, distinct_slots
from .layers import _bounds
from .literals import _QUOTED, Literal, limits
from .population import _factors
from .ranges import composite_constraints
from .report import Report, _order_options, _sort, constraints, periods
from .schema import Edge
from .summaries import Summary, _inner, virtual_schema

_SUMMARY = re.compile(r"\b(?:total|sum|count|number|average|mean|median|distinct|group)s?\b")
_QUALIFIER = re.compile(
    r"[<>%]|\b(?:above|below|higher|lower|greater|fewer|more|less|over|under|exceed\w*|"
    r"at least|at most|outside|twice|half|larger|smaller|minimum|maximum|peers?)\b"
)
_STAT = {"avg": "Average", "median": "Median", "sum": "Total", "min": "Minimum", "max": "Maximum"}
_PEER = "peer_statistic"


@dataclass(frozen=True)
class Peer:
    """Each eligible group contributes once, before any final population restriction."""

    measure: Field
    partition: tuple[Field, ...]
    statistic: str
    comparison: str
    factor: Literal | None

    def sql(self, keys, metrics):
        if (
            self.measure not in metrics
            or self.statistic not in _STAT
            or self.comparison not in COMPARISONS
            or not set(self.partition) < set(keys)
        ):
            raise InvalidPlan("Invalid peer measure or partition")
        window = ""
        if self.partition:
            window = "PARTITION BY " + ", ".join(field.sql for field in self.partition)
        score = f"{self.statistic}({self.measure.sql}) OVER ({window}) AS {_PEER}"
        threshold = _PEER
        if self.factor:
            if self.factor.kind != "number":
                raise InvalidPlan("Expected numeric peer factor")
            threshold = f"{literal_sql(self.factor)} * {_PEER}"
        return score, f"{self.measure.sql} {COMPARISONS[self.comparison]} {threshold}"


@dataclass(frozen=True)
class Nested:
    source: Summary
    fields: tuple[Field, ...]
    bound: Test | None
    peer: Peer | None
    outer: Report

    @property
    def root(self):
        return self.source.inner.root

    @property
    def tree(self):
        # The empty-schema binder needs the physical dependencies of both stages.
        return (*self.source.inner.tree, *self.outer.tree)

    def sql(self):
        n = self.source.keys
        metrics = [f for f in self.fields[n:] if numeric(f.kind)]
        if not self.peer and not self.bound:
            raise InvalidPlan("Missing grouped eligibility condition")
        statement = "SELECT *"
        if self.peer:
            score, check = self.peer.sql(self.fields[:n], metrics)
            statement += ", " + score
        statement += "\nFROM " + ident(self.source.name)
        if self.bound:
            if self.bound.field not in metrics:
                raise InvalidPlan("Expected a bound on a computed measure")
            statement += "\nWHERE " + self.bound.sql()
        if self.peer:
            statement += "\nQUALIFY " + check
        return (
            f"WITH {self.source.definition()},\n{ident(self.outer.root)} AS (\n{statement}\n)\n"
            + self.outer.sql()
        )


def _lookups(schema, source, alias):
    """Only a complete, untransformed key can identify a later lookup row."""
    keys = {
        (out.field.table, out.field.column): name
        for out, name in zip(source.grain, source.names)
        if out.calc == "plain"
    }
    edges = defaultdict(list)
    direct = []
    for edge in schema.edges:
        if not schema.is_lookup(edge):
            continue
        edges[edge.left].append(edge)
        if all((edge.left, a) in keys for a, _ in edge.pairs):
            pairs = tuple((keys[edge.left, a], b) for a, b in edge.pairs)
            direct.append(Edge(alias, edge.right, pairs, edge.score))
    for table in sorted({t for t, _ in keys}):
        for catalog in (schema.unique_keys, schema.indexed_keys):
            for key in catalog.get(table, ()):
                if key and all((table, c) in keys for c in key):
                    pairs = tuple((keys[table, c], c) for c in key)
                    direct.append(Edge(alias, table, pairs, 1.0))
    paths = defaultdict(list)
    queue = [(edge,) for edge in dict.fromkeys(direct)]
    for path in queue:
        table = path[-1].right
        if len(paths[table]) == 4:
            continue
        paths[table].append(path)
        if len(path) < 4:
            seen = {edge.right for edge in path}
            queue.extend((*path, edge) for edge in edges[table] if edge.right not in seen)
    return paths


def _tests(metrics, items, text):
    for number in _bounds(items, text):
        for field in metrics:
            for op in COMPARISONS:
                yield Test(field, op, Literal(number, "number", number))


def _qualify(client, state, fields, n, mode, items, text):
    keys = fields[:n]
    metrics = [f for f in fields[n:] if numeric(f.kind)]
    if not metrics:
        return
    tests = {f"c{i}": t for i, t in enumerate(islice(_tests(metrics, items, text), 100))}
    tasks = {
        "bound": (
            (
                "Which literal threshold applies to completed group measures BEFORE comparison "
                "or regrouping? Ignore peer multipliers, raw row filters and display limits."
            ),
            {"none": "No literal threshold"} | {key: test.sql() for key, test in tests.items()},
        ),
        "finish": (
            "After qualifying the groups, is there another aggregation?",
            {
                "detail": "One row per qualifying group, with any requested attributes",
                "reduce": "Regroup or count the qualified groups, possibly by lookup attributes",
            },
        ),
    }
    if mode == "peer":
        factors = _factors(items, text)
        tasks.update(
            metric=(
                "Which group value is compared?",
                {str(i): f.column for i, f in enumerate(metrics)},
            ),
            statistic=("Which statistic across group values is the baseline?", _STAT),
            comparison=("Compare the group value (left) to the baseline (right).", COMPARE),
            factor=(
                "Scale the baseline? Distinguish percent OF from percent ABOVE.",
                {"none": "Use the baseline directly"} | {k: v.label for k, v in factors.items()},
            ),
        )
        for i, field in enumerate(keys, 1):
            tasks[f"partition{i}"] = (
                f"Must peers share {field.column}? Exclude the identity being compared.",
                {"no": "May differ", "yes": "Same value within each peer population"},
            )
    selected = best(ask(client, state, tasks))
    bound = tests.get(selected["bound"])
    peer = None
    if mode == "peer":
        peer = Peer(
            metrics[int(selected["metric"])],
            tuple(f for i, f in enumerate(keys, 1) if selected[f"partition{i}"] == "yes"),
            selected["statistic"],
            selected["comparison"],
            factors.get(selected["factor"]),
        )
        peer.sql(keys, metrics)
    elif not bound:
        return
    return bound, peer, selected["finish"] == "reduce"


def _outputs(grouped, n, late, reduce):
    keys, metrics = grouped[:n], grouped[n:]
    if not reduce:
        yield from map(Output, (*grouped, *late))
        return
    yield from map(Output, (*keys, *late))
    yield Output(None, "count")
    for field in (*metrics, *keys, *late):
        yield Output(field, "unique")
        if numeric(field.kind):
            for op in _STAT:
                yield Output(field, op)


def _outer_tasks(fields, paths, outputs, width, items, text):
    tasks = {}
    for table in sorted({f.table for f in fields.values()}):
        if len(paths[table]) > 1:
            tasks["role_" + table] = (
                f"Which role supplies {table} AFTER group qualification?",
                {
                    str(i): ", ".join(
                        f"{e.left}.{a} = {e.right}.{b}" for e in path for a, b in e.pairs
                    )
                    for i, path in enumerate(paths[table])
                },
            )
    joint = composite_constraints(fields, items, text)
    for k, field in fields.items():
        tests = dict.fromkeys([*joint.get(k, ()), *constraints(field, items, text)])
        if tests:
            tasks["late_" + k] = (
                (
                    f"Which final restriction on {field.label} applies ONLY after group eligibility? "
                    "Do not repeat source restrictions or change the peer population."
                ),
                {"none": "None"} | {f"p{i}": v for i, v in enumerate(islice(tests, 60))},
            )
    labels = {k: out.expr() for k, out in outputs.items()}
    for i in range(1, width + 1):
        tasks[f"out{i}"] = (
            f"Column {i} of {width} in final display order. Hidden keys are not outputs.",
            labels,
        )
    return tasks


def _outer(alias, chosen, tasks, outputs, width, fields, paths, reduce, ns, order):
    selected = tuple(outputs[chosen[f"out{i}"]] for i in range(1, width + 1))
    if len(set(selected)) != width or reduce != any(o.aggregate for o in selected):
        raise InvalidPlan("Missing final measure or duplicate output")
    required = {o.field.table for o in selected if o.field and o.field.table != alias}
    filters = []
    for key, field in fields.items():
        name = "late_" + key
        if chosen.get(name, "none") != "none":
            required.add(field.table)
            filters.append(("where", "(" + tasks[name][1][chosen[name]] + ")"))
    joined = {}
    for table in sorted(required):
        for edge in paths[table][int(chosen.get("role_" + table, 0))]:
            if joined.setdefault(edge.right, edge) != edge:
                raise InvalidPlan("Conflicting lookup roles")
    limit = ns.get(chosen["limit"], 1 if chosen["limit"] == "one" else None)
    plan = Plan(
        alias, tuple(joined.values()), selected, order=order or _sort(chosen, width), limit=limit
    )
    return Report(plan, tuple(filters), False, (), False)


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """A bounded final retry with independent fact, peer and display decisions."""
    text = _QUOTED.sub(" ", question).casefold()
    if (
        not fields
        or len(fields) > 65
        or shape.get("width") == "many"
        or not _SUMMARY.search(text)
        or not _QUALIFIER.search(text)
    ):
        return
    width = int(shape["width"])
    if not 1 <= width <= 32:
        return
    tables = sorted({f.table for f in fields.values()})
    state = request + "\nSource schema:\n" + schema.describe(tables)
    anchors = {f"t{i}": table for i, table in enumerate(tables)}
    first = best(
        ask(
            client,
            state,
            {
                "mode": (
                    "Does a computed group measure determine which groups qualify BEFORE the final report?",
                    {
                        "skip": "No, including simple summaries and comparisons of individual events",
                        "peer": "Compare a group measure against a statistic of those group measures",
                        "threshold": "Filter by an aggregate threshold then look up attributes or regroup",
                    },
                ),
                "anchor": (
                    "Which table supplies the individual records for that first measure?",
                    anchors,
                ),
            },
        )
    )
    if first["mode"] == "skip":
        return
    items = periods(question, today)
    stage = (
        state + "\nFirst group the facts by the requested identities and peer keys. "
        "Keep the keys needed for later lookups. Defer final attribute filters and "
        "display columns until after the group comparison."
    )
    try:
        source = _inner(client, schema, fields, 1, anchors[first["anchor"]], stage, items, text)
        virtual = virtual_schema(schema, [source], [])
        typed = tuple(
            Field(source.name, k, kind) for k, kind in virtual.tables[source.name].items()
        )
        stage = state + "\nFirst grouping:\n" + source.definition()
        result = _qualify(client, stage, typed, source.keys, first["mode"], items, text)
    except (InvalidPlan, duckdb.Error):
        return
    if not result:
        return
    bound, peer, reduce = result
    alias = "qualified_groups"
    while alias.casefold() in {source.name.casefold(), *(t.casefold() for t in schema.tables)}:
        alias += "_"
    paths = _lookups(schema, source, alias)
    late = {k: f for k, f in fields.items() if f.table in paths}
    grouped = tuple(Field(alias, f.column, f.kind) for f in typed)
    if peer:
        grouped += (Field(alias, _PEER, "DOUBLE"),)
    menu = _outputs(grouped, source.keys, late.values(), reduce)
    outputs = {f"o{i}": o for i, o in enumerate(islice(menu, 210))}
    tasks = _outer_tasks(late, paths, outputs, width, items, text)
    stage += "\nOne row per qualified group. " + (
        "Aggregate again over these groups."
        if reduce
        else "List these groups with their attributes."
    )
    votes = distinct_slots(ask(client, stage, tasks), (f"out{i}" for i in range(1, width + 1)))
    columns = [outputs[votes[f"out{i}"]["choice"]].expr() for i in range(1, width + 1)]
    ns = limits(question)
    display = {
        "limit": (
            "Maximum rows in the final display? Ignore thresholds.",
            {"none": "Unlimited", "one": "One winner"}
            | {k: str(v) for k, v in ns.items() if v != 1},
        ),
    }
    for i in range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1):
        display[f"s{i}"] = (
            f"Final sort key {i}, including direction?",
            {"stop": "No more keys"} | _order_options(width),
        )
    if re.search(r"\b(?:sort|order)(?:ed)? by (?:all|every)\b", text):
        display["all"] = (
            "Sort on every output column in display order?",
            {"no": "Other ordering", "asc": "All ascending", "desc": "All descending"},
        )
    ordered = ask(client, stage + "\nFinal columns in order: " + ", ".join(columns), display)
    direction = ordered.pop("all")["choice"] if "all" in ordered else "no"
    order = ()
    if direction != "no":
        order = tuple((i, direction == "desc") for i in range(1, width + 1))
        ordered = {"limit": ordered["limit"]}
    votes.update(ordered)
    for chosen, changes in alternatives(votes, limit=32):
        try:
            outer = _outer(alias, chosen, tasks, outputs, width, late, paths, reduce, ns, order)
        except InvalidPlan:
            continue
        yield (
            Nested(source, typed, bound, peer, outer),
            {"nested": first["mode"], "changes": changes},
        )
