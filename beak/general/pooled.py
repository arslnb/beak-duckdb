"""Compile a common event relation from independent, similarly shaped tables."""

import re
from collections import defaultdict
from dataclasses import dataclass

from .algebra import ident, string
from .choices import ask, best
from .literals import _QUOTED
from .schema import Edge, Schema, _columns

_SIGNAL = re.compile(
    r"\b(?:combin\w*|pool\w*|jointly|across|merge\w*|union|together|regardless of source)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Pool:
    schema: Schema
    root: str
    sources: tuple[str, ...]
    definition: str

    def attach(self, sql):
        join = ",\n" + sql[5:] if sql.startswith("WITH ") else "\n" + sql
        return "WITH " + self.definition + join


def _compatible(schema, owners):
    """Only merge unambiguous measures with identical normalized names and types."""
    common = {}
    for i, t in enumerate(owners):
        slots = defaultdict(list)
        for col in _columns(t, schema.tables[t]):
            if col.stem and not col.marker:
                slots[col.stem, schema.tables[t][col.name]].append(col.name)
        single = {key: items[0] for key, items in slots.items() if len(items) == 1}
        common = (
            {k: (v,) for k, v in single.items()}
            if not i
            else {k: (*common[k], single[k]) for k in common if k in single}
        )
    return common


def _roles(client, schema, owners, selected, request):
    by_source = {t: defaultdict(list) for t in owners}
    for e in schema.edges:
        if e.left in by_source and e.right in selected and schema.is_lookup(e):
            # Match the complete target key, independent of declaration order.
            key = (e.right, tuple(sorted(b for _, b in e.pairs)))
            by_source[e.left][key].append(e)
    choices = {}
    for key in by_source[owners[0]]:
        if not all(key in by_source[t] for t in owners):
            continue
        for t in owners:
            choices[t, key] = by_source[t][key]
    tasks = {}
    menus = {}
    for i, ((t, key), options) in enumerate(choices.items()):
        if len(options) > 1:
            dest = key[0]
            menus[t, key] = f"role{i}"
            tasks[f"role{i}"] = (
                f"Which relationship on {t} supplies {dest} when combining these events? Keep the same semantic role across sources, unless the user specified different ones.",
                {"skip": "No clear role"}
                | {
                    str(j): " AND ".join(f"{t}.{a} = {dest}.{b}" for a, b in edge.pairs)
                    for j, edge in enumerate(options)
                },
            )
    if len(tasks) > 24:
        return {}
    votes = best(ask(client, request, tasks))
    result = {}
    for key in by_source[owners[0]]:
        if not all((t, key) in choices for t in owners):
            continue
        indexes = [votes.get(menus.get((t, key)), "0") for t in owners]
        if "skip" in indexes:
            continue
        result[key] = [choices[t, key][int(i)] for t, i in zip(owners, indexes, strict=True)]
    return result


def prepare(client, schema, selected, request, question):
    """Expose a named CTE and its lookup schema for one outer planning pass."""
    if not _SIGNAL.search(_QUOTED.sub(" ", question)) or len(selected) > 18:
        return
    children = set(selected)
    for edge in schema.edges:
        if edge.left in selected and schema.is_lookup(edge):
            children.discard(edge.right)
    if not 2 <= len(children) <= 8:
        return
    tasks = {
        "pool": (
            "Can the answer be computed by stacking the requested independent event rows before a common set of lookups and calculations?",
            {
                "no": "Separate comparisons, only one source, or matching individual records.",
                "yes": "Stack interchangeable events with UNION ALL, keeping duplicates.",
            },
        )
    }
    menu = {f"input{i}": t for i, t in enumerate(sorted(children))}
    for k, t in menu.items():
        tasks[k] = (
            f"Should rows of {t} enter this combined population?",
            {"yes": "Include events", "no": "Omit"},
        )
    state = request + "\nSchema:\n" + schema.describe(selected)
    picked = best(ask(client, state, tasks))
    owners = tuple(t for k, t in menu.items() if picked[k] == "yes")
    if picked["pool"] != "yes" or not 2 <= len(owners) <= 4:
        return
    common = _compatible(schema, owners)
    if not common:
        return
    root = "combined_events"
    while root.casefold() in {t.casefold() for t in schema.tables}:
        root += "_"
    cols = {}
    mapping = {}

    def add(name, values):
        while name.casefold() in {c.casefold() for c in cols}:
            name += "_"
        types = {schema.tables[t][v] for t, v in zip(owners, values, strict=True)}
        if len(types) != 1:
            return
        cols[name] = types.pop()
        mapping[name] = values
        return name

    edges = []
    lookups = set(selected) - children
    for (target, keys), paths in _roles(client, schema, owners, lookups, state).items():
        parts = []
        for key in keys:
            values = tuple(next(a for a, b in path.pairs if b == key) for path in paths)
            name = add(target + "_" + key, values)
            if name:
                parts.append((name, key))
        if len(parts) == len(keys):
            edges.append(Edge(root, target, tuple(parts), 1.0))
    for values in common.values():
        add(values[0], values)
    if not cols or len(cols) > 90:
        return
    source = "event_source"
    while source.casefold() in {c.casefold() for c in cols}:
        source += "_"
    cols[source] = "VARCHAR"
    branches = []
    for i, t in enumerate(owners):
        expressions = [ident(v[i]) for v in mapping.values()]
        branches.append(f"SELECT {', '.join(expressions)}, {string(t)} FROM {ident(t)}")
    definition = (
        f"{ident(root)} ({', '.join(map(ident, cols))}) AS (\n"
        + "\nUNION ALL\n".join(branches)
        + "\n)"
    )
    # A table inferred only from a source's name may play no part in the
    # final calculation. Make reachable lookups available but optional.
    reachable = {e.right for e in edges}
    while True:
        more = [
            e
            for e in schema.edges
            if e.left in reachable and e.right in lookups - reachable and schema.is_lookup(e)
        ]
        if not more:
            break
        edges.extend(more)
        reachable.update(e.right for e in more)
    tables = {root: cols} | {t: schema.tables[t] for t in sorted(reachable)}
    graph = Schema(
        tables,
        edges,
        {k: v for k, v in schema.terms.items() if k[0] in reachable},
        {k: v for k, v in schema.unique_keys.items() if k in reachable},
        {k: v for k, v in schema.indexed_keys.items() if k in reachable},
    )
    return Pool(graph, root, owners, definition)
