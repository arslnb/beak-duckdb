"""Compile grouped relations first, then plan over their measured column types."""

import re
from dataclasses import dataclass

import duckdb

from .algebra import InvalidPlan, Output, Plan, _check_sql, ident, numeric, temporal
from .choices import OPS, TIME, ask, best, count, distinct_slots
from .ranges import composite_constraints
from .report import Report, constraints, periods
from .schema import Edge, Schema

_SIGNAL = re.compile(
    r"\b(?:for each|per|each|both|independently|separately|compared?|ratio|"
    r"higher|lower|greater|fewer|above|below|exceed\w*|across|then|"
    r"at least|at most|more than|less than|average|mean|median)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Summary:
    name: str
    inner: Report
    keys: int

    @property
    def names(self):
        return tuple(
            f"k{i}_{out.field.column}"
            if i <= self.keys
            else f"m{i - self.keys}_{out.op}_{out.field.column if out.field else 'rows'}"
            for i, out in enumerate(self.inner.plan.outputs, 1)
        )

    def definition(self):
        cols = ", ".join(map(ident, self.names))
        return f"{ident(self.name)} ({cols}) AS (\n{self.inner.sql()}\n)"

    @property
    def grain(self):
        return self.inner.plan.outputs[: self.keys]


def _equivalents(grain, schema):
    """Find complete key mappings without guessing at shared column spellings."""
    original = tuple((out.field.table, out.field.column, out.calc) for out in grain)
    yield original
    # A lookup can identify a key in another source. Never accept just one
    # component of a declared compound key or infer a link from an aggregate.
    for edge in schema.edges:
        if not schema.is_lookup(edge):
            continue
        mapping = {(edge.left, a, "plain"): (edge.right, b, "plain") for a, b in edge.pairs}
        if not mapping or not mapping.keys() <= set(original):
            continue
        yield tuple(mapping.get(k, k) for k in original)


def _links(summary, raw, others, schema):
    mappings = set(_equivalents(summary.grain, schema))
    if len(set(summary.grain)) != summary.keys:
        raise InvalidPlan("Duplicate summary key")
    names = summary.names[: summary.keys]
    for target in others:
        for keys in _equivalents(target.grain, schema):
            for own in sorted(mappings):
                if len(set(own)) != len(own) or set(own) != set(keys):
                    continue
                pairs = tuple(
                    (col, target.names[keys.index(k)]) for col, k in zip(names, own, strict=True)
                )
                yield Edge(summary.name, target.name, pairs, 1.0)
    for own in sorted(mappings):
        table = own[0][0]
        if table in raw and all(t == table and op == "plain" for t, _, op in own):
            yield Edge(
                table,
                summary.name,
                tuple((key[1], name) for key, name in zip(own, names, strict=True)),
                1.0,
            )


def virtual_schema(schema, summaries, raw):
    """Expose actual intermediate types by binding only empty input tables."""
    if not summaries or len(summaries) > 2 or not set(raw) <= schema.tables.keys():
        raise InvalidPlan("Invalid summary inputs")
    tables = {k: v for k, v in schema.tables.items() if k in raw}
    edges = [e for e in schema.edges if e.left in raw and e.right in raw]
    terms = {k: v for k, v in schema.terms.items() if k[0] in raw}
    keys = {k: v for k, v in schema.unique_keys.items() if k in raw}
    reserved = {name.casefold() for name in schema.tables}
    allowed = {name.lower() for name in schema.tables}
    with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as con:
        made = set()
        for i, summary in enumerate(summaries):
            plan = summary.inner.plan
            if summary.name.casefold() in reserved or not 0 < summary.keys < len(plan.outputs):
                raise InvalidPlan("Invalid summary name or grain")
            if any(out.aggregate != (j >= summary.keys) for j, out in enumerate(plan.outputs)):
                raise InvalidPlan("Summary keys must precede all measures")
            if any(not schema.is_lookup(e) for e in plan.tree):
                raise InvalidPlan("A summary lookup could multiply source rows")
            statement = summary.inner.sql()
            _check_sql(
                con, schema, statement, [plan.root, *(e.right for e in plan.tree)], made, allowed
            )
            types = [row[1] for row in con.execute("DESCRIBE " + statement).fetchall()]
            tables[summary.name] = dict(zip(summary.names, types, strict=True))
            keys[summary.name] = (summary.names[: summary.keys],)
            reserved.add(summary.name.casefold())
            edges.extend(_links(summary, raw, summaries[i + 1 :], schema))
            for name, out in zip(summary.names, summary.grain):
                if out.field.terms and out.calc == "plain":
                    terms[summary.name, name] = out.field.terms
    indexed = {k: v for k, v in schema.indexed_keys.items() if k in raw}
    return Schema(tables, list(dict.fromkeys(edges)), terms, keys, indexed)


def _supported(field, op):
    if field is None:
        return op == "count"
    if op == "sum":
        return numeric(field.kind) or field.kind == "BOOLEAN"
    if op == "avg":
        return numeric(field.kind) or field.kind.startswith(("TIME", "DATE", "INTERVAL"))
    if op in {"stddev_pop", "stddev_samp"}:
        return numeric(field.kind)
    return True


def _outputs(votes, fields, layout):
    """Assign grouping keys and distinct (field, aggregate) pairs jointly."""
    names = [f"key{i}" for i in range(1, int(layout["keys"]) + 1)]
    # Two buckets of the same timestamp (year, month) may both be needed.
    fixed = [name for name in names if not temporal(fields[votes[name]["choice"]].kind)]
    chosen = best(distinct_slots(votes, fixed))
    keys = [fields[chosen[name]] for name in names]
    pairs = {}
    for i in range(1, int(layout["measures"]) + 1):
        columns = votes[f"measure{i}"]["probabilities"]
        ops = votes[f"op{i}"]["probabilities"]
        weights = {
            (k, op): p * q
            for k, p in columns.items()
            for op, q in ops.items()
            if p * q > 0 and _supported(fields.get(k), op)
        }
        if not weights:
            raise InvalidPlan("No supported summary measure")
        pairs[i] = {"choice": max(weights, key=weights.get), "probabilities": weights}
    selected = best(distinct_slots(pairs, pairs))
    if len(set(selected.values())) < len(pairs):
        raise InvalidPlan("Repeated summary measure")
    return keys, [Output(fields.get(k), op) for k, op in selected.values()]


def _inner(client, schema, fields, index, anchor, state, items, text):
    """Select each summary independently so clauses cannot multiply fact rows."""
    # Follow catalog references from the chosen records to their lookup
    # tables. Walking down another child branch would repeat this measure.
    sources = {anchor}
    pending = [anchor]
    while pending:
        current = pending.pop()
        for edge in schema.edges:
            if edge.left == current and edge.right not in sources and schema.is_lookup(edge):
                sources.add(edge.right)
                pending.append(edge.right)
    fields = {k: f for k, f in fields.items() if f.table in sources}
    if not fields:
        raise InvalidPlan("No reachable summary inputs")
    header = f"Intermediate result {index}, based on {anchor}. "
    specs = {
        "keys": (
            header
            + "Number of grouping keys, including identifiers used to match other summaries?",
            count(5, 1),
        ),
        "measures": (
            header
            + "Number of separate statistics, including those used only by later conditions?",
            count(4, 1),
        ),
    }
    layout = best(ask(client, state, specs))
    labels = {key: f.label for key, f in fields.items()}
    tasks = {}
    for i in range(1, int(layout["keys"]) + 1):
        tasks[f"key{i}"] = (
            header + f"Which field is grouping key {i}? Prefer identifiers used by related tables.",
            labels,
        )
    for i in range(1, int(layout["measures"]) + 1):
        tasks[f"measure{i}"] = (
            header
            + f"Which field supplies measure {i}? Count rows if no specific value is required.",
            labels | {"rows": "All records COUNT(*)"},
        )
        tasks[f"op{i}"] = (
            header + f"Which operation computes measure {i} within the group?",
            {k: v for k, v in OPS.items() if k != "raw"},
        )
    joint = composite_constraints(fields, items, text)
    for k, f in fields.items():
        tests = dict.fromkeys([*joint.get(k, ()), *constraints(f, items, text)])
        if tests:
            tasks["where_" + k] = (
                header
                + f"Which condition restricts {f.label} within this summary only? Exclude filters on computed totals, other summaries and final output.",
                {"none": "No condition"} | {f"p{i}": v for i, v in enumerate(list(tests)[:55])},
            )
    votes = ask(client, state, tasks)
    chosen = best(votes)
    keys, metrics = _outputs(votes, fields, layout)
    used = {anchor, *(f.table for f in keys), *(m.field.table for m in metrics if m.field)}
    filters = []
    for k, v in chosen.items():
        if k.startswith("where_") and v != "none":
            used.add(fields[k[6:]].table)
            filters.append(("where", tasks[k][1][v]))
    trees = [
        tree
        for tree in schema.trees(anchor, used)
        if all(e in schema.edges and schema.is_lookup(e) for e in tree)
    ]
    if not trees:
        raise InvalidPlan("Disconnected inputs to one summary")
    details = {
        f"grain{i}": (header + f"How is key {f.label} bucketed?", TIME)
        for i, f in enumerate(keys)
        if temporal(f.kind)
    }
    if len(trees) > 1:
        details["path"] = (
            header + "Which lookup roles are required?",
            {
                str(i): ", ".join(f"{e.left}.{a} = {e.right}.{b}" for e in tree for a, b in e.pairs)
                for i, tree in enumerate(trees)
            },
        )
    details = best(ask(client, state, details))
    groups = [Output(f, calc=details.get(f"grain{i}", "plain")) for i, f in enumerate(keys)]
    plan = Plan(anchor, tuple(trees[int(details.get("path", "0"))]), tuple(groups + metrics))
    name = f"grouped_{index}_{anchor}"
    while name.casefold() in {t.casefold() for t in schema.tables}:
        name += "_"
    return Summary(name, Report(plan, tuple(filters), False, (), False), len(groups))


def prepare(client, schema, fields, request, question, today):
    """Return one fresh, bounded relational problem with the original question."""
    if not fields or not _SIGNAL.search(question):
        return None
    tables = sorted({f.table for f in fields.values()})
    state = request + "\nSource schema:\n" + schema.describe(tables)
    menu = {f"t{i}": name for i, name in enumerate(tables)}
    initial = best(
        ask(
            client,
            state,
            {
                "summaries": (
                    "Does the request need separately computed summaries before a final join or second grouping? Count one per independent calculation, including separate periods of the same source.",
                    {
                        "skip": "No, a single pass or an unsupported request",
                        "1": "One grouped relation used as input",
                        "2": "Two grouped relations linked by the same grouping keys",
                    },
                ),
                "first": ("Primary source for the first intermediate summary?", menu),
                "second": ("Primary source for the second intermediate summary, if needed?", menu),
                "detail": (
                    "Must original records from a table be joined to the summaries in the final query? Include a lookup only when its attributes are not grouped within the summaries.",
                    {"none": "Use only the summaries"} | menu,
                ),
            },
        )
    )
    if initial["summaries"] == "skip":
        return None
    items = periods(question, today)
    summaries = []
    for i, slot in enumerate(("first", "second")[: int(initial["summaries"])], 1):
        child = _inner(
            client, schema, fields, i, menu[initial[slot]], state, items, question.casefold()
        )
        if any(s.inner.sql() == child.inner.sql() for s in summaries):
            raise InvalidPlan("Repeated summary")
        summaries.append(child)
        state += "\nAlready computed:\n" + child.definition()
    raw = {menu[initial["detail"]]} if initial["detail"] in menu else set()
    catalog = virtual_schema(schema, summaries, raw)
    ctes = ",\n".join(s.definition() for s in summaries)
    return catalog, ctes
