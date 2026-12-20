"""Expose repeated lookup paths as separate, catalog-backed table roles."""

from collections import defaultdict
from dataclasses import dataclass, replace
from itertools import combinations

import duckdb

from .algebra import ident
from .choices import ask
from .schema import Edge, Schema, _words


def _rewrite(aliases):
    # DuckDB token positions are UTF-8 byte offsets. Only rewrite a relation at
    # a generated FROM/JOIN site, never a column qualifier or quoted value.
    # DuckDB's SQL serializer can remove identifier quotes and parenthesize
    # joins when we reassemble a candidate from multiple plans.
    physical = {
        spelling.encode(): (ident(table).encode(), ident(alias).encode())
        for alias, table in aliases.items()
        for spelling in (ident(alias), alias)
    }

    def rewrite(sql):
        raw = sql.encode()
        tokens = duckdb.tokenize(sql)
        parts = []
        for i, (at, kind) in enumerate(tokens):
            if kind == duckdb.token_type.comment:
                continue
            stop = tokens[i + 1][0] if i + 1 < len(tokens) else len(raw)
            parts.append((at, raw[at:stop].rstrip()))
        result = bytearray()
        offset = 0
        for i, (at, token) in enumerate(parts):
            if token not in physical:
                continue
            prev = i - 1
            while prev >= 0 and parts[prev][1] == b"(":
                prev -= 1
            if prev < 0 or parts[prev][1].upper() not in (b"FROM", b"JOIN"):
                continue
            following = parts[i + 1][1].upper() if i + 1 < len(parts) else b""
            if following == b".":  # e.g. extract(year FROM "role"."date")
                continue
            result.extend(raw[offset:at])
            table, alias = physical[token]
            result.extend(table)
            if following != b"AS":  # correlated subqueries already assign their own aliases
                result.extend(b" AS " + alias)
            offset = at + len(token)
        result.extend(raw[offset:])
        return result.decode()

    return rewrite


@dataclass(frozen=True)
class _Lookup:
    roles: tuple[Edge, ...]
    # Each path starts at the repeated dimension and follows its parent keys.
    paths: dict[str, tuple[Edge, ...]]


def _lookups(schema, selected, root):
    families = defaultdict(list)
    for edge in schema.edges:
        families[edge.left, edge.right].append(edge)
    repeated = {
        key: tuple(edges)
        for key, edges in families.items()
        if 2 <= len(edges) <= 8 and len({tuple(a for a, _ in e.pairs) for e in edges}) == len(edges)
    }
    if not repeated or len(selected) < 2:
        return
    # A tree may be rooted at either end. Orient edges by their original
    # foreign-key direction before growing the parent side of a lookup.
    known = set(schema.edges)
    for tree in schema.trees(root, selected, limit=1):
        links = [e if e in known else e.reverse() for e in tree]
        for base in links:
            roles = repeated.get((base.left, base.right))
            if not roles:
                continue
            paths = {base.right: ()}
            pending = [base.right]
            while pending:
                source = pending.pop()
                for edge in links:
                    if edge.left == source and edge.right not in paths:
                        paths[edge.right] = (*paths[source], edge)
                        pending.append(edge.right)
            # A second fact or nested repeated lookup needs its own assignment.
            # Do not silently attach it to the first matching alias.
            if any(
                (e.right in paths and e != base and e.left not in paths)
                or (e.left in paths and (e.left, e.right) in repeated)
                for e in links
            ):
                continue
            if selected.intersection(paths):
                yield _Lookup(roles, paths)


def _options(roles):
    labels = [" AND ".join(f"{e.left}.{a} = {e.right}.{b}" for a, b in e.pairs) for e in roles]
    paths = {"auto": ()}
    options = {"auto": "No specific role is required or the path is unclear"}
    for n in sorted({1, 2, len(roles)}):
        for subset in combinations(range(len(roles)), n):
            key = "use_" + "_".join(map(str, subset))
            paths[key] = subset
            options[key] = " + ".join(labels[i] for i in subset)
    return options, paths


def _name(lookup, index, table, reserved):
    edge = lookup.roles[index]
    words = [word for col, _ in edge.pairs for word in _words(col)]
    stem = "_".join(words) or f"role_{index}"
    suffix = "_".join(_words(table)) or "lookup"
    name = f"{stem}__{suffix}"
    while name.casefold() in reserved:
        name += "_"
    reserved.add(name.casefold())
    return name


def _catalog(schema, selected, root, assignments):
    aliases = {}
    reserved = {t.casefold() for t in schema.tables}
    replaced = set()
    chosen = set(selected)
    edges = []
    for lookup, requested in assignments:
        # Intermediate parents are required only along the paths to a requested
        # role. A filter on one parent must not force a join on its sibling.
        need = defaultdict(set)
        for table, indexes in requested.items():
            need[table].update(indexes)
            for edge in lookup.paths[table]:
                need[edge.left].update(indexes)
        names = {}
        for table, indexes in need.items():
            chosen.discard(table)
            for i in sorted(indexes):
                alias = _name(lookup, i, table, reserved)
                names[table, i] = alias
                aliases[alias] = table
                chosen.add(alias)
                if root == table:
                    root = alias
        for (table, i), alias in names.items():
            if path := lookup.paths[table]:
                edge = path[-1]
                edges.append(replace(edge, left=names[edge.left, i], right=alias))
            else:
                edges.append(replace(lookup.roles[i], right=alias))
        replaced.update(need)
    edges.extend(e for e in schema.edges if e.left not in replaced and e.right not in replaced)
    physical = {t: t for t in schema.tables if t not in replaced} | aliases
    tables = {alias: schema.tables[t].copy() for alias, t in physical.items()}
    terms = {
        (alias, column): schema.terms[t, column]
        for alias, t in physical.items()
        for column in tables[alias]
        if (t, column) in schema.terms
    }
    keys = {
        alias: schema.unique_keys[t] for alias, t in physical.items() if t in schema.unique_keys
    }
    indexed = {
        alias: schema.indexed_keys[t] for alias, t in physical.items() if t in schema.indexed_keys
    }
    return Schema(tables, edges, terms, keys, indexed), chosen, root, _rewrite(aliases)


def expand(schema, selected, root, request, client):
    """Yield a role-specific catalog when needed, then the untouched fallback.

    Bind and review against the yielded catalog. Apply the fourth return value
    once to accepted SQL, before validation against the physical catalog.
    """
    tasks, slots = {}, []
    for lookup in _lookups(schema, selected, root):
        options, paths = _options(lookup.roles)
        keys = {}
        for table in sorted(selected.intersection(lookup.paths)):
            key = f"role{len(tasks)}"
            tasks[key] = (
                f"Which lookup paths are needed for attributes of {table}? Include filters, comparisons, grouping and output columns. Choose multiple paths only when different roles are used in the report.",
                options,
            )
            keys[table] = key
        slots.append((lookup, paths, keys))
    if tasks:
        votes = ask(client, request + "\n" + schema.describe(selected), tasks)
        assignments = []
        for lookup, paths, keys in slots:
            chosen = {t: paths[votes[key]["choice"]] for t, key in keys.items()}
            # A selected intermediate lookup can be a pure bridge. Its parent
            # identifies the necessary role even when it has no direct vote.
            covered = {t for t, indexes in chosen.items() if indexes}
            for table in tuple(covered):
                covered.update(edge.left for edge in lookup.paths[table])
            if chosen.keys() <= covered:
                assignments.append((lookup, chosen))
        if assignments:
            candidate = _catalog(schema, selected, root, assignments)
            virtual, tables, anchor, _ = candidate
            if len(virtual.tables) <= 150 and virtual.trees(anchor, tables, limit=1):
                yield candidate
    yield schema, selected, root, lambda sql: sql
