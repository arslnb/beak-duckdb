"""Optional, verbatim cues for a report's final output positions."""

import re
from itertools import pairwise

from beak.periods import _PERIOD

from .literals import _QUOTED

_START = re.compile(
    r"(?:^|,|\bthen\b)\s*(?:and\s+)?(?:please\s+)?"
    r"(?:show|return|display|give|list|output|select)\s+(?:me\s+)?(?:(?:only|just)\s+)?"
    r"(?:(?:the\s+)?(?:following\s+)?(?:fields|columns|outputs)(?: in order)?\s*:\s*)?",
    re.IGNORECASE,
)
_END = re.compile(
    r"(?:,?\s+(?:(?:and|then)\s+)?(?:sort(?:ed)?|order(?:ed)?|rank(?:ed)?)\s+by\b"
    r"|,\s*(?:limit|take|up to)\s+\d+\b|,?\s+in (?:this|that) order\s*$)",
    re.IGNORECASE,
)
_SEPARATOR = re.compile(
    r"(?:,\s*(?:(?:and|then|followed by)\s+)?|\s+(?:and|then|followed by)\s+)", re.IGNORECASE
)
_UNCLEAR = re.compile(
    r"\b(?:and|or|plus|minus|times|per|ratios?|divided|multiplied|differences?|between|"
    r"each|every|all|both|any|other|these|those|same|remaining|respectively|"
    r"for|by|with|without|where|whose|that|when|if|unless|from|to|in|during|before|after|"
    r"since|until|through|previous|next|above|below|over|under|greater|less|than|"
    r"include|including|exclude|excluding|except|hidden|omit|not|also|only|"
    r"show|give|display|output|select|sorted|ascending|descending|top|bottom|"
    r"columns?|fields?|results?|rows?|q[1-4])\b",
    re.IGNORECASE,
)
_TERM = re.compile(r"[^\W\d][\w'’]*(?:[ -][^\W\d][\w'’]*){0,7}")
_STAT = re.compile(
    r"^(?:the )?(?:total|sum|count|mean|average|maximum|minimum|median)s?\b", re.IGNORECASE
)


def extract(question: str, width: int | None = None) -> tuple[str, ...]:
    """Return ordered phrases only for one explicit, unambiguous display list."""
    if len(question) > 2400 or (width is not None and not 2 <= width <= 32):
        return ()
    # Mask quoted commands and punctuation. Quoted text inside the proposed
    # list itself leaves a marker, so it cannot be interpreted as field names.
    text = _QUOTED.sub("~", question)
    lists = []
    for sentence in re.split(r"[;!?]|\.(?=\s|$)", text):
        start = _START.search(sentence)
        if not start:
            continue
        body = _END.split(sentence[start.end() :], 1)[0].strip()
        terms = tuple(term.strip() for term in _SEPARATOR.split(body))
        if not 2 <= len(terms) <= 32 or _UNCLEAR.search(" ".join(terms)) or _PERIOD.search(body):
            return ()
        if any(
            not _TERM.fullmatch(t) or t.casefold() in {"first", "last", "minimum", "maximum"}
            for t in terms
        ):
            return ()
        if len({t.casefold() for t in terms}) != len(terms):
            return ()
        # A leading operation can govern several operands, as in "sum of flow
        # and pressure". An independent width only helps with simple labels.
        if any(
            _STAT.match(a) and not _STAT.match(b) and (width is None or " of " in a.casefold())
            for a, b in pairwise(terms)
        ):
            return ()
        if width is not None and len(terms) != width:
            return ()
        lists.append(terms)
    return lists[0] if len(lists) == 1 else ()
