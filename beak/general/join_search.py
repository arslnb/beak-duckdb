"""Revisit rejected join paths while keeping the complete report around them."""

import re
from collections import defaultdict, deque
from dataclasses import dataclass
from itertools import islice

import duckdb

from beak.query import _objects, validate_sql

from .algebra import InvalidPlan, _check_sql, ident
from .assemble import _render
from .choices import ask
from .literals import _QUOTED
from .projection import _node
from .schema import Edge, _words

_SHARED = re.compile(r"\b(?:both|same|common|share[ds]?|matching|identical)\b", re.IGNORECASE)


def _table(node):
    if node.get("type") != "BASE_TABLE" or node.get("alias") or node.get("sample"):
        raise InvalidPlan("A role must already have a catalog name")
    return node["table_name"]


def _conditions(node):
    if node.get("type") == "CONJUNCTION_AND":
        for child in node["children"]:
            yield from _conditions(child)
    elif node.get("type") == "COMPARE_EQUAL":
        yield tuple(node["left"]["column_names"]), tuple(node["right"]["column_names"])
    else:
        raise InvalidPlan("Only catalog key comparisons can be rewired")


def _identity(edge):
    return edge.left, edge.right, tuple(sorted(edge.pairs))


@dataclass(frozen=True)
class Seed:
    root: str
    kind: str
    tree: tuple[Edge, ...]
    used: frozenset[str]
    body: dict
    fingerprint: str

    def key(self, tree):
        return self.root, self.kind, self.fingerprint, frozenset(map(_identity, tree))


def _parse(con, sql, names, catalog):
    validate_sql(con, sql, names)
    node = _node(con, sql)
    if node["type"] != "SELECT_NODE" or node.get("cte_map", {}).get("map") or node.get("sample"):
        return
    source = node.pop("from_table")
    kind = source.get("join_type")
    if kind not in {"INNER", "LEFT"}:
        return
    # Rewriting a role in a nested scope could capture another reference.
    used = set()
    for obj, _ in _objects(node):
        if obj.get("class") in {"STAR", "SUBQUERY"} or obj.get("type") == "BASE_TABLE":
            return
        if obj.get("class") == "COLUMN_REF":
            cols = obj["column_names"]
            if len(cols) != 2:
                return
            used.add(cols[0])
    tree, reached = [], set()
    while source["type"] == "JOIN":
        if (
            len(tree) >= 8
            or source["join_type"] != kind
            or source["ref_type"] != "REGULAR"
            or source.get("using_columns")
        ):
            return
        target = _table(source["right"])
        if target in reached:
            return
        reached.add(target)
        pairs = []
        owner = None
        for x, y in _conditions(source["condition"]):
            if len(x) != 2 or len(y) != 2:
                return
            if x[0] == target:
                x, y = y, x
            if y[0] != target or x[0] in reached or (owner and owner != x[0]):
                return
            owner = x[0]
            pairs.append((x[1], y[1]))
        tree.append(catalog[owner, target, tuple(sorted(pairs))])
        source = source["left"]
    root = _table(source)
    if root in reached or not used <= reached | {root}:
        return
    # Use DuckDB's own normalized serialization to identify duplicate report
    # bodies independently of whitespace, identifier quoting or join order.
    base = _node(con, "SELECT * FROM " + ident(root))["from_table"]
    fingerprint = _render(con, node | {"from_table": base})
    return Seed(root, kind, tuple(reversed(tree)), frozenset(used), node, fingerprint)


def _paths(graph, reached, target):
    """Bounded backward search, stopping at the first already reachable owner."""
    queue = deque([(target, (), {target})])
    for _ in range(160):
        if not queue:
            return
        current, tail, seen = queue.popleft()
        for edge in graph[current]:
            if edge.left in seen:
                continue
            path = (edge, *tail)
            if edge.left in reached:
                yield path
            elif len(path) < 5 and len(queue) < 160:
                queue.append((edge.left, path, seen | {edge.left}))


def _routes(schema, seed, graph):
    # Retain the entire original prefix to every non-lookup relationship.
    # Neither add a many-side branch nor change the grain feeding one.
    fixed = set()
    for edge in reversed(seed.tree):
        if not schema.is_lookup(edge) or edge.right in fixed:
            fixed.update((edge.left, edge.right))
    initial = tuple(e for e in seed.tree if e.right in fixed)
    pool = [initial]
    for target in (e.right for e in seed.tree if e.right in seed.used):
        expanded = {}
        for tree in pool:
            reached = {seed.root, *(e.right for e in tree)}
            paths = [()] if target in reached else islice(_paths(graph, reached, target), 12)
            for path in paths:
                candidate = (*tree, *path)
                if len(candidate) <= 10:
                    expanded.setdefault(frozenset(map(_identity, candidate)), candidate)
        pool = sorted(expanded.values(), key=lambda t: (len(t), -sum(e.score for e in t)))[:32]
    yield from pool


def _test(edge):
    return " AND ".join(
        f"{ident(edge.left)}.{ident(a)} = {ident(edge.right)}.{ident(b)}" for a, b in edge.pairs
    )


def _from(seed, tree, extra=None):
    parts = [ident(seed.root)]
    reached = {seed.root}
    for edge in tree:
        join = "LEFT JOIN" if seed.kind == "LEFT" else "JOIN"
        parts.append(f"{join} {ident(edge.right)} ON {_test(edge)}")
        reached.add(edge.right)
        if extra and {extra.left, extra.right} <= reached:
            # A constraint between two paths is local to their first common scope.
            parts.append("AND " + _test(extra))
            extra = None
    return "\n".join(parts)


def _intersections(schema, seed, graph, tree):
    """Reach the same lookup by two independently named roles, without cycles."""
    reached = {seed.root, *(e.right for e in tree)}
    for existing in tree:
        if existing.right not in seed.used or not schema.is_lookup(existing):
            continue
        descendants = {existing.right}
        for edge in tree:
            if edge.left in descendants:
                descendants.add(edge.right)
        for path in islice(_paths(graph, reached, existing.right), 12):
            if path[0].left in descendants or len(tree) + len(path) > 10:
                continue
            *bridge, extra = path
            if _identity(extra) == _identity(existing):
                continue
            yield (*tree, *bridge), extra


def _options(schema, seed, graph, shared, seen):
    for tree in _routes(schema, seed, graph):
        key = seed.key(tree)
        if key not in seen:
            seen.add(key)
            yield _from(seed, tree), tree
        if not shared or seed.kind != "INNER":
            continue
        for extended, extra in _intersections(schema, seed, graph, tree):
            key = seed.key((*extended, extra))
            if key not in seen:
                seen.add(key)
                yield _from(seed, extended, extra), (*extended, extra)


def proposals(client, schema, request, question, leaders, reviewed):
    """Rebind only selected alternatives on empty tables, before final SQL review."""
    if not leaders or len(question) > 1800 or not schema.edges:
        return {}
    text = _QUOTED.sub(" ", question)
    words = set(_words(text))
    graph, catalog = defaultdict(list), {}
    for edge in schema.edges:
        for direction in (edge, edge.reverse()):
            catalog[_identity(direction)] = direction
        if schema.is_lookup(edge):
            graph[edge.right].append(edge)
    if not graph:
        return {}
    for choices in graph.values():
        choices.sort(key=lambda e: (-len(words.intersection(_words(_test(e)))), -e.score))
    ranked = sorted(leaders, key=leaders.get, reverse=True)[:10]
    names = {t.lower() for t in schema.tables}
    seen, seeds, tasks, menus = set(), {}, {}, {}
    with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as con:
        for sql in dict.fromkeys([*ranked, *islice(reviewed, 80)]):
            if len(sql) > 3500 or not re.search(r"\bJOIN\b", sql, re.IGNORECASE):
                continue
            try:
                seed = _parse(con, sql, names, catalog)
            except (KeyError, ValueError, duckdb.Error):
                continue
            if not seed or seed.key(seed.tree) in seen:
                continue
            seen.add(seed.key(seed.tree))
            if sql in leaders:
                seeds[sql] = seed
        for sql, seed in seeds.items():
            options = _options(schema, seed, graph, _SHARED.search(text), seen)
            routes = {f"r{i}": route for i, route in enumerate(islice(options, 10))}
            if not routes:
                continue
            key = f"route{len(tasks)}"
            tasks[key] = (
                "Can replacing only the join path below answer the question? Check which event or lookup role supplies each field. Respect required existence tests and restrictions. Choose none if any other clause is wrong.\n"
                + sql,
                {"none": "No faithful replacement"} | {k: path for k, (path, _) in routes.items()},
            )
            menus[key] = seed, routes
            if len(tasks) == 4:
                break
        if not tasks:
            return {}
        votes = ask(client, request, tasks)
        result, made = {}, set()
        for key, vote in votes.items():
            seed, routes = menus[key]
            route = vote["choice"]
            if route not in routes:
                continue
            path, tree = routes[route]
            try:
                source = _node(con, "SELECT * FROM " + path)["from_table"]
                candidate = _render(con, seed.body | {"from_table": source})
                if candidate in reviewed or candidate in result:
                    continue
                tables = [seed.root, *(e.right for e in tree)]
                _check_sql(con, schema, candidate, tables, made, names)
            except (ValueError, KeyError, duckdb.Error):
                continue
            result[candidate] = {
                "join_search": {"tables": list(dict.fromkeys(tables)), "path": path}
            }
    return result
