"""Typed categorical choices for the bounded report planner. Never inspect rows."""

import re
from dataclasses import dataclass
from itertools import groupby, pairwise

from beak.general.algebra import Field, InvalidPlan, string
from beak.general.literals import _QUOTED, _STOP, _WORD

_HASH_CODE = r"\b[^\W\d_]\w*#\d+\b"
_TOKEN = re.compile(_QUOTED.pattern + "|" + _HASH_CODE + "|" + _WORD.pattern, re.DOTALL)
_LINK = re.compile(r"\s*(?:,\s*(?:(?:and|or|nor)\s+)?|(?:and|or|nor)\s+|[&/]\s*)", re.IGNORECASE)
_EXCLUDE = re.compile(
    r"\b(?:excluding|exclude|except|without|other than|not|neither)\s+$", re.IGNORECASE
)
_SKIP = _STOP | {
    "neither",
    "either",
    "both",
    "nor",
    "exclude",
    "excluding",
    "except",
    "without",
    "only",
    "not",
    "all",
    "including",
    "include",
    "into",
    "off",
}
_CODE_BREAK = (_SKIP - {"a", "i", "us", "first", "last"}) | {
    "then",
    "else",
    "having",
    "sort",
    "filter",
    "whose",
}


def _code(word):
    """Uppercase words or hyphenated codes containing at least one letter."""
    return (
        word.isupper()
        and word.casefold() not in _CODE_BREAK
        and (word.isalpha() or ("-" in word and all(p.isalnum() for p in word.split("-"))))
    )


def _compound(value):
    return (value.isupper() and (" " in value or "-" in value)) or bool(
        re.fullmatch(_HASH_CODE, value)
    )


def _forms(value, quoted):
    # Keep explicit string literals exact. Regular plurals in prose may refer
    # to a singular class label, but the catalog gives no evidence of spelling.
    exact = quoted or _compound(value)
    value = value.lower()
    if (
        exact
        or len(value) < 4
        or not value.endswith("s")
        or value.endswith(("ss", "us", "is", "ics"))
    ):
        return (value,)
    if value.endswith("ies") and len(value) > 4:
        stem = value[:-3] + "y"
    elif value.endswith(("ches", "shes", "xes", "sses", "zes")):
        stem = value[:-2]
    else:
        stem = value[:-1]
    return (value, stem)


def _labels(question):
    tokens = list(_TOKEN.finditer(question))
    i = 0
    while i < len(tokens):
        token = tokens[i]
        i += 1
        quoted = token.lastindex is not None
        text = token[token.lastindex] if quoted else token[0]
        if not quoted and _code(text):
            # Do not split a multiword label into the tail of one list
            # member and the head of the next. Skip oversized runs whole.
            start = i - 1
            while (
                i < len(tokens)
                and _code(tokens[i][0])
                and re.fullmatch(r"[ \t]+", question[tokens[i - 1].end() : tokens[i].start()])
            ):
                i += 1
            if i - start > 4:
                continue
            text = " ".join(t[0] for t in tokens[start:i])
        if not text or len(text) > 69:
            continue
        if not quoted and not _compound(text) and (text.casefold() in _SKIP or not text.isalpha()):
            continue
        yield token.start(), tokens[i - 1].end(), text, quoted


@dataclass(frozen=True)
class Categories:
    names: tuple[str, ...]
    values: tuple[tuple[str, ...], ...]

    def predicate(self, field: Field, scope: str):
        if field.kind != "VARCHAR":
            raise InvalidPlan("Categories require a text field")
        column = f"lower({field.sql})"

        def matches(values, negative=False):
            arguments = ", ".join(string(v) for v in dict.fromkeys(values))
            return f"{column} {'NOT ' if negative else ''}IN ({arguments})"

        any_value = matches(v for forms in self.values for v in forms)
        if scope == "exclude":
            return "where", matches((v for forms in self.values for v in forms), True)
        if scope == "every":
            checks = [f"count(*) FILTER (WHERE {matches(forms)}) > 0" for forms in self.values]
            return "having", "(" + " AND ".join(checks) + ")"
        if scope in ("some", "absent"):
            op = "> 0" if scope == "some" else "= 0"
            return "having", f"count(*) FILTER (WHERE {any_value}) {op}"
        if scope == "where" or re.fullmatch(r"o[1-9]\d*", scope):
            return scope, any_value
        raise InvalidPlan("Invalid categorical scope")

    def scopes(self, field, metrics):
        choices = {
            "no": "Not a restriction on one field, or these are separate outputs",
            "where": "Keep rows matching ANY listed value. Ordinary list or either/or.",
            "exclude": "Discard rows matching ANY listed value. Exclude these categories.",
            "some": "Retain groups containing any listed value. Measure all rows in those groups.",
            "absent": "Retain groups containing NONE of these values.",
        }
        if len(self.names) > 1:
            choices["every"] = "Require ALL listed values across records in each group."
        return (
            (
                f"How does {', '.join(self.names)} restrict {field.label}? "
                "Distinguish selecting records from qualifying entire groups."
            ),
            choices | {key: "Only restrict measure " + name for key, name in metrics.items()},
        )


def category_lists(question):
    """Extract linked spans, never the Cartesian product of arbitrary text literals."""
    chain = []

    def emit():
        # In a list of codes, a comma can introduce another prose field.
        # Preserve ordinary lists and explicitly quoted mixed-case values.
        if any(not quoted and _compound(v) for _, _, v, quoted in chain):
            groups = (
                list(g)
                for _, g in groupby(chain, lambda t: t[3] or t[2].isupper() or _compound(t[2]))
            )
        else:
            groups = (chain,)
        for group in groups:
            if not group or len(group) > 8:
                continue
            if len(group) == 1 and not _EXCLUDE.search(question[: group[0][0]]):
                continue
            names = tuple(v for _, _, v, _ in group)
            forms = tuple(_forms(v, quoted) for _, _, v, quoted in group)
            if len(set(forms)) == len(forms):
                yield Categories(names, forms)

    items = list(_labels(question))
    links = [question[a[1] : b[0]].strip().casefold() for a, b in pairwise(items)]
    for i, item in enumerate(items):
        # An AND between alternatives on either side delimits two independent
        # conditions, not a single disjunction of every term in the sentence.
        split = (
            i > 0
            and links[i - 1] == "and"
            and (
                (i > 1 and links[i - 2] in {"or", "nor"})
                or (i < len(links) and links[i] in {"or", "nor"})
            )
        )
        # A comma followed by OR can separate two complete alternatives:
        # "red, blue or green, or silk, wool or cotton". An Oxford comma
        # alone does not end a list. Require a coordinator on both sides.
        if i > 1 and re.fullmatch(r",\s*or", links[i - 1]) and links[i - 2].lstrip(", ") == "or":
            following = next((v for v in links[i : i + 7] if v != ","), "")
            split = following.lstrip(", ") == "or"
        if chain and (split or not _LINK.fullmatch(question[chain[-1][1] : item[0]])):
            yield from emit()
            chain = []
        chain.append(item)
    yield from emit()


def categorical_tasks(fields, question):
    cols = {key: f.label for key, f in fields.items() if f.kind == "VARCHAR"}
    if not cols:
        return {}, {}
    groups = {}
    tasks = {}
    for group in category_lists(question):
        key = f"categories{len(groups)}"
        groups[key] = group
        tasks[key] = (
            (
                f"Are {', '.join(map(repr, group.names))} requested as filter values "
                "of ONE text field? Include plural categories. Ignore field lists, "
                "ordering, dates, measures, and conditions on different fields."
            ),
            {"no": "Not a shared categorical restriction"} | cols,
        )
        if len(groups) == 4:
            break
    return groups, tasks
