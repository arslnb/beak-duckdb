"""Build a bounded set of typed choices from the question. SQL quoting happens downstream."""

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from beak.periods import _PERIOD, extract_period


@dataclass(frozen=True)
class Literal:
    label: str
    kind: str
    value: str
    start: date | None = None
    end: date | None = None
    quoted: bool = False


_QUOTED = re.compile(r"""(?<!\w)(?:"([^"]*)"|'(.*?)'(?!\w)|“([^”]*)”|‘(.*?)’(?!\w))""", re.DOTALL)
_ISO = re.compile(r"\b\d{4}-\d{2}(?:-\d{2})?\b")
_SMALL = (
    "zero one two three four five six seven eight nine ten eleven twelve thirteen "
    "fourteen fifteen sixteen seventeen eighteen nineteen"
).split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
_WORDS = {word: i for i, word in enumerate(_SMALL)}
_WORDS.update({word: i * 10 for i, word in enumerate(_TENS, 2)})
_SCALES = {"hundred": 2, "thousand": 3, "million": 6, "billion": 9}
_NUMBER = re.compile(
    rf"""
    (?<![\w.]) (?<!\w-) (?P<sign>[+-]?) [$£€]?
    (?:
        (?P<digits>(?:\d{{1,3}}(?:,\d{{3}})+|\d+)(?:\.\d+)?|\.\d+)
        | (?P<words>(?a:
            {"|".join(_SMALL)} | (?:{"|".join(_TENS)})(?:[ -](?:{"|".join(_SMALL[1:10])}))?
        ))
    )
    (?:\s+(?P<scale>{"|".join(_SCALES)}))?
    (?P<percent>\s*(?:%|percent))? (?!\w)
    """,
    re.IGNORECASE | re.VERBOSE,
)
_WORD = re.compile(r"\b\w+(?:[.'’/@#-]\w+)*\b")
_CODE = re.compile(r"\b[^\W\d_]\w*#\w+(?:[.#/@-]\w+)*\b")
_FACTOR = re.compile(
    r"\b(half|quarter|twice|double)\s+(?:of\s+)?(?:the\s+)?"
    r"(?:sum|total|count|average|mean|median|minimum|maximum|number)\b",
    re.IGNORECASE,
)
_FACTORS = {"half": "0.5", "quarter": "0.25", "twice": "2", "double": "2"}
_DIVIDED = re.compile(r"(?:\bdivided\s+by|[/÷])\s*$")
_DIVIDE = re.compile(r"\b(?:divide|dividing)\s+(?P<target>[^.!?;]{0,140}?)\bby\s*$")
_STOP = set(
    """a an the is are was were be been has have had do does did can could would should whose whom
    show list get give find tell return display me my our us i we you please what which who
    where when how many much all any each every by of on for with as in at to from that
    and or but if than more less most least between over under equal greater above below
    top bottom first last limit order sorted group per number count sum total average
    this current previous past during since until through after before today yesterday""".split()
)


def _numbers(text):
    # Keep offsets intact for callers that inspect a comparison or unit cue.
    text = _CODE.sub(lambda m: " " * len(m[0]), text)
    text = text.replace("−", "-")
    text = re.sub(r"\b(top|bottom|limit)-(?=\d)", r"\1 ", text, flags=re.IGNORECASE)
    for match in _NUMBER.finditer(text):
        if match["digits"]:
            digits = match["digits"].replace(",", "")
        else:
            digits = str(sum(_WORDS[w] for w in re.split("[ -]", match["words"].lower())))
        exponent = _SCALES.get((match["scale"] or "").lower(), 0)
        if match["percent"]:
            exponent -= 2
        yield match, Decimal(f"{match['sign']}{digits}e{exponent}")


_BOUNDS = {
    "ge": r">=|≥|at least|no less than|not below",
    "le": r"<=|≤|at most|no more than|not above",
    "gt": r">|over|more than|above|greater than|exceed(?:s|ed|ing)?|higher than",
    "lt": r"<|under|less than|fewer than|below|lower than",
}
_BOUND = re.compile(
    "(?:" + "|".join(f"(?P<{op}>{pattern})" for op, pattern in _BOUNDS.items()) + r")\s*$",
    re.IGNORECASE,
)


def thresholds(question):
    """Keep explicit numeric comparisons even when the number resembles a year."""
    text = _ISO.sub(" ", _QUOTED.sub(" ", question))
    for match, n in _numbers(text):
        cue = _BOUND.search(text[: match.start()])
        if cue is None or (cue[0][0].isalpha() and cue.start() and text[cue.start() - 1].isalnum()):
            continue
        if re.match(
            r"\s*(?:years?|months?|quarters?|weeks?|days?)\b", text[match.end() :], re.IGNORECASE
        ):
            continue
        value = format(n, "f")
        if re.fullmatch(r"-?\d{1,38}(?:\.\d{1,38})?", value):
            yield cue.lastgroup, Literal("Number " + match[0], "number", value)


def division_target(prefix):
    """The text immediately before an explicit scalar divisor, or None."""
    clause = re.split(r"[.!?;\n]", prefix)[-1].strip()
    if active := _DIVIDE.search(clause):
        return active["target"]
    if passive := _DIVIDED.search(clause):
        return clause[: passive.start()]


def limits(question: str) -> dict[str, int]:
    """Offer distinct positive counts, excluding percentages and time expressions."""
    text = _PERIOD.sub(" ", _CODE.sub(" ", _QUOTED.sub(" ", question)))
    values = {}
    for match, n in _numbers(text):
        if division_target(text[: match.start()].casefold()) is not None:
            continue
        if not match["percent"] and 0 < n <= 1_000_000 and n == int(n):
            values[int(n)] = None
            if len(values) == 55:
                break
    return {f"n{i}": n for i, n in enumerate(values)}


_CAP = re.compile(
    r"(?:\b(?:show|return|give|display|take|list|keep) (?:only )?(?:the )?(?:first |up to )"
    r"|\b(?:take|limit(?: (?:the )?(?:results?|output))?(?: to)?|up to|at most|first) )"
    r"(?P<count>\d{1,3}(?:,\d{3})+|\d{1,7})(?:\s+(?:rows?|results?|records?|groups?)\b|(?=\s*[.!?]?\s*\Z))",
    re.IGNORECASE,
)


def final_limit(question):
    """Recognize an explicit final row cap independently of within-group ranks."""
    text = _QUOTED.sub(" ", question)
    matches = list(_CAP.finditer(text))
    if len(matches) != 1:
        return None
    match = matches[0]
    # Without a row noun only an explicit display instruction is unambiguous.
    if match.end("count") == match.end() and not re.search(
        r"\b(?:first|limit|take)\b", match[0], re.IGNORECASE
    ):
        return None
    if re.search(
        r"\b(?:per|within|in each|for (?:each|every)|with ties|including ties|plus ties)\b",
        text[match.end() :],
        re.IGNORECASE,
    ) or re.search(
        r"\b(?:per|for (?:each|every))\b",
        re.split(r"[.!?;]", text[: match.start()])[-1],
        re.IGNORECASE,
    ):
        return None
    prefix = text[: match.start()].rstrip().casefold()
    if (
        prefix
        and not prefix.endswith((".", ",", ";", "!", "?", "and", "the"))
        and not match[0].casefold().startswith(("limit ", "show ", "return ", "take ", "display "))
    ):
        return None
    n = int(match["count"].replace(",", ""))
    return n if 0 < n <= 1_000_000 else None


def filter_text(question):
    """Exclude a confirmed display instruction, keeping other uses of its number."""
    if final_limit(question) is None:
        return question
    masked = _QUOTED.sub(lambda m: " " * len(m[0]), question)
    match = _CAP.search(masked)
    if match:
        return question[: match.start()] + " " + question[match.end() :]
    return question


def ranking_limits(question, cap):
    """An explicit display constraint is separate from any per-group cutoff."""
    if cap is not None:
        question = _CAP.sub(" ", _QUOTED.sub(" ", question))
        if not re.search(
            r"\b(?:top|bottom|first|last|best|worst)\b|\b\d+\s+(?:highest|lowest|largest|smallest|most|least|best|worst)\b",
            question,
            re.IGNORECASE,
        ):
            return {}
    return limits(question)


def _dates(text, today):
    # Resolve each span independently so a comparison can refer to multiple periods.
    for match in _PERIOD.finditer(text):
        try:
            start, end, _ = extract_period(match[0], today)
            label = f"{match[0]} [{start or ''}, {end or ''})"
            yield Literal(label, "period", "", start, end)
            # Named ranges can share an explicit year. Relative days always use today.
            year = re.search(r"\b\d{4}\b", match[0])
            reference = date(int(year[0]), 1, 1) if year and match["start"] else today
            for point in (match["day"], match["start"], match["end"]):
                if point:
                    day, stop, _ = extract_period(point, reference)
                    if day and stop and (stop - day).days == 1:
                        yield Literal(f"Date {day}", "date", day.isoformat())
        except ValueError:
            continue


def _text(value, *, quoted=False):
    return Literal(f"Text {value!r}", "text", value, quoted=quoted)


def _candidates(question, today):
    for match in _QUOTED.finditer(question):
        yield _text(next(part for part in match.groups() if part is not None), quoted=True)
    # An identifier is a single value, even if its suffix resembles a date,
    # a row cap or an amount. Never emit its disconnected fragments.
    plain = _QUOTED.sub(" ", question)
    for match in _CODE.finditer(plain):
        yield _text(match[0])
    yield from _dates(_CODE.sub(" ", question), today)
    text = _ISO.sub(" ", _CODE.sub(" ", plain))
    for match in _FACTOR.finditer(text):
        value = _FACTORS[match[1].casefold()]
        yield Literal(f"Number {match[1]} ({value})", "number", value)
    for match, n in _numbers(text):
        value = format(n, "f")
        if "." in value:
            value = value.rstrip("0").rstrip(".")
        label = f"{match[0]} ({value})" if match[0] != value else value
        yield Literal(f"Number {label}", "number", value)

    # Predicates can imply boolean or missing values without spelling them out.
    yield Literal("True", "bool", "true")
    yield Literal("False", "bool", "false")
    yield Literal("NULL (missing)", "null", "null")
    words = []
    name = []
    end = 0
    for match in _WORD.finditer(text):
        word = match[0]
        if not any(c.isalpha() for c in word) or (word.lower() in _STOP and not word.isupper()):
            continue
        if word[0].isupper():
            if not text[end : match.start()].isspace():
                name = []
            name.append(word)
            end = match.end()
            if len(name) > 1:
                yield _text(" ".join(name))
        words.append(word)
    for word in sorted(words, key=lambda word: not word[0].isupper()):
        yield _text(word)


def literals(question: str, today: date) -> dict[str, Literal]:
    choices = {}
    for item in _candidates(question, today):
        choices.setdefault((item.kind, item.value, item.start, item.end), item)
        if len(choices) == 55:
            break
    return {f"l{i}": item for i, item in enumerate(choices.values())}
