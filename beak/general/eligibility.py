"""Redistribute bound restrictions across rows, matches, measures and whole groups."""

import re
from collections import defaultdict
from copy import deepcopy
from itertools import islice

import duckdb

from beak.query import _objects, validate_sql

from .algebra import AGGREGATES, _check_sql, numeric
from .assemble import _physical, _render
from .bundles import _intervals
from .choices import alternatives, ask, best
from .literals import _QUOTED
from .projection import _node
from .report_filters import category_lists

_TRIGGER = re.compile(
    r"\b(?:either|or|both|any of|none of|other|otherwise|with(?:out)? matching|"
    r"at least one|combinations?|alternatives?|even if|whether|only those|when|if)\b",
    re.IGNORECASE,
)
_NEGATIVE = re.compile(r"\b(?:other|remaining|otherwise|rest|except|neither)\b", re.IGNORECASE)


def _parts(expr):
    # DuckDB parses BETWEEN, IN and comparisons as indivisible expressions.
    if expr["class"] == "CONJUNCTION":
        for child in expr["children"]:
            yield from _parts(child)
    else:
        yield expr


def _inputs(node):
    return {
        t.get("alias") or t["table_name"]: t["table_name"]
        for t, _ in _objects(node["from_table"])
        if t.get("type") == "BASE_TABLE"
    }


def _parse(con, sql, names):
    validate_sql(con, sql, names)
    node = _node(con, sql)
    if (
        node.get("type") != "SELECT_NODE"
        or not _physical(node.get("from_table", {}))
        or node.get("cte_map", {}).get("map")
        or node.get("qualify")
        or node.get("sample")
        or any(t.get("class") in ("SUBQUERY", "WINDOW") for t, _ in _objects(node))
    ):
        return
    original = _render(con, node)
    predicates = []
    if where := node.pop("where_clause", None):
        predicates.extend(_parts(where))
    for expr in node["select_list"]:
        if expr.get("function_name") in AGGREGATES | {"count_star"} and (
            cond := expr.pop("filter", None)
        ):
            predicates.extend(_parts(cond))
    return original, node, predicates


def _seeds(con, names, leaders, reviewed):
    # Keep the grouping, ordering and ON clauses intact. Render a short menu
    # of distinct query shapes, independent of how many filter variants lost.
    seeds, sources, seen = {}, [], set()
    ordered = dict.fromkeys(sorted(leaders, key=leaders.get, reverse=True))
    ordered.update(dict.fromkeys(reviewed))
    for sql in islice(ordered, 80):
        if len(sql) > 7500:
            continue
        try:
            parts = _parse(con, sql, names)
            if not parts:
                continue
            original, node, tests = parts
            seen.add(original)
            sources.append((_inputs(node), tests))
            label = _render(con, node)
            if len(seeds) < 7 and len(label) <= 3100:
                seeds.setdefault(label, node)
        except (ValueError, duckdb.Error, KeyError):
            continue
    return seeds, sources, seen


def _supplements(fields, used, question):
    # Reuse existing typed field bindings and explicit lists/ranges only.
    intervals = list(islice(_intervals(question.casefold()), 9))
    quoted = {m[m.lastindex] for m in _QUOTED.finditer(question)}
    lists = [
        g
        for g in category_lists(question)
        if len(g.names) > 1 and all(v.isupper() or v in quoted for v in g.names)
    ]
    for field in fields.values():
        if (field.table, field.column) not in used:
            continue
        if field.kind == "VARCHAR":
            for group in lists[:6]:
                yield group.predicate(field, "where")[1]
        elif numeric(field.kind) and 2 <= len(intervals) <= 8:
            for interval in intervals:
                yield f"{field.sql} {interval}"


def _menu(con, seed, sources, fields, question):
    base = _node(con, "SELECT 1")
    inputs = _inputs(seed)
    options, used = {}, set()
    for aliases, tests in sources:
        for test in tests:
            refs = [tuple(t["column_names"]) for t, _ in _objects(test) if "column_names" in t]
            if not refs or any(
                len(r) != 2 or r[0] not in inputs or inputs[r[0]] != aliases.get(r[0]) for r in refs
            ):
                continue
            label = _render(con, base | {"where_clause": test}).removeprefix("SELECT 1 WHERE ")
            if len(label) <= 400:
                options.setdefault(label, test)
                used.update(refs)
            if len(options) >= 64:
                return options
    for sql in islice(_supplements(fields, used, question), 30):
        test = _node(con, "SELECT 1 WHERE " + sql)["where_clause"]
        label = _render(con, base | {"where_clause": test}).removeprefix("SELECT 1 WHERE ")
        options.setdefault(label, test)
        if len(options) >= 64:
            break
    return options


def _combine(op, atoms):
    if len(atoms) == 1:
        return atoms[0]
    return {"class": "CONJUNCTION", "type": "CONJUNCTION_" + op, "children": atoms}


def _clause(parts):
    """Each independent family is an OR of branches. All families must hold."""
    required, groups = [], defaultdict(lambda: defaultdict(list))
    for test, slot in parts:
        if slot == "all":
            required.append(test)
        else:
            groups[slot[0]][slot[1]].append(test)
    for group in groups.values():
        if len(group) < 2:
            return None
        required.append(_combine("OR", [_combine("AND", terms) for terms in group.values()]))
    return _combine("AND", required)


def _joins(node):
    return {
        "on" + str(i): join
        for i, join in enumerate(
            (
                j
                for j, _ in _objects(node["from_table"])
                if j.get("join_type") == "LEFT"
                and j.get("condition")
                and j["right"]["type"] == "BASE_TABLE"
            ),
            1,
        )
    }


def _apply(con, seed, clauses, complements):
    node = deepcopy(seed)
    joins = _joins(node)
    for scope, expr in clauses.items():
        if scope == "where":
            node["where_clause"] = expr
        elif scope in joins:
            # The complete OR expression must be under the original join keys.
            join = joins[scope]
            join["condition"] = _combine("AND", [join["condition"], expr])
        elif scope in ("some", "also", "absent"):
            op = "= 0" if scope == "absent" else "> 0"
            check = _node(con, "SELECT 1 HAVING count(*) FILTER (WHERE true) " + op)["having"]
            check["left"]["filter"] = expr
            node["having"] = (
                _combine("AND", [node["having"], check]) if node.get("having") else check
            )
        else:
            node["select_list"][int(scope[1:]) - 1]["filter"] = expr
    for key, original in complements.items():
        if original != "all":
            node["select_list"][int(key[1:]) - 1]["filter"] = {
                "class": "OPERATOR",
                "type": "OPERATOR_NOT",
                "children": [clauses[original]],
            }
    return _render(con, node)


def _variants(client, con, state, question, seed, menu):
    metrics = {
        f"m{i}": f"Only aggregate at output #{i}"
        for i, expr in enumerate(seed["select_list"], 1)
        if expr.get("function_name") in AGGREGATES | {"count_star"}
    }
    scopes = {"skip": "Wrong, redundant or unnecessary", "where": "All input rows"}
    if seed.get("group_expressions"):
        scopes.update(
            some="Group must have a match for this first condition, measure all rows",
            absent="Group must have no matches, measure all rows",
        )
        if re.search(r"\b(?:both|also|as well as|separate)\b", question, re.IGNORECASE):
            scopes["also"] = "A second required match in this group, possibly on a different row"
    for key, join in _joins(seed).items():
        target = join["right"].get("alias") or join["right"]["table_name"]
        scopes[key] = f"Only matches to {target}, retaining unmatched left rows"
    scopes.update(metrics)
    tasks = {
        f"p{i}": (f"Where is this exact condition needed? {sql}", scopes)
        for i, sql in enumerate(menu)
    }
    state += "\nChoose restrictions including alternatives. Prefer one complete list to its separate values."
    available = "\n".join(f"{key}: {label}" for key, label in zip(tasks, menu))
    context = state + "\nCandidate tests:\n" + available if len(available) <= 6000 else state
    selected = best(ask(client, context, tasks))
    active = defaultdict(list)
    for key, (label, test) in zip(tasks, menu.items()):
        if selected[key] != "skip":
            active[selected[key]].append((key, label, test))
    if not active or sum(map(len, active.values())) > 28:
        return
    layout = {"all": "Mandatory for this scope, outside any alternatives"}
    layout.update(
        {f"{group}{i}": f"Family {group}, alternative {i}" for group in "ABC" for i in range(1, 5)}
    )
    state += (
        "\nAll selected conditions in a branch must hold together. Alternatives in one family "
        "are OR. Independent families are AND. Number families A, B, C and alternatives "
        "1, 2, 3, 4 in order of first mention, separately per scope."
    )
    tasks = {}
    for scope, items in active.items():
        state += f"\n{scopes[scope]}: " + "; ".join(f"{k}: {label}" for k, label, _ in items)
        if len(items) > 1:
            for key, label, _ in items:
                tasks[key] = (f"Logical placement of {key} ({label}) in this scope?", layout)
    restricted = {k: v for k, v in metrics.items() if k in active}
    if restricted and _NEGATIVE.search(question):
        for key, label in metrics.items():
            if key in active:
                continue
            tasks[key] = (
                f"Should {label} count the opposite cases?",
                {"all": "No, leave unfiltered"}
                | {k: "NOT the condition of " + v for k, v in restricted.items()},
            )
    votes = ask(client, state, tasks)
    for choice, _ in alternatives(votes, limit=16):
        clauses = {
            scope: _clause([(test, choice.get(k, "all")) for k, _, test in items])
            for scope, items in active.items()
        }
        if None in clauses.values():
            continue
        complements = {k: v for k, v in choice.items() if k in metrics}
        try:
            sql = _apply(con, seed, clauses, complements)
        except duckdb.Error:
            continue
        yield (
            sql,
            {
                "eligibility": {k: v for k, v in selected.items() if v != "skip"},
                "layout": choice,
            },
        )


def proposals(client, schema, fields, request, question, leaders, reviewed):
    """Rebuild filters from prior bound candidates. Verify every proposal independently."""
    if not leaders or len(question) > 1800 or not _TRIGGER.search(_QUOTED.sub(" ", question)):
        return {}
    names = {t.lower() for t in schema.tables}
    with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as con:
        seeds, sources, seen = _seeds(con, names, leaders, reviewed)
        if not seeds or not any(tests for _, tests in sources):
            return {}
        choices = {f"q{i}": label for i, label in enumerate(seeds)}
        vote = ask(
            client,
            request,
            {
                "eligibility_seed": (
                    (
                        "Which query has the correct projection, grouping, joins and ordering? "
                        "Row restrictions and aggregate filters will be rebuilt separately."
                    ),
                    {"none": "No appropriate structure"} | choices,
                )
            },
        )
        label = choices.get(vote["eligibility_seed"]["choice"])
        if not label:
            return {}
        seed = seeds[label]
        try:
            menu = _menu(con, seed, sources, fields, question)
        except (ValueError, duckdb.Error):
            return {}
        if not menu:
            return {}
        made, result = set(), {}
        state = request + "\nQuery without row or measure restrictions:\n" + label
        for sql, detail in _variants(client, con, state, question, seed, menu):
            if sql in seen or sql in result:
                continue
            try:
                _check_sql(con, schema, sql, schema.tables, made, names)
            except (ValueError, duckdb.Error):
                continue
            result[sql] = detail
            if len(result) == 5:
                break
        return result
