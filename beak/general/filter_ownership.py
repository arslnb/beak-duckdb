"""Offer an alternative when an attribute range was also applied to its join key."""

import re
from collections import defaultdict
from itertools import islice

import duckdb

from .algebra import _check_sql
from .assemble import _render
from .projection import _node


def _conjuncts(node):
    if node.get("type") == "CONJUNCTION_AND":
        for part in node["children"]:
            yield from _conjuncts(part)
    else:
        yield node


def _ref(expr):
    parts = expr.get("column_names", ())
    if len(parts) == 2:
        return tuple(s.casefold() for s in parts)


def _links(source):
    if source.get("type") != "JOIN" or source["join_type"] != "INNER":
        return
    for expr in _conjuncts(source.get("condition", {})):
        if expr.get("type") == "COMPARE_EQUAL":
            left, right = _ref(expr["left"]), _ref(expr["right"])
            if left and right:
                yield left, right
                yield right, left
    for child in ("left", "right"):
        yield from _links(source[child])


def _remove_duplicates(node):
    """Ignore OR, NOT, and expressions. Only compare direct filters in one SELECT."""
    where = node.get("where_clause", {})
    if where.get("type") != "CONJUNCTION_AND":
        return
    links = defaultdict(set)
    for key, other in _links(node.get("from_table", {})):
        links[key].add(other[0])
    tests = list(_conjuncts(where))
    ranges = defaultdict(dict)
    for i, expr in enumerate(tests):
        if expr.get("type") != "COMPARE_BETWEEN" or not (col := _ref(expr["input"])):
            continue
        bounds = [expr[k].get("literal", {}) for k in ("lower", "upper")]
        if all(val.get("kind") in {"INTEGER", "DECIMAL"} for val in bounds):
            ranges[tuple(val["text"] for val in bounds)][col] = i
    drop = set()
    for group in ranges.values():
        for col, i in group.items():
            if any(attr not in links and attr[0] in links.get(col, ()) for attr in group):
                drop.add(i)
                yield ".".join(col)
    if drop:
        keep = [expr for i, expr in enumerate(tests) if i not in drop]
        node["where_clause"] = keep[0] if len(keep) == 1 else where | {"children": keep}


def _revise(node):
    # Descend through CTEs, derived tables and independent UNION branches.
    if isinstance(node, list):
        for item in node:
            yield from _revise(item)
    elif isinstance(node, dict):
        if node.get("type") == "SELECT_NODE":
            yield from _remove_duplicates(node)
        for item in node.values():
            yield from _revise(item)


def alternatives(schema, batch):
    """Preserve the original. Let the regular verifier decide whether both ranges were asked for."""
    seeds = [
        (s, d)
        for s, d in islice(batch.items(), 12)
        if s.upper().count("BETWEEN") >= 2
        and "JOIN" in s.upper()
        and len(re.findall(r"\bBETWEEN\s+-?\d+", s, re.IGNORECASE)) >= 2
    ]
    if not seeds:
        return {}
    names = {name.casefold() for name in schema.tables}
    result, made = {}, set()
    with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as con:
        for sql, detail in seeds:
            try:
                tree = _node(con, sql)
                dropped = list(_revise(tree))
                if not dropped:
                    continue
                revised = _render(con, tree)
                if revised in batch or revised in result:
                    continue
                _check_sql(con, schema, revised, schema.tables, made, names)
                result[revised] = detail | {"duplicate_key_ranges": dropped}
                if len(result) >= 3:
                    break
            except (ValueError, KeyError, duckdb.Error):
                continue
    return result
