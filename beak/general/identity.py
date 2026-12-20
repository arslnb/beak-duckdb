"""Rethink *what* a nested query counts without rewriting its other blocks."""

import re
from copy import deepcopy
from itertools import islice

import duckdb

from beak.query import _objects, validate_sql

from .algebra import _check_sql, ident
from .assemble import _physical, _render
from .choices import alternatives, ask
from .eligibility import _inputs
from .projection import _node

_TRIGGER = re.compile(
    r"\b(?:counts?|number|how many|unique|distinct|each|per|groups?|at least|zero|including)\b",
    re.IGNORECASE,
)


def _counts(obj):
    """Visit only this block. Process every nested SELECT in a separate scope."""
    if isinstance(obj, list):
        for item in obj:
            yield from _counts(item)
    if not isinstance(obj, dict) or obj.get("class") in ("SUBQUERY", "WINDOW"):
        return
    if obj.get("function_name") in ("count", "count_star"):
        yield obj
        return
    for item in obj.values():
        yield from _counts(item)


def _units(schema, inputs, node):
    """Candidate identities include entire composite keys and both sides of a join."""
    units = {"count(*)": "Every retained row"}
    for alias, name in inputs.items():
        keys = list(schema.unique_keys.get(name, ())) + list(schema.indexed_keys.get(name, ()))
        for expr, _ in _objects(node["from_table"]):
            if expr.get("type") != "COLUMN_REF":
                continue
            cols = expr["column_names"]
            if len(cols) == 2 and cols[0] == alias and cols[1] in schema.tables[name]:
                keys.append((cols[1],))
        for key in dict.fromkeys(keys):
            prefix = ident(alias) + "."
            fields = [prefix + ident(k) for k in key]
            if len(fields) == 1:
                units[f"count({fields[0]})"] = "Non-null matches, including repeats"
                units[f"count(DISTINCT {fields[0]})"] = "Distinct non-null identities"
            elif fields and all(
                schema.tables[name][k] in ("VARCHAR", "BOOLEAN", "UUID")
                or schema.tables[name][k].endswith("INT")
                or schema.tables[name][k].endswith("INTEGER")
                for k in key
            ):
                # Use a length-prefixed tuple for primitive keys supported by
                # the report grammar. Separators alone can collide in text.
                present = " AND ".join(f"{f} IS NOT NULL" for f in fields)
                values = [f"CAST({f} AS VARCHAR)" for f in fields]
                row = "concat(" + ", ".join(f"length({v}), ':', {v}" for v in values) + ")"
                sql = f"count(DISTINCT CASE WHEN {present} THEN {row} END)"
                units[sql] = "Distinct complete identities"
    return units


def _edits(con, schema, tree):
    tasks, sites = {}, {}
    for i, (block, ctes) in enumerate(_objects(tree)):
        if block.get("type") != "SELECT_NODE" or not _physical(block.get("from_table", {})):
            continue
        inputs = _inputs(block)
        if any(t not in schema.tables or t.lower() in ctes for t in inputs.values()):
            continue
        if len(inputs) > 8:
            continue
        units = _units(schema, inputs, block)
        if len(units) <= 1:
            continue
        # When SELECT and HAVING count the exact same thing, update them
        # together. Never mix two different conditional metrics.
        counts = {}
        for field in ("select_list", "having", "modifiers"):
            for node in _counts(block.get(field)):
                if node.get("order_bys", {}).get("orders"):
                    continue
                core = {k: v for k, v in node.items() if k != "alias"}
                label = _render(con, _node(con, "SELECT 1") | {"select_list": [core]})
                counts.setdefault(label, []).append(node)
        if not counts:
            continue
        context = _render(con, block)
        if len(context) > 4400:
            continue
        for label, same in counts.items():
            slot = f"identity{i}_{len(tasks)}"
            menu = {f"u{j}": sql for j, sql in enumerate(islice(units, 32))}
            tasks[slot] = (
                (
                    f"Only in this SELECT block:\n{context}\nWhich unit should {label[7:]} "
                    "count? Its existing FILTER is retained. Avoid duplicate identities from "
                    "other child tables and phantom rows from unmatched LEFT JOINs."
                ),
                {"keep": "Keep original count"} | {k: f"{v} — {units[v]}" for k, v in menu.items()},
            )
            sites[slot] = (menu, same)
            if len(tasks) == 9:
                return tasks, sites
    return tasks, sites


def _apply(con, tree, sites, choices):
    # Rebuild the expression node, not just its name. DuckDB stores the
    # function name, qualified path and distinct flag separately.
    updates = []
    try:
        for k, (menu, same) in sites.items():
            if choices[k] == "keep":
                continue
            term = _node(con, "SELECT " + menu[choices[k]])["select_list"][0]
            for node in same:
                updates.append((node, node.copy()))
                carry = {attr: node[attr] for attr in ("filter", "alias") if attr in node}
                node.clear()
                node.update(deepcopy(term) | carry)
        return _render(con, tree) if updates else None
    finally:
        for node, original in reversed(updates):
            node.clear()
            node.update(original)


def proposals(client, schema, request, question, leaders, reviewed):
    if not leaders or len(question) > 1600 or not _TRIGGER.search(question):
        return {}
    names = {name.lower() for name in schema.tables}
    found, made, seen = {}, set(), set()
    with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as con:
        seeds = sorted(leaders, key=leaders.get, reverse=True)
        used = 0
        for sql in seeds[:10]:
            if not re.search(r"\bcount(?:_star)?\s*\(", sql, re.IGNORECASE) or len(sql) > 4900:
                continue
            try:
                validate_sql(con, sql, names)
                tree = _node(con, sql)
                original = _render(con, tree)
                tasks, sites = _edits(con, schema, tree)
            except (KeyError, ValueError, duckdb.Error):
                continue
            if not tasks or original in seen:
                continue
            seen.add(original)
            votes = ask(client, request + "\nWhole query:\n" + sql, tasks)
            for chosen, _ in alternatives(votes, limit=4):
                try:
                    query = _apply(con, tree, sites, chosen)
                    if not query or query in seen or query in reviewed:
                        continue
                    seen.add(query)
                    _check_sql(con, schema, query, schema.tables, made, names)
                    found[query] = {"identity": chosen}
                except (ValueError, duckdb.Error):
                    continue
                if len(found) >= 6:
                    return found
            used += 1
            if used == 3:
                break
    return found
