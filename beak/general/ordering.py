"""Repair explicitly requested outer sort keys without exposing extra result columns."""

import re
from dataclasses import dataclass

import duckdb

from beak.query import validate_sql

from .algebra import _check_sql, ident
from .assemble import _render
from .choices import alternatives, ask, best
from .literals import _QUOTED
from .projection import _node
from .schema import _words

_SORT = re.compile(r"\b(?:sort|order)(?:ed|ing)?\s+(?:the (?:rows|results) )?by\s+", re.IGNORECASE)
_TIE = re.compile(
    r"\b(?:break(?:ing)? ties|ties (?:broken )?|tie[- ]?break(?:er|ers)?)\s*(?:by|with|on)\s+",
    re.IGNORECASE,
)
_END = re.compile(r"[.;?!]|\b(?:limit|take|return|show|keep|fetch)\s+\d+", re.IGNORECASE)
_NULLS = re.compile(r"\bnulls?\s+(first|last)\b", re.IGNORECASE)
_DIRECTION = re.compile(r"\b(asc|desc)(?:ending)?\b", re.IGNORECASE)
_STOP = {"by", "the", "then", "with", "in", "order", "ascending", "descending", "asc", "desc"}


def _terms(question):
    """Treat an explicit tie-break clause as an addition to an existing order."""
    text = _QUOTED.sub(" ", question)
    ties = list(_TIE.finditer(text))
    matches = ties or list(_SORT.finditer(text))
    if not matches:
        return
    clause = _END.split(text[matches[-1].end() :], 1)[0]
    terms = []
    for part in re.split(r",|\b(?:then|and|followed by)\b", clause, flags=re.IGNORECASE):
        part = part.strip()
        if set(_words(_NULLS.sub("", part))) - _STOP:
            terms.append(part)
    if not (1 if ties else 2) <= len(terms) <= 16:
        return
    nulls = {m[1].upper() for m in _NULLS.finditer(clause)}
    return bool(ties), terms, next(iter(nulls)) if len(nulls) == 1 else None


def _aliases(source):
    """Enumerate only relations visible to the outer ORDER BY, excluding semi joins' RHS."""
    if source["type"] == "JOIN":
        yield from _aliases(source["left"])
        if source["join_type"] not in ("SEMI", "ANTI"):
            yield from _aliases(source["right"])
    elif source["type"] in ("BASE_TABLE", "SUBQUERY"):
        name = source.get("alias") or source.get("table_name")
        if name:
            yield name


def _hidden(con, node, existing):
    """Ask the empty catalog for the actual names, including renamed CTE columns."""
    used = {
        tuple(c.casefold() for c in expr["column_names"])
        for expr in [*node["select_list"], *(item["expression"] for item in existing)]
        if expr.get("class") == "COLUMN_REF"
    }
    for alias in _aliases(node["from_table"]):
        probe = _node(con, "SELECT " + ident(alias) + ".*")
        probe["cte_map"] = node.get("cte_map", {})
        probe["from_table"] = node["from_table"]
        for row in con.execute("DESCRIBE " + _render(con, probe)).fetchall():
            column = row[0]
            key = column.casefold()
            if (alias.casefold(), key) in used or (key,) in used:
                continue
            yield alias, column


def _tokens(name):
    return {
        "id" if word in {"ids", "id", "pk", "sk", "key", "keys", "identifier"} else word
        for word in _words(name)
        if word not in _STOP
    }


def _matches(term, column):
    # A field merely present in the selected schema is insufficient evidence.
    wanted = _tokens(_NULLS.sub("", term))
    words = _tokens(column)
    if "id" in wanted:
        if "id" not in words:
            return False
        # A table's name alone does not make all its foreign keys interchangeable.
        return wanted == {"id"} or words == {"id"} or bool((wanted - {"id"}) & words)
    return "id" not in words and bool(wanted & words)


@dataclass(frozen=True)
class _Seed:
    node: dict
    order: tuple
    body: str


def _seed(con, names, sql):
    validate_sql(con, sql, names)
    node = _node(con, sql)
    if (
        node["type"] != "SELECT_NODE"
        or not node.get("from_table")
        or len(node["select_list"]) > 32
        or any(e.get("class") == "STAR" for e in node["select_list"])
    ):
        return
    order = ()
    keep = []
    for mod in node.get("modifiers", ()):
        if mod["type"] == "ORDER_MODIFIER":
            order = tuple(mod["orders"])
        elif mod["type"] == "LIMIT_MODIFIER":
            keep.append(mod)
        else:
            # Sorting by a hidden key after DISTINCT can choose an arbitrary representative.
            return
    base = node | {"modifiers": keep}
    return _Seed(base, order, _render(con, base))


def _seeds(con, names, leaders, reviewed, append):
    # A late staged report may have little total support when its ordering is incomplete.
    late = list(reviewed)[-16:]
    ranked = sorted(leaders, key=leaders.get, reverse=True)[:12]
    seen, pool = set(), {}
    for sql in dict.fromkeys([*ranked, *reversed(late)]):
        if len(sql) > 5400:
            continue
        try:
            seed = _seed(con, names, sql)
        except (KeyError, ValueError, duckdb.Error):
            continue
        if not seed or (append and not seed.order) or seed.body in seen:
            continue
        seen.add(seed.body)
        pool[sql] = seed
    ranked = sorted(pool, key=lambda sql: (sql not in leaders, -leaders.get(sql, 0)))
    staged = [sql for sql in pool if pool[sql].node.get("cte_map", {}).get("map")]
    chosen = list(dict.fromkeys([*staged[:3], *ranked]))[:6]
    return {f"q{i}": sql for i, sql in enumerate(chosen)}, pool


def _keys(con, seed, terms, append):
    node = seed.node
    visible = {}
    existing = seed.order if append else ()
    used = {e["expression"].get("literal", {}).get("text") for e in existing}
    for i, expr in enumerate(node["select_list"], 1):
        if str(i) in used:
            continue
        name = _render(con, _node(con, "SELECT 1") | {"select_list": [expr]})
        visible[f"p{i}"] = f"Output {i}: {name.removeprefix('SELECT ')}"
    hidden = list(_hidden(con, node, existing))
    keys = {k: k[1:] for k in visible}
    tasks = {}
    for i, term in enumerate(terms, 1):
        options = {"skip": "Not a requested field or no exact match"}
        if not append or len(terms) > 1:
            options.update(visible)
        for j, (alias, column) in enumerate(hidden):
            if _matches(term, column):
                key = f"h{j}"
                keys[key] = ident(alias) + "." + ident(column)
                options[key] = "Non-displayed field " + keys[key]
        tasks[f"key{i}"] = (
            (
                f"Which exact column is meant by sort key {i}, «{term}»? "
                "Use a displayed position if it already names this field. "
                "Never infer extra ordering from join keys or stable pagination."
            ),
            options,
        )
    if len(keys) > len(visible):
        return tasks, keys


def _ordered(con, seed, terms, append, nulls, keys, chosen):
    order = list(seed.order) if append else []
    common = {entry["null_order"] for entry in seed.order}
    inherited = next(iter(common)) if len(common) == 1 else "ORDER_DEFAULT"
    for i, term in enumerate(terms, 1):
        expr = keys[chosen[f"key{i}"]]
        new = _node(con, "SELECT 1 ORDER BY " + expr)["modifiers"][0]["orders"][0]
        original = seed.order[i - 1] if not append and i <= len(seed.order) else {}
        if original.get("expression", {}).get("literal", {}).get("text") != expr:
            original = {}
        if direction := _DIRECTION.search(term):
            new["type"] = direction[1].upper() + "ENDING"
        else:
            new["type"] = original.get("type", "ASCENDING")
        local = _NULLS.search(term)
        placement = local[1].upper() if local else nulls
        new["null_order"] = (
            "NULLS " + placement if placement else original.get("null_order", inherited)
        )
        order.append(new)
    mods = [{"type": "ORDER_MODIFIER", "orders": order}, *seed.node["modifiers"]]
    return _render(con, seed.node | {"modifiers": mods})


def _ordering(con, seed):
    """Ignore SQL formatting and the optional ASC keyword when de-duplicating."""
    select = _node(con, "SELECT 1")
    return [
        (
            _render(con, select | {"select_list": [term["expression"]]}),
            term["type"] == "DESCENDING",
            term["null_order"],
        )
        for term in seed.order
    ]


def proposals(client, schema, request, question, leaders, reviewed):
    """Repair only the outer ORDER BY, then rebind every proposal on empty tables."""
    if not leaders or len(question) > 1800 or not (spec := _terms(question)):
        return {}
    append, terms, nulls = spec
    names = {t.lower() for t in schema.tables}
    with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as con:
        labels, pool = _seeds(con, names, leaders, reviewed, append)
        if not labels:
            return {}
        task = (
            (
                "Which query is correct except for a missing, explicitly requested sort key "
                "that is NOT in the displayed columns? Require correct filters, grain, output "
                "columns and limit. Choose none for an ordinary projected sort."
            ),
            {"none": "No matching report"} | labels,
        )
        selected = ask(client, request, {"report": task})["report"]["choice"]
        if selected not in labels:
            return {}
        sql = labels[selected]
        seed = pool[sql]
        made = set()
        try:
            _check_sql(con, schema, sql, schema.tables, made, names)
            options = _keys(con, seed, terms, append)
        except (KeyError, ValueError, duckdb.Error):
            return {}
        if not options:
            return {}
        tasks, keys = options
        votes = ask(client, request + "\nCandidate report:\n" + sql, tasks)
        top = best(votes)
        if "skip" in top.values() or not any(k.startswith("h") for k in top.values()):
            return {}
        result = {}
        for chosen, changes in alternatives(votes, limit=8):
            if "skip" in chosen.values() or len(set(chosen.values())) != len(terms):
                continue
            if any(not v.startswith("h") or not top[k].startswith("h") for k, v in changes.items()):
                continue
            try:
                candidate = _ordered(con, seed, terms, append, nulls, keys, chosen)
                if candidate in result or candidate in reviewed:
                    continue
                rebuilt = _seed(con, names, candidate)
                if (
                    not rebuilt
                    or rebuilt.body != seed.body
                    or _ordering(con, seed) == _ordering(con, rebuilt)
                ):
                    continue
                _check_sql(con, schema, candidate, schema.tables, made, names)
            except (KeyError, ValueError, duckdb.Error):
                continue
            result[candidate] = {"ordering": [keys[k] for k in chosen.values()]}
        return result
