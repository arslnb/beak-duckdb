"""Recombine independently reviewed clauses from the same question's bound plans."""

import json
from dataclasses import dataclass
from itertools import islice

import duckdb

from beak.query import validate_sql

from .choices import alternatives, ask, best
from .literals import limits
from .report import _sort


def _physical(source):
    if source.get("type") == "BASE_TABLE":
        return True
    return source.get("type") == "JOIN" and all(_physical(source[k]) for k in ("left", "right"))


def _render(con, node):
    # Only the local SQL parser produces nodes. Jev always votes on menu keys.
    tree = json.dumps({"error": False, "statements": [{"node": node}]})
    return con.execute("SELECT json_deserialize_sql(?)", [tree]).fetchone()[0]


def _parts(con, statement, tables):
    validate_sql(con, statement, tables)
    raw = con.execute(
        "SELECT json_serialize_sql(?, skip_null:=true, skip_empty:=true)", [statement]
    ).fetchone()[0]
    node = json.loads(raw)["statements"][0]["node"]
    if (
        node["type"] != "SELECT_NODE"
        or node.get("cte_map", {}).get("map")
        or not _physical(node["from_table"])
        or len(node["select_list"]) > 12
        or node.get("sample")
        or node.get("qualify")
        or node.get("window_expressions")
    ):
        return
    parts = {"source": {"from_table": node["from_table"]}, "project": {}}
    for key in ("select_list", "group_expressions", "group_sets", "aggregate_handling"):
        if key in node:
            parts["project"][key] = node[key]
    unique = [m for m in node.get("modifiers", ()) if m["type"] == "DISTINCT_MODIFIER"]
    if unique:
        parts["project"]["modifiers"] = unique
    for label, key in (("where", "where_clause"), ("having", "having")):
        if key in node:
            parts[label] = {key: node[key]}
    return parts


def _menu(con, statements, tables):
    # Do not split predicates at AND/OR or transplant aliases from CTEs.
    # Keep each projection together with its GROUP BY and DISTINCT semantics.
    skeleton = {
        "type": "SELECT_NODE",
        "cte_map": {},
        "aggregate_handling": "STANDARD_HANDLING",
        "select_list": [{"class": "STAR", "type": "STAR"}],
    }
    by_label = {k: {} for k in ("project", "source", "where", "having")}
    for sql in islice(statements, 72):
        try:
            parts = _parts(con, sql, tables)
            if not parts:
                continue
            for slot, fragment in parts.items():
                if len(by_label[slot]) >= 22:
                    continue
                label = _render(con, skeleton | fragment)
                if slot != "project":
                    label = label.removeprefix("SELECT * ")
                if len(label) <= 1400:
                    by_label[slot].setdefault(label, fragment)
        except (ValueError, KeyError, duckdb.Error):
            continue
    menu = {}
    for k, opts in by_label.items():
        menu[k] = {str(i): item for i, item in enumerate(opts.items())}
        if k in ("where", "having"):
            menu[k]["none"] = ("No such restriction", {})
    return menu


@dataclass(frozen=True)
class Assembled:
    root: str
    tree: tuple
    statement: str

    def sql(self):
        return self.statement


def candidates(client, schema, root, trees, request, question, shape, statements):
    """One bounded compositional retry before declining. Never read a result row."""
    if not trees or len(statements) < 2 or len(question) > 1800:
        return
    tables = {t.lower() for t in schema.tables}
    with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as con:
        menu = _menu(con, statements, tables)
        if not menu["project"] or not menu["source"]:
            return
        if sum(len(options) > 1 for options in menu.values()) < 2:
            return
        prompts = {
            "project": "Choose the complete final output in the right order, with the correct group keys. Consider only the displayed expressions.",
            "source": "Choose exactly the required join path and treatment of unmatched records. Avoid unnecessary joins.",
            "where": "Choose all and only the filters on input rows. Ignore filters on aggregates, which are applied separately.",
            "having": "Choose only the restrictions to apply to completed groups before sorting.",
        }
        tasks = {
            k: (prompts[k], {code: label for code, (label, _) in opts.items()})
            for k, opts in menu.items()
        }
        visible = {root, *(e.right for tree in trees for e in tree)}
        state = request + "\nSchema:\n" + schema.describe(visible)
        state += (
            "\nRebuild from independently chosen clauses. Prior complete queries were rejected."
        )
        votes = ask(client, state, tasks)
        selection = best(votes)
        projection, chosen = menu["project"][selection["project"]]
        width = len(chosen["select_list"])
        state += "\nProposed result: " + projection
        ns = limits(question)
        details = {
            "limit": (
                "Final result cap? Ignore filters and intermediate rankings.",
                {"no": "No limit", "one": "One row"} | {k: str(n) for k, n in ns.items() if n != 1},
            )
        }
        for i in range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1):
            details[f"s{i}"] = (
                f"Sort key #{i} for this result? Include tie breakers.",
                {"stop": "No more sorting"}
                | {
                    f"{j}{direction}": f"Column {j} {direction.upper()}"
                    for j in range(1, width + 1)
                    for direction in ("asc", "desc")
                },
            )
        votes.update(ask(client, state, details))
        for picked, changes in alternatives(votes, limit=36):
            node = {"type": "SELECT_NODE", "cte_map": {}}
            for k, options in menu.items():
                node.update(options[picked[k]][1])
            if len(node["select_list"]) != width:
                continue
            try:
                sql = _render(con, node)
            except duckdb.Error:
                continue
            if order := _sort(picked, width):
                sql += "\nORDER BY " + ", ".join(
                    f"{i} {'DESC' if desc else 'ASC'}" for i, desc in order
                )
            if cap := ns.get(picked["limit"], 1 if picked["limit"] == "one" else None):
                sql += f"\nLIMIT {cap}"
            tree = tuple(dict.fromkeys(e for t in trees for e in t))
            yield Assembled(root, tree, sql), {"recombined": changes}
