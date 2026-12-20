"""Offer an uncapped reading when a label or filter list supplied the row count."""

import re
from itertools import islice

import duckdb

from beak.periods import _PERIOD

from .literals import _QUOTED, _numbers

# A comma needs following whitespace, to avoid splitting thousands separators.
_ITEM = r"(?<![\w.+-])\d{1,7}(?![\w%]|\.\d|,\d)"
_LIST = re.compile(
    rf"{_ITEM}(?:(?:,\s+(?:(?:and|or|nor)\s+)?|\s+(?:or|nor)\s+){_ITEM})+"
    rf"(?:\s+and\s+{_ITEM})?",
    re.IGNORECASE,
)
_CODE = re.compile(r"\b(?:[A-Za-z]\w*#|[A-Z]+-)(\d{1,7})\b|\b(\d{1,7})[-#][A-Z][A-Z0-9_]*\b")
_SUBSTRING = re.compile(
    r"\b(?:first|last) \w+(?: \w+){0,2} (?:digits?|letters?|characters?)\b", re.IGNORECASE
)
_RANK = re.compile(
    r"\b(?:top|bottom|first|last|highest|lowest|largest|smallest|greatest|best|worst|"
    r"fewest|most|least|latest|earliest|newest|oldest|maximum|minimum|winners?|ties|tied|"
    r"rank\w*|limit\w*|up to|no more than|at most|offset|page)\b",
    re.IGNORECASE,
)
_TAIL = re.compile(r"\s+LIMIT\s+([1-9]\d{0,6})\s*\Z", re.IGNORECASE)


def _filter_numbers(question):
    text = _QUOTED.sub(" ", question)
    if _RANK.search(_SUBSTRING.sub(" ", text)):
        return set()
    # Month-name dates can contain a comma-separated day and year.
    text = _PERIOD.sub(";", text)
    values = {int(m[m.lastindex]) for m in _CODE.finditer(text)}
    text = _CODE.sub(" ", text)
    for group in _LIST.finditer(text):
        values.update(map(int, re.findall(r"\d+", group[0])))
    # Leave a count alone if the same number occurs independently, even in words.
    values.difference_update(n for _, n in _numbers(_LIST.sub(" ", text)))
    return values


def alternatives(question, batch):
    """Return up to two extra candidates. Keep every original available for verification."""
    result = {}
    if not batch or not (numbers := _filter_numbers(question)):
        return result
    for sql, detail in islice(batch.items(), 12):
        tail = _TAIL.search(sql)
        if not tail or int(tail[1]) not in numbers:
            continue
        # Only remove a terminal pair of SQL tokens, never a comment or nested limit.
        tokens = duckdb.tokenize(sql)
        if (
            len(tokens) < 3
            or tokens[-2][1] != duckdb.token_type.keyword
            or tokens[-1][1] != duckdb.token_type.numeric_const
        ):
            continue
        body = sql[: tail.start()]
        if body not in batch:
            result[body] = {**detail, "uncapped": int(tail[1])}
            if len(result) == 2:
                break
    return result
