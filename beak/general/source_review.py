"""Resolve a tentative source only when the event, time and quantity agree."""

import json
import re

from beak.periods import _PERIOD

from .algebra import numeric, temporal
from .choices import ask
from .literals import _BOUND, _QUOTED, _STOP, thresholds
from .schema import _columns, _entity, _words

_METRIC = re.compile(
    r"\b(?:counts?|how many|number|sums?|totals?|averages?|means?|median|maximum|minimum|max|min|distinct)\b"
)
_TIME = re.compile(
    r"\b(?:dates?|daily|weekly|monthly|quarterly|yearly|annually|days?|weeks?|months?|quarters?|years?)\b"
)
_GENERIC = _STOP | set(
    """data dataset entry entries record records event events activity activities items item
    rows row figures figure measurement measurements metric metrics amount amounts quantity
    quantities value values time times compare change breakdown consider look represented
    sorted sort groups descending ascending highest lowest breaking ties period periods
    same each their respective across both qualifying units measure measures break there
    direction totalled grouped include shown results result minus plus difference""".split()
)


def _signatures(schema):
    """Only native, non-key scalar fields. No samples, indexed terms, or inferred meanings."""
    dates, quantities = {}, {}
    for table, cols in schema.tables.items():
        key_columns = {name for key in schema.unique_keys.get(table, ()) for name in key} | {
            name for edge in schema.edges if edge.left == table for name, _ in edge.pairs
        }
        for col in _columns(table, cols):
            kind = cols[col.name]
            if temporal(kind):
                dates[table, col.name] = f"{table}.{col.name}"
            elif numeric(kind) and not col.marker and col.name not in key_columns:
                quantities[table, col.name] = f"{table}.{col.name}"
    return dates, quantities


def _clues(schema, text, facts):
    # Source words must be independent of ranking, time and measured fields.
    # In particular a shared grouping dimension does not identify the event.
    excluded = set(_GENERIC)
    for table, columns in schema.tables.items():
        if table not in facts:
            excluded.update(_words(table))
            excluded.add(_entity(table))
        for column in columns:
            excluded.update(_words(column))
    # A local categorical value (for example a city) is not an event word.
    for terms in schema.terms.values():
        for value in terms:
            if value.casefold() in text:
                excluded.update(_words(value.casefold()))
    sources = {_entity(t) for t in facts}
    clues = {}
    for word in _words(_PERIOD.sub(" ", text)):
        stem = _entity(word)
        if (
            len(word) >= 3
            and word.isalpha()
            and word not in _GENERIC
            and (stem in sources or (word not in excluded and stem not in excluded))
            and not _METRIC.fullmatch(word)
            and not _TIME.fullmatch(word)
        ):
            clues.setdefault(stem, word)
    return list(clues.values())


def resolved(client, schema, request, choices, votes, check):
    """Confirm the original root or abstain. Never switch sources or edit a reply."""
    if choices or votes["ambiguity"]["choice"] != "dataset" or not 2 <= len(schema.tables) <= 36:
        return False
    root = votes["root"]["choice"]
    confirmation = check["confirm"]["probabilities"]
    support = check["support"]["probabilities"]["yes"]
    # Respect a clear veto and any earlier, independently supported event check.
    if (
        votes["root"]["probabilities"][root] < 0.85
        or votes[root]["probabilities"]["yes"] < 0.75
        or not 0.25 <= support < 0.65
        or confirmation.get(root, 0) < 0.25
        or any(p >= 0.65 for k, p in confirmation.items() if k != root)
    ):
        return False
    raw = request.partition("User report request: ")[2].strip()
    try:
        question = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(question, str) or len(question) > 1200:
        return False
    text = _QUOTED.sub(" ", question.casefold())
    # A numeric threshold can look like a calendar year. Do not use it twice.
    dated = _TIME.search(text) or any(
        not _BOUND.search(text[: period.start()]) for period in _PERIOD.finditer(text)
    )
    if not _METRIC.search(text) or not dated:
        return False
    tables = {f"t{i}": name for i, name in enumerate(schema.tables)}
    owner = tables[root]
    dates, quantities = _signatures(schema)
    facts = {t for t, _ in dates} & {t for t, _ in quantities}
    if owner not in facts or max(len(dates), len(quantities)) > 64:
        return False
    words = set(_words(text))
    if not any(thresholds(text)) and not any(
        words.intersection(_words(column)) for t, column in quantities if t == owner
    ):
        return False
    clues = _clues(schema, text, facts)
    if not 1 <= len(clues) <= 24:
        return False
    named = {t for t in facts if any(_entity(t) == _entity(word) for word in clues)}
    if named and named != {owner}:
        return False
    # Identically shaped sources need an explicit differentiator.
    signature = {c for t, c in dates if t == owner}
    if not named and any(
        {c for t, c in dates if t == other} == signature for other in facts - {owner}
    ):
        return False
    clocks = {f"d{i}": key for i, key in enumerate(dates)}
    values = {f"v{i}": key for i, key in enumerate(quantities)}
    absent = {"none": "Missing or ambiguous. Ask the user."}
    tasks = {
        "activity": (
            "Which exact word in the request identifies the event being measured? Skip if only a statistic, a grouping label or a generic kind of record is provided.",
            absent | {f"a{i}": word for i, word in enumerate(clues)},
        ),
        "records": (
            "Which table directly records the action or event named by the user? Use the ordinary meaning of the event. Ignore supporting descriptions, field counts, and unrelated metadata.",
            absent | tables,
        ),
        "clock": (
            "Which native date records when that event itself occurred? Distinguish other lifecycle dates. Abstain if several events fit equally well.",
            absent | {k: dates[col] for k, col in clocks.items()},
        ),
        "quantity": (
            "Which numeric field is explicitly measured or restricted on each event? Ignore rankings, dates, and thresholds on group counts. Choose none if a row-level quantity is missing or unclear.",
            absent | {k: quantities[col] for k, col in values.items()},
        ),
    }
    # Deliberately omit the provisional root, its score and the entire join graph.
    state = (
        "User request: "
        + raw
        + "\nTables and fields:\n"
        + "\n".join(f"{table}({', '.join(columns)})" for table, columns in schema.tables.items())
    )
    if len(state) > 10000:
        return False
    review = ask(client, state, tasks)
    for key, cutoff in (("activity", 0.70), ("records", 0.90), ("clock", 0.85), ("quantity", 0.80)):
        vote = review[key]
        if vote["choice"] == "none" or vote["probabilities"][vote["choice"]] < cutoff:
            return False
    return (
        review["records"]["choice"] == root
        and clocks[review["clock"]["choice"]][0] == owner
        and values[review["quantity"]["choice"]][0] == owner
    )
