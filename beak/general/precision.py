"""Optional final presentation precision for already bound report candidates."""

import json
import re
from itertools import islice

import duckdb

from .algebra import _check_sql, ident
from .literals import _QUOTED, _SMALL
from .schema import _words

_DIGITS = {word: i for i, word in enumerate(_SMALL[:11])} | {str(i): i for i in range(11)}
_NEAREST = {"whole number": 0, "integer": 0, "tenth": 1, "cent": 2, "hundredth": 2, "thousandth": 3}
_PRECISION = re.compile(
    rf"(?<![\w.+-])(?P<n>{'|'.join(_DIGITS)})[ -]*(?:decimals?(?: places?| digits?)?|d\.?p\.?|digits? after the decimal)\b"
    rf"|\bnearest (?P<unit>{'|'.join(_NEAREST)})\b"
)
_ROUND = re.compile(r"\bround(?:ed|ing)?\b")
_NEGATIVE = re.compile(r"\b(?:never|not(?: be)?|no|without|don['’]t)\s*$")
_ALL = re.compile(r"\b(?:all|each|both|every)\b")
_FAMILIES = {
    "mean": r"averages?|means?|avg",
    "rate": r"ratios?|rates?|percent(?:age)?s?|shares?|fractions?|proportions?|growth",
    "total": r"totals?|sums?|cumulative",
    "stat": r"medians?|percentiles?|quantiles?|standard deviations?|stddev|variances?",
}
_KEY = re.compile(r"(?:^|_)(?:id|key|code|rank|position|index|year|month|day|count|[gk]\d+)$")
_FRACTIONAL = re.compile(r"FLOAT|REAL|DOUBLE|DECIMAL\(\d+,[1-9]\d*\)")
_SORT_KEY = r"[1-9]\d*(?:\s+(?:ASC|DESC))?(?:\s+NULLS\s+(?:FIRST|LAST))?"
_TAIL = re.compile(
    rf"(?P<order>\s+ORDER\s+BY\s+(?P<keys>{_SORT_KEY}(?:,\s*{_SORT_KEY})*))?"
    r"(?P<limit>\s+LIMIT\s+\d+)?\s*;?\s*\Z",
    re.IGNORECASE,
)


def _requests(question):
    text = _QUOTED.sub(" ", question.casefold())
    if not _PRECISION.search(text):
        return
    excluded = {
        group
        for group, names in _FAMILIES.items()
        if re.search(
            rf"\b(?:except|excluding|apart from|not(?: round)?|unrounded|never round|leave|keep) "
            rf"(?:the )?(?:{names})\b",
            text,
        )
    }
    start = 0
    for match in _PRECISION.finditer(text):
        phrase = re.split(r"[;.!?\n]", text[start : match.start()])[-1].strip()
        start = match.end()
        markers = list(_ROUND.finditer(phrase))
        if markers:
            marker = markers[-1]
            if _NEGATIVE.search(phrase[: marker.start()]):
                continue
            target = phrase[marker.end() :].strip()
            if target in {"", "to", "off to"}:
                prefix = phrase[: marker.start()].strip()
                target = (
                    prefix
                    if prefix.endswith(" both")
                    else re.split(r",|\band\b", prefix)[-1].strip()
                )
        else:
            target = re.split(r",|\band\b", phrase)[-1].strip()
        digits = _DIGITS[match["n"]] if match["n"] else _NEAREST[match["unit"]]
        yield target, digits, excluded


def _family(expr):
    # DuckDB reports conditional metrics as ordinary aggregates with a filter.
    # A ratio takes precedence over the sums or counts inside its arguments.
    if expr.get("class") == "CAST":
        return _family(expr["child"])
    if expr.get("type") == "OPERATOR_COALESCE" and expr.get("children"):
        return _family(expr["children"][0])
    fn = expr.get("function_name", "")
    if fn in {"round", "count", "count_star", "rank", "row_number", "dense_rank"}:
        return "skip"
    if fn == "avg":
        return "mean"
    if fn == "sum":
        return "total"
    if fn == "/":
        return "rate"
    if fn.startswith(("stddev", "var_", "quantile", "median")):
        return "stat"
    return "value"


def _eligible(node, columns):
    positions, grouped = set(), set()
    for key in node.get("group_expressions", ()):
        if key.get("column_names"):
            grouped.add(key["column_names"][-1].casefold())
        elif key.get("literal", {}).get("kind") == "INTEGER":
            positions.add(int(key["literal"]["text"]))
    for i, (expr, (name, kind, *_)) in enumerate(zip(node["select_list"], columns, strict=True), 1):
        if i in positions or not _FRACTIONAL.fullmatch(kind) or name.casefold() in grouped:
            continue
        words = set(_words(name))
        if expr.get("column_names"):
            field = expr["column_names"][-1]
            if field.casefold() in grouped or any(
                _KEY.search("_".join(_words(s))) for s in (name, field)
            ):
                continue
        family = _family(expr)
        if family == "value" and expr.get("column_names"):
            for group, terms in _FAMILIES.items():
                if any(re.fullmatch(terms, w) for w in words):
                    family = group
                    break
        if family != "skip":
            yield i, family, words


def _targets(requests, columns, output_words):
    wanted = {}
    for target, digits, excluded in requests:
        families = {
            f
            for f, words in _FAMILIES.items()
            if f not in excluded and re.search(rf"\b(?:{words})\b", target)
        }
        allowed = [c for c in columns if c[1] not in excluded]
        matching = [col for col in allowed if col[1] in families]
        # A derived table can hide its source aggregate behind a column reference.
        if not matching:
            if families:
                matching = [c for c in allowed if c[1] == "value"]
            elif _ALL.search(target):
                matching = allowed
            else:
                matching = [c for c in allowed if c[1] != "total"] or allowed
        words = set(_words(target)) - {"to", "the", "of", "in", "and"}
        words = {w for w in words if not any(re.fullmatch(t, w) for t in _FAMILIES.values())}
        named = [c for c in matching if words & c[2]]
        if not named and words & output_words:
            # An explicitly named key or an already rounded value cannot be
            # replaced by an arbitrary other measure of the same kind.
            continue
        for i, _, _ in named or matching:
            if i in wanted and wanted[i] != digits:
                return
            wanted[i] = digits
    if wanted:
        yield wanted
        # Short generic phrasing can refer to one of several derived statistics.
        if len(requests) == 1 and not _ALL.search(requests[0][0]) and 1 < len(wanted) <= 4:
            for i, digits in wanted.items():
                yield {i: digits}


def _wrap(sql, node, columns, digits):
    # Strip only compiler-generated terminal clauses. Reject any other sort form
    # rather than inheriting the unspecified order of a nested SELECT.
    tail = _TAIL.search(sql)
    modifiers = {m["type"] for m in node.get("modifiers", ())}
    if modifiers - {"ORDER_MODIFIER", "LIMIT_MODIFIER", "DISTINCT_MODIFIER"}:
        return None
    if bool(tail["order"]) != ("ORDER_MODIFIER" in modifiers):
        return None
    if bool(tail["limit"]) != ("LIMIT_MODIFIER" in modifiers):
        return None
    names, expressions = [], []
    for i, (label, *_) in enumerate(columns, 1):
        names.append(f"c{i}")
        ref = f"result.c{i}"
        value = f"round({ref}, {digits[i]})" if i in digits else ref
        expressions.append(f"{value} AS {ident(label)}")
    body = sql[: tail.start()]
    result = f"SELECT {', '.join(expressions)}\nFROM (\n{body}\n) AS result({', '.join(names)})"
    if tail["order"]:
        # Rank by the original values so rounding ties cannot alter the top N.
        keys = [f"result.c{k.strip()}" for k in tail["keys"].split(",")]
        result += "\nORDER BY " + ", ".join(keys)
    return result + (tail["limit"] or "")


def alternatives(schema, question, batch, limit=4):
    """Return only additional candidates. Describe and validate on empty local tables."""
    if not batch or limit <= 0:
        return {}
    requests = list(islice(_requests(question), 5))
    if not 1 <= len(requests) <= 4:
        return {}
    names = {name.lower() for name in schema.tables}
    made, result = set(), {}
    with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as con:
        for sql, detail in islice(batch.items(), 12):
            try:
                _check_sql(con, schema, sql, schema.tables, made, names)
                raw = con.execute(
                    "SELECT json_serialize_sql(?, skip_null := true, skip_empty := true)", [sql]
                ).fetchone()[0]
                node = json.loads(raw)["statements"][0]["node"]
                if node["type"] != "SELECT_NODE":
                    continue
                columns = con.execute("DESCRIBE " + sql).fetchall()
                if len(columns) != len(node.get("select_list", ())) or len(columns) > 32:
                    continue
                eligible = list(_eligible(node, columns))
                output_words = {w for name, *_ in columns for w in _words(name)}
                for digits in _targets(requests, eligible, output_words):
                    proposal = _wrap(sql, node, columns, digits)
                    if not proposal or proposal in batch:
                        continue
                    _check_sql(con, schema, proposal, (), made, names)
                    result[proposal] = {**detail, "precision": digits}
                    if len(result) >= min(limit, 8):
                        return result
            except (KeyError, ValueError, duckdb.Error):
                continue
    return result
