"""Offer explicitly requested division of a final statistic by a constant."""

import re
from itertools import islice

import duckdb

from .algebra import _check_sql, numeric
from .assemble import _render
from .literals import _QUOTED, _STOP, _numbers, division_target
from .projection import _node
from .schema import _words

_DIVISION = re.compile(r"\bdivid(?:e|ed|ing)\b|[/÷]")
_NEGATED = re.compile(r"\b(?:never|not|without|no|\w+n['’]t)\b")
_MEASURES = {
    "sum": r"totals?|sums?",
    "count": r"counts?|number of",
    "avg": r"averages?|means?|avg",
    "min": r"minimum|min",
    "max": r"maximum|max",
    "median": r"median",
}
_AGGREGATE = re.compile(r"\b(?:" + "|".join(f"(?P<{k}>{v})" for k, v in _MEASURES.items()) + r")\b")


def _request(question):
    text = _QUOTED.sub(" ", question.casefold())
    if len(text) > 3000 or not _DIVISION.search(text):
        return
    request = None
    for match, n in _numbers(text):
        # Never take an arbitrary constant from a threshold or a display cap.
        prefix = re.split(r"[.!?;\n]", text[: match.start()])[-1].strip()
        target = division_target(prefix)
        if target is None:
            continue
        if (
            request
            or _NEGATED.search(prefix)
            or match["percent"]
            or n <= 0
            or n == 1
            or not re.fullmatch(r"\d{1,24}(?:\.\d{1,12})?", format(n, "f"))
            or re.match(r"\s*(?:[-+*/÷×]|\band\s+\d|\bor\s+\d)", text[match.end() :])
        ):
            return
        # Multiple unrelated aggregates may occur earlier in the same sentence.
        # Only the nearest explicitly named statistic is a viable target.
        mentions = list(_AGGREGATE.finditer(target))
        if not mentions:
            return
        op = mentions[-1].lastgroup
        words = set(_words(_AGGREGATE.sub(" ", target))) - _STOP
        request = op, words, format(n, "f")
    return request


def _slot(node, columns, op, words):
    matches = []
    for i, (expr, (name, kind, *_)) in enumerate(zip(node["select_list"], columns, strict=True)):
        if expr.get("class") != "FUNCTION" or not numeric(kind):
            continue
        fn = expr.get("function_name")
        if fn != op and not (op == "count" and fn == "count_star"):
            continue
        if expr.get("alias") and (node.get("having") or node.get("qualify")):
            # Changing an alias used by a later predicate could filter different groups.
            continue
        inputs = [a["expression"] for a in expr.get("arguments", ())]
        if any(arg.get("function_name") == "/" for arg in inputs):
            continue
        labels = {name, *(s for arg in inputs for s in arg.get("column_names", ())[-1:])}
        matches.append((i, {w for label in labels for w in _words(label)}))
    named = [i for i, labels in matches if labels & words]
    if len(named) == 1:
        return named[0]
    if len(matches) == 1 and not any(words.intersection(_words(name)) for name, *_ in columns):
        return matches[0][0]


def _scaled(con, node, i, divisor):
    # Use the parser to construct arithmetic, retaining the original aggregate
    # (including FILTER and DISTINCT), all subqueries, and the visible alias.
    projection = list(node["select_list"])
    statistic = projection[i].copy()
    division = _node(con, "SELECT 0 / " + divisor)["select_list"][0]
    if alias := statistic.pop("alias", None):
        division["alias"] = alias
    division["arguments"][0]["expression"] = statistic
    projection[i] = division
    return _render(con, node | {"select_list": projection})


def alternatives(schema, question, batch, limit=4):
    """Only add alternatives for the regular intent verifier to accept or decline."""
    if not batch or limit <= 0 or not (request := _request(question)):
        return {}
    op, words, divisor = request
    names = {name.lower() for name in schema.tables}
    made, result = set(), {}
    with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as con:
        for sql, detail in islice(batch.items(), 12):
            try:
                _check_sql(con, schema, sql, schema.tables, made, names)
                node = _node(con, sql)
                if node["type"] != "SELECT_NODE":
                    continue
                columns = con.execute("DESCRIBE " + sql).fetchall()
                if not 1 <= len(columns) == len(node["select_list"]) <= 32:
                    continue
                i = _slot(node, columns, op, words)
                if i is None:
                    continue
                candidate = _scaled(con, node, i, divisor)
                if candidate in batch:
                    continue
                _check_sql(con, schema, candidate, (), made, names)
                result[candidate] = {**detail, "divide": {"column": i + 1, "by": divisor}}
                if len(result) >= min(limit, 8):
                    break
            except (KeyError, ValueError, duckdb.Error):
                continue
    return result
