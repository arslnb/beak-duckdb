"""Repair a missing or extra result column without changing the input population."""

import json
import re

import duckdb

from .algebra import AGGREGATES, Output, _check_sql, numeric
from .assemble import _physical, _render
from .choices import alternatives, ask, best
from .literals import _QUOTED

_REDUCTIONS = {
    "avg": r"averag\w*|means?|avg",
    "sum": r"totals?|sums?|summed",
    "min": r"minimums?|earliest|lowest|min",
    "max": r"maximums?|latest|highest|max",
    "median": r"medians?",
    "count": r"counts?|how many|number of",
    "unique": r"unique|distinct",
    "stddev_samp": r"standard deviations?|stddev",
}


def _node(con, sql):
    text = con.execute(
        "SELECT json_serialize_sql(?, skip_null:=true, skip_empty:=true)", [sql]
    ).fetchone()[0]
    return json.loads(text)["statements"][0]["node"]


def _appendable(node):
    if not _physical(node.get("from_table", {})) or node.get("cte_map", {}).get("map"):
        return False
    if any(m["type"] == "DISTINCT_MODIFIER" for m in node.get("modifiers", ())):
        return False
    return bool(node.get("group_expressions")) or any(
        item.get("function_name") in AGGREGATES | {"count_star"} for item in node["select_list"]
    )


def _missing(node, fields, text):
    """Select additional metrics from fields of this query's physical inputs."""
    if not _appendable(node):
        return {}
    tables = set()

    def walk(src):
        if src["type"] == "BASE_TABLE":
            tables.add(src.get("alias") or src["table_name"])
        else:
            walk(src["left"])
            walk(src["right"])

    walk(node["from_table"])
    found = set()
    for expr in node["select_list"]:
        if expr.get("filter"):
            continue
        children = expr.get("children") or [v["expression"] for v in expr.get("arguments", ())]
        if len(children) != 1 or not children[0].get("column_names"):
            continue
        op = expr.get("function_name")
        if expr.get("distinct"):
            if op != "count":
                continue
            op = "unique"
        found.add((op, tuple(s.casefold() for s in children[0]["column_names"])))
    options = {}
    for op, words in _REDUCTIONS.items():
        if not re.search(rf"\b(?:{words})\b", text):
            continue
        for field in fields.values():
            if field.table not in tables or not numeric(field.kind):
                continue
            name = field.column.casefold()
            if (op, (field.table.casefold(), name)) in found or (op, (name,)) in found:
                continue
            expr = Output(field, op).expr()
            options[f"m{len(options)}"] = expr
    return options if len(options) <= 155 else {}


def _edit(con, sql, node, existing, missing, pick):
    """Append the aggregate last to preserve all ordinal GROUP/ORDER BY references."""
    action = pick["action"]
    width = len(existing)
    order = list(range(1, width + 1))
    if action in {"remove", "replace"}:
        drop = int(pick["drop"])
        order.remove(drop)
    if action in {"add", "replace"}:
        if not missing or width >= 32:
            return
        expression = _node(con, "SELECT " + missing[pick["new"]])["select_list"][0]
        if action == "replace":
            # Replacing a metric must also change a ranking based on its
            # ordinal. Hiding the old metric after LIMIT selects the wrong rows.
            projection = list(node["select_list"])
            old = projection[drop - 1]
            if old.get("function_name") not in AGGREGATES or old.get("filter"):
                return
            if (
                node.get("having")
                or node.get("qualify")
                or any(
                    order["expression"].get("literal", {}).get("kind") != "INTEGER"
                    for modifier in node.get("modifiers", ())
                    for order in modifier.get("orders", ())
                )
            ):
                return
            projection[drop - 1] = expression
            return _render(con, node | {"select_list": projection})
        sql = _render(con, node | {"select_list": [*node["select_list"], expression]})
        width += 1
        place = int(pick["place"])
        order.insert(place - 1, width)
    if not order or action == "none":
        return
    names = ", ".join(f"c{i}" for i in range(1, width + 1))
    columns = ", ".join(f"c{i}" for i in order)
    return f"SELECT {columns} FROM (\n{sql}\n) AS visible({names})"


def _repair(client, con, sql, fields, state, text):
    node = _node(con, sql)
    if node.get("type") != "SELECT_NODE" or node.get("sample"):
        return
    columns = con.execute("DESCRIBE " + sql).fetchall()
    expressions = node["select_list"]
    if not 2 <= len(columns) == len(expressions) <= 24:
        return
    existing = {str(i): f"#{i}: {name}" for i, (name, *_) in enumerate(columns, 1)}
    missing = _missing(node, fields, text)
    actions = {"none": "No single column correction suffices", "remove": "Hide one extra column"}
    if missing:
        actions.update(
            add="Insert one missing statistic", replace="Replace one incorrect statistic"
        )
    tasks = {
        "action": (
            "Which single change fixes the displayed columns? Keep the existing grain and all restrictions.",
            actions,
        ),
        "drop": (
            "If removing or replacing one column, which one is unnecessary or incorrect?",
            existing,
        ),
    }
    if missing:
        tasks["new"] = (
            "Which requested statistic is missing? Check every field in lists that share an operation.",
            missing,
        )
    state += "\nProposed SQL:\n" + sql + "\nDisplayed positions:\n" + "\n".join(existing.values())
    votes = ask(client, state, tasks)
    picked = best(votes)
    if picked["action"] == "none":
        return
    if picked["action"] == "add":
        votes.update(
            ask(
                client,
                state + "\nInsert: " + missing[picked["new"]],
                {
                    "place": (
                        "Insert this expression at which position?",
                        {
                            **{i: "Immediately before " + label for i, label in existing.items()},
                            str(len(columns) + 1): "After the final column",
                        },
                    )
                },
            )
        )
    votes.pop("action")
    for choices, changes in alternatives(votes, limit=8):
        choice = picked | choices
        query = _edit(con, sql, node, existing, missing, choice)
        if query:
            yield query, {"projection": choice["action"], "changes": changes}


def proposals(client, schema, fields, request, question, leaders):
    """Use only the previous votes and parsed SQL. Read no rows or answer data."""
    if len(leaders) < 2 or len(question) > 1800:
        return {}
    text = _QUOTED.sub(" ", question.casefold())
    if not any(re.search(rf"\b(?:{p})\b", text) for p in _REDUCTIONS.values()):
        return {}
    ranked = sorted(leaders, key=leaders.get, reverse=True)
    options = {f"q{i}": s for i, s in enumerate(ranked[:7]) if len(s) <= 2900}
    if not options:
        return {}
    decision = ask(
        client,
        request,
        {
            "seed": (
                "Select the query whose data sources, filters, grouping and ordering are correct but which is missing a requested statistic or has an extra column. Ignore output width for this decision.",
                {"none": "No suitable starting query"} | options,
            )
        },
    )["seed"]
    seed = options.get(decision["choice"])
    if not seed:
        return {}
    names = {t.lower() for t in schema.tables}
    made, result = set(), {}
    with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as con:
        try:
            _check_sql(con, schema, seed, schema.tables, made, names)
            for sql, metadata in _repair(client, con, seed, fields, request, text):
                if sql in result:
                    continue
                try:
                    _check_sql(con, schema, sql, (), made, names)
                except (ValueError, duckdb.Error):
                    continue
                result[sql] = metadata
                if len(result) == 5:
                    break
        except (KeyError, ValueError, duckdb.Error):
            return {}
    return result
