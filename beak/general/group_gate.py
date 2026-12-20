"""Qualify whole groups without restricting their members to the reported rows."""

import re
from itertools import islice

import duckdb

from beak.query import _objects, validate_sql

from .algebra import COMPARISONS, _check_sql, ident
from .assemble import _physical, _render
from .choices import alternatives, ask, best
from .eligibility import _combine, _inputs
from .literals import _QUOTED, _numbers, thresholds
from .projection import _node
from .schema import _columns


def _rules(question):
    text = _QUOTED.sub(" ", question.casefold())
    if not re.search(r"\b(?:distinct|different|another|multiple|unique|more than one)\b", text):
        return {}
    rules = {}
    if re.search(r"\b(?:another|other)\b", text) and re.search(r"\bdifferent\b", text):
        rules["peer"] = None
    if re.search(r"\b(?:multiple|another)\b", text):
        rules["ge2"] = ">= 2"
    for op, literal in thresholds(text):
        if literal.value.isdigit() and len(literal.value) < 8:
            rules[op + literal.value] = f"{COMPARISONS[op]} {literal.value}"
    for match, n in _numbers(text):
        if (
            n == int(n)
            and 0 < n <= 1_000_000
            and (
                re.search(r"\b(?:exactly|only)\s*$", text[: match.start()])
                or (
                    re.search(r"\b(?:with|having|have|had)\s*$", text[: match.start()])
                    and re.match(r"\s+(?:different|distinct|unique)\b", text[match.end() :])
                )
            )
        ):
            rules["eq" + str(int(n))] = f"= {int(n)}"
    return rules


def _keys(schema, table):
    keys = dict.fromkeys((col,) for col in schema.tables[table])
    for index in (schema.unique_keys, schema.indexed_keys):
        keys.update(dict.fromkeys(index.get(table, ())))
    for edge in schema.edges:
        if edge.left == table:
            keys[tuple(a for a, _ in edge.pairs)] = None
    return {f"k{i}": key for i, key in enumerate(keys) if key}


def _links(schema, table, keys):
    """Use complete catalog links or unambiguous matching typed key names."""
    result = {}
    for edge in schema.edges:
        for e in (edge, edge.reverse()):
            pairs = dict(e.pairs)
            if e.left == table and e.right != table and pairs.keys() == set(keys):
                result[e.right, tuple(pairs[k] for k in keys)] = None
    cols = {c.name: c for c in _columns(table, schema.tables[table])}
    for name, types in schema.tables.items():
        if name == table:
            continue
        targets = _columns(name, types)
        selected = []
        for key in keys:
            src = cols[key]
            matches = [
                c.name
                for c in targets
                if src.kind == c.kind
                and (
                    c.name.casefold() == key.casefold()
                    or (src.stem and src.marker and (src.stem, src.marker) == (c.stem, c.marker))
                )
            ]
            if len(matches) != 1:
                break
            selected.extend(matches)
        if len(set(selected)) == len(keys):
            result[name, tuple(selected)] = None
    return result


def _without(source, witness):
    """Replace a joined witness by an independent existence test. Never follow its joins."""
    if source["type"] == "BASE_TABLE":
        return None if source["table_name"] == witness else source
    side = source["join_type"]
    left, right = (_without(source[k], witness) for k in ("left", "right"))
    if left is None or right is None:
        # Replacing a filtered witness with a key-only test would lose a restriction.
        condition = source.get("condition", {})
        parts = condition["children"] if condition.get("type") == "CONJUNCTION_AND" else [condition]
        if any(
            expr.get("type") != "COMPARE_EQUAL"
            or not all(expr[k].get("column_names") for k in ("left", "right"))
            for expr in parts
        ):
            raise ValueError("Cannot remove a filtered witness")
    if right is None and side in ("INNER", "LEFT", "ANTI", "SEMI"):
        return left
    if left is None and side == "INNER":
        return right
    if left is None or right is None:
        raise ValueError("Unsupported witness join")
    return source | {"left": left, "right": right}


def _seed(con, sql, names, table, witness):
    validate_sql(con, sql, names)
    node = _node(con, sql)
    if (
        node.get("type") != "SELECT_NODE"
        or not _physical(node.get("from_table", {}))
        or node.get("cte_map", {}).get("map")
        or node.get("sample")
        or any(item.get("class") == "SUBQUERY" for item, _ in _objects(node))
    ):
        return
    inputs = _inputs(node)
    aliases = [alias for alias, name in inputs.items() if name == table]
    if len(aliases) != 1:
        return
    if witness and witness in inputs.values():
        node["from_table"] = _without(node["from_table"], witness)
        # Never remove a table used in the SELECT, another join key or a row filter.
        removed = {alias for alias, name in inputs.items() if name == witness}
        if any(
            item.get("column_names", [None])[0] in removed or item.get("class") == "STAR"
            for item, _ in _objects(node)
        ):
            return
    return node, aliases[0]


def _move_having(con, node, outer, attribute, bound):
    """Remove only an exact duplicate of the count check on the filtered rows."""
    check = f"count(DISTINCT {ident(outer)}.{ident(attribute)}) {bound}"
    expected = _render(con, _node(con, "SELECT 1 HAVING " + check))
    node = node.copy()
    having = node.pop("having")
    parts = having["children"] if having["type"] == "CONJUNCTION_AND" else [having]
    base = _node(con, "SELECT 1")
    keep = [p for p in parts if _render(con, base | {"having": p}) != expected]
    if keep:
        node["having"] = _combine("AND", keep)
    return node


def _qualify(con, node, outer, table, keys, attribute, bound, exclude, witness):
    alias = "_member"
    occupied = {name.casefold() for name in _inputs(node)}
    while alias in occupied:
        alias += "_"

    def equality(columns):
        return " AND ".join(
            f"{alias}.{ident(column)} = {ident(outer)}.{ident(key)}"
            for column, key in zip(columns, keys, strict=True)
        )

    # Only the group key is correlated. In particular a date or status filter
    # on the displayed rows cannot change the membership of this group.
    member = f"SELECT 1 FROM {ident(table)} AS {alias} WHERE {equality(keys)}"
    attr = f"{alias}.{ident(attribute)}"
    if bound is None:
        member += f" AND {attr} <> {ident(outer)}.{ident(attribute)}"
    else:
        group = ", ".join(f"{alias}.{ident(k)}" for k in keys)
        member += f" GROUP BY {group} HAVING count(DISTINCT {attr}) {bound}"
        if not exclude and node.get("having"):
            node = _move_having(con, node, outer, attribute, bound)
    tests = [("NOT " if exclude else "") + f"EXISTS ({member})"]
    if witness:
        other, columns, negative = witness
        sql = f"SELECT 1 FROM {ident(other)} AS {alias} WHERE {equality(columns)}"
        tests.append(("NOT " if negative else "") + f"EXISTS ({sql})")
    expression = _node(con, "SELECT 1 WHERE " + " AND ".join(tests))["where_clause"]
    if "where_clause" in node:
        expression = _combine("AND", [node["where_clause"], expression])
    return _render(con, node | {"where_clause": expression})


def proposals(client, schema, fields, request, question, leaders, reviewed):
    """Apply one bounded full-group check to a previously proposed row report."""
    if not leaders or len(question) > 1800 or not (rules := _rules(question)):
        return {}
    tables = list(dict.fromkeys(f.table for f in fields.values()))
    if not tables:
        return {}
    layout = best(
        ask(
            client,
            request,
            {
                "source": (
                    "Which event table has the repeated rows of each group? Ignore lookups and records used only for presence or absence.",
                    {f"t{i}": name for i, name in enumerate(tables)},
                ),
                "rule": (
                    "Which independent test must be applied across ALL records for a common key, before the report filters? Ignore counts requested only for display.",
                    {"none": "No such qualification"}
                    | {
                        k: (
                            "Another row differs from the current row on an attribute"
                            if bound is None
                            else "Number of distinct attribute values " + bound
                        )
                        for k, bound in rules.items()
                    },
                ),
                "polarity": (
                    "Should groups meeting this distinct-value test be included or excluded? Ignore absence of records in other tables.",
                    {
                        "keep": "Only include groups passing this test",
                        "exclude": "Exclude groups passing this test",
                    },
                ),
            },
        )
    )
    if layout["rule"] == "none":
        return {}
    table = tables[int(layout["source"][1:])]
    keys = _keys(schema, table)
    attributes = {f"a{i}": column for i, column in enumerate(schema.tables[table])}
    if not 2 <= len(attributes) <= 150:
        return {}
    state = request + f"\nGroup qualification on the complete {table} table."
    selected = best(
        ask(
            client,
            state,
            {
                "identity": (
                    "What key identifies one group across all of its rows?",
                    {k: ", ".join(cols) for k, cols in keys.items()},
                ),
                "attribute": (
                    "Which attribute must have different values across members of one group?",
                    attributes,
                ),
            },
        )
    )
    key, attribute = keys[selected["identity"]], attributes[selected["attribute"]]
    if attribute in key:
        return {}
    links = {"none": "No independent presence or absence condition"}
    options = {}
    for i, (other, columns) in enumerate(islice(_links(schema, table, key), 50)):
        for mode in ("present", "absent"):
            code = mode + str(i)
            links[code] = f"{mode} in {other} matching on {', '.join(columns)}"
            options[code] = (other, columns, mode == "absent")
    state += f"\nShared key: {', '.join(key)}. Distinct attribute: {attribute}."
    match = ask(
        client,
        state,
        {
            "witness": (
                "Does a separate table have to contain any record, or no record, for the entire group key? Ignore ordinary lookups and row filters.",
                links,
            )
        },
    )["witness"]["choice"]
    witness = options.get(match)
    names = {t.lower() for t in schema.tables}
    ordered = dict.fromkeys(sorted(leaders, key=leaders.get, reverse=True))
    ordered.update(dict.fromkeys(reviewed))
    with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as con:
        candidates = {}
        for sql in islice(ordered, 100):
            if len(sql) > 4500:
                continue
            try:
                seed = _seed(con, sql, names, table, witness[0] if witness else None)
                if not seed:
                    continue
                node, outer = seed
                label = _render(con, node)
                if len(label) <= 2800:
                    candidates.setdefault(label, (node, outer))
                if len(candidates) >= 8:
                    break
            except (ValueError, KeyError, duckdb.Error):
                continue
        if not candidates:
            return {}
        labels = {f"q{i}": s for i, s in enumerate(candidates)}
        votes = ask(
            client,
            state + "\nAdditional membership: " + links[match],
            {
                "report": (
                    "Select the correct report before the independent whole-group tests are added. Check the joins, dates, row filters, projected values and grouping. Avoid any redundant restriction or join for group eligibility.",
                    {"none": "No matching report"} | labels,
                )
            },
        )
        if votes["report"]["choice"] == "none":
            return {}
        result, made = {}, set()
        for pick, _ in alternatives(votes, limit=5):
            label = labels.get(pick["report"])
            if not label:
                continue
            node, outer = candidates[label]
            try:
                sql = _qualify(
                    con,
                    node,
                    outer,
                    table,
                    key,
                    attribute,
                    rules[layout["rule"]],
                    layout["polarity"] == "exclude",
                    witness,
                )
                _check_sql(con, schema, sql, schema.tables, made, names)
            except (ValueError, duckdb.Error):
                continue
            if sql not in reviewed:
                result[sql] = {"group_gate": layout | selected | pick | {"witness": match}}
        return result
