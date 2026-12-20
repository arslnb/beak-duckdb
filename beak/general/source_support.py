"""Contrast event sources when a complete, dated measurement still looks ambiguous."""

import json
import re

from beak.periods import _PERIOD

from .choices import ask
from .literals import _BOUND, _QUOTED, thresholds
from .schema import _entity, _words
from .source_review import _METRIC, _TIME, _clues, _signatures

_END = re.compile(r"\.(?!\d)|[;?!]|\b(?:by|for each|group(?:ed)?|sort(?:ed)?|order by|where|per)\b")


def _request(request):
    # Do not let application context, a clarification reply or an intermediate
    # SQL statement stand in for a phrase the user never supplied.
    raw = request.partition("User report request: ")[2]
    try:
        question = json.loads(raw)
    except ValueError:
        return
    if not isinstance(question, str) or len(question) > 1200:
        return
    text = _QUOTED.sub(" ", question.casefold())
    if not _METRIC.search(text):
        return
    if not _TIME.search(text) and not any(
        not _BOUND.search(text[: p.start()]) for p in _PERIOD.finditer(text)
    ):
        return
    return text


def _evidence(schema, text, owner):
    dates, quantities = _signatures(schema)
    facts = {t for t, _ in dates} & {t for t, _ in quantities}
    if owner not in facts or not 2 <= len(facts) <= 12:
        return
    # The name of a breakdown, a quoted category or a sort field cannot
    # identify the event. Require a separate clue in the opening request.
    opening = _END.split(text, 1)[0]
    if re.search(r"\b(?:or|either|versus|vs)\b", opening):
        return
    clues = _clues(schema, opening, facts)
    if not 1 <= len(clues) <= 12:
        return
    names = {_entity(word) for word in _words(text)}
    named = {t for t in facts if _entity(t) in names}
    if named and named != {owner}:
        return
    measured = set(_words(_METRIC.sub(" ", opening)))
    if not any(thresholds(opening)) and not any(
        measured.intersection(_words(c)) for t, c in quantities if t == owner
    ):
        return
    # Distinguishing when the underlying events occur is essential if the
    # request names an action instead of a literal catalog table.
    clocks = {t: tuple(c for name, c in dates if t == name) for t in facts}
    if not named and any(set(clocks[t]) == set(clocks[owner]) for t in facts - {owner}):
        return
    profiles = {}
    for i, t in enumerate(schema.tables):
        if t not in facts:
            continue
        values = [c for name, c in quantities if t == name]
        profiles[f"t{i}"] = (
            f"{t} — native quantities ({', '.join(values)}), event dates ({', '.join(clocks[t])})"
        )
    if sum(map(len, profiles.values())) <= 5000:
        return clues, profiles


def resolved(client, schema, request, choices, votes, check):
    """Confirm the proposed root only with independent lexical and event evidence."""
    if choices or votes["ambiguity"]["choice"] != "dataset" or not 2 <= len(schema.tables) <= 36:
        return False
    key = votes["root"]["choice"]
    owner = {f"t{i}": table for i, table in enumerate(schema.tables)}.get(key)
    confidence = check["confirm"]["probabilities"]
    if (
        not owner
        or votes["root"]["probabilities"][key] < 0.85
        or votes[key]["probabilities"]["yes"] < 0.75
        or any(prob >= 0.65 for k, prob in confidence.items() if k != key)
        or (check["support"]["probabilities"]["yes"] < 0.1 and confidence.get(key, 0) < 0.8)
    ):
        return False
    text = _request(request)
    if not text or not (evidence := _evidence(schema, text, owner)):
        return False
    clues, profiles = evidence
    for other in profiles.keys() - {key}:
        if other in votes and votes[other]["probabilities"]["yes"] >= 0.65:
            return False
    # Contrast entire event profiles, so uncertainty over which of several
    # dates represents a lifecycle step need not become a question about tables.
    review = ask(
        client,
        "Report requested: " + json.dumps(text),
        {
            "event": (
                (
                    "Which word identifies the measured action or kind of record? A time, "
                    "statistic, attribute, grouping, category or generic record is insufficient."
                ),
                {"none": "No distinguishing event"} | {f"w{i}": w for i, w in enumerate(clues)},
            ),
            "profile": (
                (
                    "Which ONE event profile fits the action, time and native measured quantity "
                    "or threshold on individual records together? Distinguish an occurrence from "
                    "a request for it. If more than one source fits equally, choose none."
                ),
                {"none": "Ambiguous source or no row-level measurement"} | profiles,
            ),
        },
    )
    event = review["event"]
    profile = review["profile"]
    return (
        event["choice"] != "none"
        and event["probabilities"][event["choice"]] >= 0.75
        and profile["choice"] == key
        and profile["probabilities"][key] >= 0.9
    )
