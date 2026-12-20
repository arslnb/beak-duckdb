"""Question-grounded text predicates shared by the bounded report planners."""

import re
from dataclasses import dataclass
from itertools import islice, pairwise

from beak.general.algebra import Field, Test, string
from beak.general.literals import _CODE, _QUOTED, Literal
from beak.general.report_filters import _LINK, _SKIP, _code, categorical_tasks

# Consume quoted text as a unit so its contents cannot introduce operators.
_CUE = re.compile(
    _QUOTED.pattern
    + r"""|
    \b(?P<starts_with>(?:start(?:s|ing)?|begin(?:s|ning)?)\s+(?:with|in(?=\s+\d+\s*,\s*\d+\b))|prefix(?:es|ed(?:\s+with)?)?)\b
    |\b(?P<ends_with>end(?:s|ing)?\s+(?:with|in)|suffix(?:es|ed(?:\s+with)?)?)\b
    |\b(?P<contains>contain(?:s|ing)?|mention(?:s|ing)?)\b
    |(?P<ne>!=|<>|\b(?:except(?:\s+for)?|exclud(?:e|ing)|other\s+than|without|neither|not|\w+n['’]t)\b)
    |(?P<eq>(?<![<>!])=|\b(?:is|are|in|either|(?:one|any)\s+of|equals?(?:\s+to)?)\b)
    """,
    re.IGNORECASE | re.VERBOSE | re.DOTALL,
)
_NEGATIVE = re.compile(r"\b(?:not|never|\w+n['’]t)\s+$", re.IGNORECASE)
_AFTER_EQ = re.compile(r"\s*\(?\s*")
_INTRO = re.compile(
    r"\s*(?:(?:is|are|of)\s+)?(?:(both|either|neither|no|(?:one|all|any)\s+of)\s+)?"
    r"(?:(?:the\s+)?(letters?|characters?|digits?|text|string|phrases?|words?|substring)\s+)?"
    r"[:=]?\s*\(?\s*",
    re.IGNORECASE,
)
_VALUE = re.compile(
    _QUOTED.pattern + "|" + _CODE.pattern + r"|[.@/-]?\w+(?:[.'’/@-]\w+)*[%@/-]?", re.DOTALL
)
_EXCLUSION = re.compile(r"\bexclud(?:e|ing)\b", re.IGNORECASE)
_BREAK = re.compile(
    r"[.!?;]|\b(?:include|including|retain|keep|but|except|only|instead|return|show|where)\b",
    re.IGNORECASE,
)
_NEXT = re.compile(
    r"\s*(?:[=<>!]|['\"“‘]|\b(?:is|are|in|has|have|over|under|above|below)\b)", re.IGNORECASE
)
_GAP = re.compile(r"[ \t]+")
_NEXT_PATTERN = re.compile(
    r"\s+(?:(?!(?:and|or|nor)\b)\w+\s+){0,3}"
    r"(?:(?:start|end|contain|mention)(?:s|ing)?|begin(?:s|ning)?)\b",
    re.IGNORECASE,
)
_FIELD_TEST = re.compile(
    r"\s+(?:(?!(?:and|or|nor)\b)\w+\s+){0,3}"
    r"(?:[+−-]?\d|[=<>!]|(?:of|is|are|in|has|have|over|under|above|below|exceeds?|equals?)\b)",
    re.IGNORECASE,
)
_ORDERED = re.compile(
    r"\s*,?\s*(?:followed\s+(?:anywhere\s+)?(?:later\s+)?by|then)\s+", re.IGNORECASE
)
_CASE = re.compile(
    r"(?:the\s+)?(?:lowercase|uppercase|case[- ]sensitive)\s+(?:(?:text|word|string)\s+)?(?=['\"‘“])",
    re.IGNORECASE,
)
_CASE_TAIL = re.compile(r"\s*,?\s*(?:matching capitalization|case[- ]sensitiv\w*)\b", re.IGNORECASE)
_NONVALUES = _SKIP | {"null", "blank", "empty", "missing", "true", "false"}


def _digit_list(op, values):
    """A uniform list can use one comparison without losing leading zeros."""
    return (
        op in {"starts_with", "ends_with"}
        and len(values) > 1
        and all(v.value.isdecimal() and len(v.value) == len(values[0].value) for v in values)
    )


@dataclass(frozen=True)
class _Clause:
    start: int
    value_start: int
    end: int
    op: str
    values: tuple[Literal, ...]
    negative: bool
    mode: str
    explicit_pattern: bool
    case_sensitive: bool = False

    def sql(self, field):
        if _digit_list(self.op, self.values):
            side = "left" if self.op == "starts_with" else "right"
            values = ", ".join(string(v.value) for v in self.values)
            test = f"{side}({field.sql}, {len(self.values[0].value)}) IN ({values})"
        elif self.mode == "ordered":
            # Only the gaps are wildcards. A literal may itself contain %, _ or $.
            parts = [re.sub(r"[$%_]", r"$\g<0>", value.value) for value in self.values]
            pattern = string("%" + "%".join(parts) + "%")
            if self.case_sensitive:
                test = f"{field.sql} LIKE {pattern} ESCAPE '$'"
            else:
                test = f"lower({field.sql}) LIKE lower({pattern}) ESCAPE '$'"
        elif self.case_sensitive and self.op in {"contains", "starts_with", "ends_with"}:
            checks = [f"{self.op}({field.sql}, {string(v.value)})" for v in self.values]
            join = " AND " if self.mode == "all" else " OR "
            test = checks[0] if len(checks) == 1 else "(" + join.join(checks) + ")"
        else:
            checks = [Test(field, self.op, value).sql() for value in self.values]
            join = " AND " if self.mode == "all" else " OR "
            test = checks[0] if len(checks) == 1 else "(" + join.join(checks) + ")"
        return "NOT " + test if self.negative else test


def _code_span(text, token, originals):
    """Use the same uppercase labels in pattern tests and categorical menus."""
    pieces = []
    first, end = token[0], token.end()
    while token:
        original = originals.get((token[0].casefold(), False))
        word = original.value if original else token[0]
        if not _code(word):
            break
        pieces.append(word)
        if len(pieces) > 4:
            return "", end
        end = token.end()
        gap = _GAP.match(text, end)
        token = _VALUE.match(text, gap.end()) if gap else None
    return " ".join(pieces) or first, end


def _values(text, pos, originals, op):
    values, links = [], []
    last = pos
    while token := _VALUE.match(text, pos):
        quoted = token.lastindex is not None
        if quoted:
            word, end = token[token.lastindex], token.end()
        else:
            word, end = _code_span(text, token, originals)
        if not word or len(word) >= 70 or "\x00" in word:
            return (), (), last
        if not quoted:
            if _CUE.match(text, pos) or (len(word) > 1 and word.casefold() in _NONVALUES):
                break
            if values and (_NEXT.match(text, end) or _NEXT_PATTERN.match(text, end)):
                break
            if (
                values
                and (values[-1].quoted or values[-1].value.isdecimal())
                and _FIELD_TEST.match(text, end)
            ):
                break
            if op == "eq" and word.isdigit() and not word.startswith("0"):
                return (), (), last
        value = originals.get((word.casefold(), quoted))
        values.append(value or Literal(word, "text", word, quoted=quoted))
        if len(values) > 8 and (len(values) > 16 or not _digit_list(op, values)):
            return (), (), last
        last = end
        if _CASE_TAIL.match(text, last):
            break
        ordered = op == "contains" and _ORDERED.match(text, last)
        link = ordered or _LINK.match(text, last)
        if not link:
            break
        connector = "then" if ordered else link[0].strip(" ,").casefold()
        if connector == "and" and ("or" in links or "nor" in links):
            break
        links.append(connector)
        pos = link.end()
        if ordered and (marker := _CASE.match(text, pos)):
            pos = marker.end()
    return tuple(values), links[: len(values) - 1], last


def _clauses(text, items):
    # Callers normalize question text. Recover original literal spellings, e.g.
    # Unicode characters for which casefold() and DuckDB lower() differ.
    originals = {(v.value.casefold(), v.quoted): v for v in items if v.kind == "text"}
    previous = None
    for cue in _CUE.finditer(text):
        if not cue.lastgroup or (previous and cue.start() < previous.end):
            continue
        pattern = cue.lastgroup not in {"eq", "ne"}
        intro = _INTRO.match(text, cue.end()) if pattern else None
        pos = intro.end() if intro else _AFTER_EQ.match(text, cue.end()).end()
        marker = _CASE.match(text, pos) if pattern else None
        if marker:
            pos = marker.end()
        op = cue.lastgroup if pattern else "eq"
        if (
            previous
            and cue[0].casefold() == "not"
            and text[previous.end : cue.start()].strip().casefold() in {"but", "and"}
        ):
            op = previous.op
        values, links, end = _values(text, pos, originals, op)
        if not values:
            continue
        qualifier = intro[1].casefold() if intro and intro[1] else ""
        negation = _NEGATIVE.search(text[: cue.start()])
        negative = cue.lastgroup == "ne" or bool(negation) or qualifier in {"neither", "no"}
        mode = "any"
        if op == "contains":
            if "then" in links:
                mode = "ordered"
            elif qualifier in {"both", "all of"} or (
                not qualifier and not negative and "and" in links
            ):
                mode = "all"
        explicit = op != "eq" and (
            op != "contains"
            or not pattern
            or mode == "ordered"
            or bool(intro and intro[2])
            or cue[0].casefold().startswith("mention")
        )
        start = negation.start() if negation else cue.start()
        exact = bool(marker or _CASE_TAIL.match(text, end))
        previous = _Clause(start, pos, end, op, values, negative, mode, explicit, exact)
        yield previous


def text_constraints(field: Field, items, text):
    """Offer only explicitly signaled alternatives. Ordinary equality is already available."""
    if field.kind != "VARCHAR":
        return
    clauses = list(islice(_clauses(text, items), 8))
    plain = _QUOTED.sub(lambda m: " " * len(m[0]), text)
    for a, b in pairwise(clauses):
        link = text[a.end : b.start].strip().casefold()
        if link in {"and", "but", "or"} and a.op != "eq" and b.op != "eq":
            join = "OR" if link == "or" else "AND"
            yield f"({a.sql(field)} {join} {b.sql(field)})"
    for clause in clauses:
        if (
            clause.op != "eq"
            or clause.negative
            or len(clause.values) > 1
            or clause.values[0] not in items
        ):
            yield clause.sql(field)
            # One exclusion can govern a coordinated list of different
            # attributes. Keep both readings available to the model.
            if not clause.negative and clause.op != "eq":
                context = _BREAK.split(plain[: clause.start])[-1]
                if _EXCLUSION.search(context):
                    yield "NOT " + clause.sql(field)
    if re.search(r"\b(?:non[- ]?)?(?:empty|blank)\b", plain, re.IGNORECASE):
        yield f"trim({field.sql}) = ''"
        yield f"trim({field.sql}) <> ''"


def text_categorical_tasks(fields, question):
    """Keep a prefix/suffix list from replacing a pattern with exact categories."""
    parts = []
    start = 0
    ambiguous = False
    for clause in _clauses(question, ()):
        if clause.op == "eq" and not clause.negative:
            continue
        parts.extend([question[start : clause.start], ";"])
        if not clause.explicit_pattern:
            # "Groups containing X and Y" may refer to distinct records. Isolate
            # these values so a following field cannot join the category list.
            ambiguous |= clause.op == "contains"
            if clause.negative:
                parts.append("not ")
            parts.extend([question[clause.value_start : clause.end], ";"])
        start = clause.end
    groups, tasks = categorical_tasks(fields, "".join(parts) + question[start:])
    if ambiguous:
        for key, (prompt, options) in tasks.items():
            tasks[key] = (
                prompt + " Choose no for substring searches within a single text value.",
                options,
            )
    return groups, tasks
