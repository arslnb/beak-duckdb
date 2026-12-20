"""Group fact streams independently, then match their reporting keys."""

import re
from collections import defaultdict
from dataclasses import dataclass

from .algebra import InvalidPlan, Output, Plan, numeric, temporal
from .choices import TIME, alternatives, ask, best, count, distinct_slots
from .literals import limits
from .ranges import composite_constraints
from .report import Report, _order_options, _sort, constraints, periods
from .schema import Edge
from .streams import _family, _paths

_SIGNAL = re.compile(
    r"\b(?:side.by.side|independent\w*|separate\w*|align\w*|combin\w*|compar\w*|"
    r"together|both|either|across|match\w*|common|overlap\w*|full outer|ratio|difference|minus|versus|vs)\b"
)
_STAT = re.compile(r"\b(?:count|number|total|sum|average|mean|median|distinct|minimum|maximum)s?\b")
_MODES = {
    "skip": "No separate per-source aggregates matched on shared grouping keys",
    "inner": "Only groups present in every requested fact source",
    "full": "All groups present in any requested fact source, including unmatched groups",
}


@dataclass(frozen=True)
class Branch:
    root: str
    tree: tuple[Edge, ...]
    keys: tuple[Output, ...]
    measures: tuple[Output, ...]
    filters: tuple[str, ...] = ()

    @property
    def tables(self):
        return (self.root, *(e.right for e in self.tree))

    def sql(self):
        if not self.measures or any(not m.aggregate for m in self.measures):
            raise InvalidPlan("A measure is required from each source")
        for out in (*self.keys, *self.measures):
            for field in (out.field, out.other):
                if field and field.table not in self.tables:
                    raise InvalidPlan("Unbound source field")
        plan = Plan(self.root, self.tree, self.keys + self.measures)
        where = tuple(("where", f"({test})") for test in self.filters)
        return Report(plan, where, False, (), False).sql()


def _key_type(key):
    if key.aggregate or not key.field or key.calc not in TIME:
        raise InvalidPlan("Invalid alignment key")
    if key.calc != "plain" and not temporal(key.field.kind):
        raise InvalidPlan("Date required for calendar grouping")
    return "number" if key.calc.endswith("_num") else _family(key.field.kind)


def _expressions(values):
    """The same identifiers describe the decision menu and the emitted SQL."""
    options = {f"m{i}": value for i, value in enumerate(values)}
    for i, a in enumerate(values):
        for j, b in enumerate(values):
            if i != j:
                options[f"sub{i}_{j}"] = f"({a} - {b})"
                options[f"ratio{i}_{j}"] = f"({a} / nullif({b}, 0))"
                options[f"pct{i}_{j}"] = f"(100.0 * {a} / nullif({b}, 0))"
    options["combined"] = "(" + " + ".join(values) + ")"
    return options


@dataclass(frozen=True)
class Alignment:
    relations: tuple[Branch, ...]
    mode: str
    columns: tuple[str, ...]
    zero: bool = False
    order: tuple[tuple[int, bool], ...] = ()
    limit: int | None = None

    @property
    def root(self):
        return self.relations[0].root

    @property
    def tree(self):
        return ()

    def sql(self):
        roots = {r.root for r in self.relations}
        if not 2 <= len(roots) <= 4 or len(roots) != len(self.relations):
            raise InvalidPlan("Expected independent sources")
        if self.mode not in {"full", "inner"} or any(
            roots.intersection(r.tables[1:]) for r in self.relations
        ):
            raise InvalidPlan("Invalid alignment")
        grain = tuple(map(_key_type, self.relations[0].keys))
        if not grain or any(tuple(map(_key_type, r.keys)) != grain for r in self.relations):
            raise InvalidPlan("Incompatible key types")
        prefix = "_aligned"
        while any(t.casefold().startswith(prefix) for r in self.relations for t in r.tables):
            prefix += "_"
        ctes, measures, sources = [], [], []
        keys = [f"k{i}" for i in range(len(grain))]
        # Match against *all* prior groups, including a key missing from the
        # first input. NULL labels are a single bucket, as in GROUP BY.
        aligned = {}
        for i, branch in enumerate(self.relations):
            name = f"{prefix}{i}"
            local = [f"v{len(measures) + j}" for j in range(len(branch.measures))]
            ctes.append(f"{name} ({', '.join(keys + local)}) AS (\n{branch.sql()}\n)")
            for col in local:
                ref = f"{name}.{col}"
                measures.append(f"coalesce({ref}, 0)" if self.zero else ref)
            if not i:
                sources.append(name)
                aligned = {k: f"{name}.{k}" for k in keys}
                continue
            match = " AND ".join(f"{aligned[k]} IS NOT DISTINCT FROM {name}.{k}" for k in keys)
            how = "FULL OUTER JOIN" if self.mode == "full" else "JOIN"
            sources.append(f"{how} {name} ON {match}")
            if self.mode == "full":
                aligned = {k: f"coalesce({aligned[k]}, {name}.{k})" for k in keys}
        options = aligned | _expressions(measures)
        if (
            set(self.columns) <= aligned.keys()
            or len(set(self.columns)) != len(self.columns)
            or set(self.columns) - options.keys()
        ):
            raise InvalidPlan("Invalid output columns")
        sql = "WITH " + ",\n".join(ctes)
        sql += "\nSELECT " + ", ".join(options[key] for key in self.columns)
        sql += "\nFROM " + "\n".join(sources)
        if self.order:
            sql += "\nORDER BY " + ", ".join(
                f"{int(i)} {'DESC' if d else 'ASC'}" for i, d in self.order
            )
        if self.limit is not None:
            sql += f"\nLIMIT {int(self.limit)}"
        return sql


def _measure_options(fields):
    yield Output(None, "count")
    for f in fields:
        yield Output(f, "unique")
        yield Output(f, "count")
        if numeric(f.kind):
            for op in ("sum", "avg", "min", "max", "median"):
                yield Output(f, op)


def _layout(client, state, schema, tables, allowed):
    tasks = {
        "mode": ("How should independently summarized inputs be matched?", _MODES),
        "keys": (
            "How many grouping fields define the common grain? Include hidden grouping fields.",
            count(5, 1),
        ),
    }
    for i, name in enumerate(tables):
        tasks[f"n{i}"] = (
            f"How many different aggregates of {name} records are needed, including formula operands? Zero for lookup-only or unused tables.",
            count(4),
        )
    links = defaultdict(list)
    for e in schema.edges:
        if e.left in allowed and e.right in allowed:
            links[e.left, e.right].append(e)
    roles = {}
    for (left, right), edges in links.items():
        if len(edges) > 1:
            key = f"role{len(roles)}"
            roles[key] = {f"e{i}": e for i, e in enumerate(edges)}
            tasks[key] = (
                f"Which reference from {left} to {right} defines the requested grouping or time restriction for {left}?",
                {
                    k: " AND ".join(f"{left}.{a} = {right}.{b}" for a, b in e.pairs)
                    for k, e in roles[key].items()
                },
            )
    chosen = best(ask(client, state, tasks))
    sizes = {name: int(chosen[f"n{i}"]) for i, name in enumerate(tables) if chosen[f"n{i}"] != "0"}
    return (
        chosen["mode"],
        int(chosen["keys"]),
        sizes,
        tuple(opts[chosen[k]] for k, opts in roles.items()),
    )


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Offer independent aggregate alignment even without a raw event join path."""
    text = question.casefold()
    width = int(shape["width"])
    tables = sorted({f.table for f in fields.values()})
    if not 2 <= len(tables) <= 14 or len(fields) > 65 or not 1 <= width <= 12:
        return
    if not _SIGNAL.search(text) and len(_STAT.findall(text)) < 2:
        return
    allowed = set(tables) | {root, *(e.right for tree in trees for e in tree)}
    lookup = {e.right for e in schema.edges if e.left in allowed}
    # A daily summary can itself be the lookup target of detailed events.
    # In that case require explicit alignment language before asking for roles.
    if len(set(tables) - lookup) < 2 and not re.search(
        r"\b(?:side.by.side|independent\w*|separate\w*|align\w*|full outer)\b", text
    ):
        return
    state = request + "\n" + schema.describe(allowed)
    mode, nkeys, sizes, preferred = _layout(client, state, schema, tables, allowed)
    if mode == "skip" or not 2 <= len(sizes) <= 4 or sum(sizes.values()) > 8:
        return
    state += "\n" + _MODES[mode] + ". Independent sources: " + ", ".join(sizes)
    items = periods(question, today)
    joint = composite_constraints(fields, items, text)
    tasks, branches = {}, []
    for i, (owner, size) in enumerate(sizes.items()):
        paths = _paths(schema, owner, sizes, allowed, preferred)
        local = {k: f for k, f in fields.items() if f.table in paths}
        keys = {k: Output(f) for k, f in local.items()}
        for k, field in local.items():
            if temporal(field.kind):
                keys.update({f"{k}_{g}": Output(field, calc=g) for g in TIME if g != "plain"})
            tests = list(dict.fromkeys([*joint.get(k, ()), *constraints(field, items, text)]))[:60]
            if tests:
                tasks[f"where{i}_{k}"] = (
                    f"Before grouping {owner} only, which restriction applies to {field.label}? Respect this source's time window.",
                    {"no": "None"} | {f"c{j}": test for j, test in enumerate(tests)},
                )
        measures = {
            f"v{j}": m
            for j, m in enumerate(_measure_options(f for f in local.values() if f.table == owner))
        }
        if max(len(measures), len(keys)) > 205:
            return
        for j in range(nkeys):
            tasks[f"key{i}_{j}"] = (
                f"Select grouping key {j + 1} of {nkeys} for {owner} in request order. Match the same grain in each input.",
                {k: out.expr() for k, out in keys.items()},
            )
        for j in range(size):
            tasks[f"metric{i}_{j}"] = (
                f"Select aggregate {j + 1} of {size} for {owner} in request order, before cross-source calculations.",
                {k: out.expr() for k, out in measures.items()},
            )
        branches.append((owner, paths, local, keys, measures))

    votes = ask(client, state, tasks)
    for i, size in enumerate(sizes.values()):
        votes = distinct_slots(votes, (f"key{i}_{j}" for j in range(nkeys)))
        votes = distinct_slots(votes, (f"metric{i}_{j}" for j in range(size)))
    base = best(votes)
    labels = {k: tasks[k][1][value] for k, value in base.items()}
    names = {
        f"k{j}": " / ".join(labels[f"key{i}_{j}"] for i in range(len(sizes))) for j in range(nkeys)
    }
    values = [
        name + " " + labels[f"metric{i}_{j}"]
        for i, (name, n) in enumerate(sizes.items())
        for j in range(n)
    ]
    names.update(_expressions(values))
    final = {
        f"o{j}": (f"Which final output column #{j} of {width}, in request order?", names)
        for j in range(1, width + 1)
    }
    for j in range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1):
        final[f"s{j}"] = (
            f"Final ordering key #{j} including tie breaks?",
            {"stop": "No more keys"} | _order_options(width),
        )
    ns = limits(question)
    final["limit"] = (
        "Maximum result rows?",
        {"no": "Unlimited", "one": "One winner"} | {k: str(v) for k, v in ns.items() if v != 1},
    )
    votes.update(ask(client, state, final))
    for chosen, changes in alternatives(votes, limit=40):
        relations = []
        for i, (owner, paths, local, keys, measures) in enumerate(branches):
            group = tuple(keys[chosen[f"key{i}_{j}"]] for j in range(nkeys))
            metrics = tuple(measures[chosen[f"metric{i}_{j}"]] for j in range(sizes[owner]))
            needed = {out.field.table for out in group}
            tests = []
            for key, field in local.items():
                slot = f"where{i}_{key}"
                if chosen.get(slot, "no") != "no":
                    needed.add(field.table)
                    tests.append(tasks[slot][1][chosen[slot]])
            edges = tuple(dict.fromkeys(e for t in sorted(needed) for e in paths[t]))
            relations.append(Branch(owner, edges, group, metrics, tuple(tests)))
        columns = tuple(chosen[f"o{j}"] for j in range(1, width + 1))
        limit = ns.get(chosen["limit"], 1 if chosen["limit"] == "one" else None)
        yield (
            Alignment(
                tuple(relations),
                mode,
                columns,
                shape.get("zero", False),
                _sort(chosen, width),
                limit,
            ),
            {"alignment": mode, "sources": list(sizes), "choices": changes},
        )
