"""Anchor independent aggregate decisions to short phrases in wide projections."""

import re

from .algebra import InvalidPlan, Output, Plan, numeric, temporal
from .choices import OPS, TIME, alternatives, ask, best, count
from .formulas import _SIGNAL, _STEPS, Formula, Measure
from .literals import _QUOTED, limits
from .ranges import composite_constraints
from .report import Report, _order_options, _sort, constraints, periods

_AGGREGATE = re.compile(
    r"\b(?:average|mean|total|sum|count|number|maximum|minimum|median|max|min|stddev)s?\b",
    re.IGNORECASE,
)
_BOUNDARY = re.compile(
    _QUOTED.pattern + r"|[()]|\d[.,]\d|[,;:\n]|\.(?=\s)|\b(?:and|then)\b",
    re.IGNORECASE | re.DOTALL,
)
_ROWS = _STEPS | {
    "weighted_sum": ("(X + Y) * Z", ("add", "mul")),
    "adjust_up": ("X * Y * (1 + Z)", ("mul", "markup")),
    "unit": ("X * Y / Z", ("mul", "div")),
    "increase": ("X * Y + Z", ("mul", "add")),
    "plus": ("X + Y + Z", ("add", "add")),
    "minus": ("X - Y - Z", ("sub", "sub")),
}


def _phrases(text):
    """Keep nested formulas, quoted values and numeric punctuation together."""
    start = depth = 0
    for match in _BOUNDARY.finditer(text):
        token = match[0]
        if token == "(":
            depth += 1
        elif token == ")":
            depth = max(depth - 1, 0)
        elif not depth and not match.lastindex and not token[0].isdigit():
            if phrase := text[start : match.start()].strip():
                yield phrase
            start = match.end()
    if phrase := text[start:].strip():
        yield phrase


def _shared_attributes(phrases):
    """Locate a repeated list member governed by two different statistics."""
    contexts = {}
    previous = {}
    statistic = ""
    for i, phrase in enumerate(phrases):
        visible = _QUOTED.sub(" ", phrase.casefold()).strip()
        if re.search(r"\b(?:order|sort|rank|filter|limit|where|group)\b", visible):
            statistic = ""
        if operations := _AGGREGATE.findall(visible):
            statistic = operations[-1].removesuffix("s")
        elif statistic and re.fullmatch(r"[\w -]{1,80}", visible):
            if visible in previous:
                j, prior = previous[visible]
                if prior != statistic:
                    contexts[j] = prior
                    contexts[i] = statistic
            previous[visible] = i, statistic
        if phrase.endswith((".", "!", "?")):
            statistic = ""
    return contexts


def _count_task(i, phrase, width, contexts):
    instruction = (
        f'How many output columns are introduced by phrase {i + 1} "{phrase}" alone? '
        "Count each grouping key and aggregate once. Count one for a formula with multiple inputs. "
    )
    if i in contexts:
        instruction += (
            f'This list follows "{contexts[i]}". Count a field again under a different '
            "statistic. Ignore sorting, filters and explanations."
        )
    else:
        instruction += "Zero for restrictions, sorting, explanations or repeated mentions."
    return instruction, count(min(8, width))


def _slots(phrases, first, width):
    # Use the independent width estimate to settle close local decisions.
    # Never discard a whole phrase just to match the initial estimate.
    # A coordinated action such as "group and order by" can be split at
    # "and". The first verb cannot introduce a second copy of the fields.
    commands = {
        f"n{i}"
        for i, phrase in enumerate(phrases[:-1])
        if phrase.casefold() in {"group", "sort", "order"}
        and re.match(r"^(?:group|sort|order) by\b", phrases[i + 1], re.IGNORECASE)
    }
    votes = {k: v for k, v in first.items() if k.startswith("n") and k not in commands}
    layout = best(votes)
    for proposal, changes in alternatives(votes):
        if any(
            v == "0" or votes[k]["probabilities"][v] * 2 < votes[k]["probabilities"][layout[k]]
            for k, v in changes.items()
        ):
            continue
        if sum(map(int, proposal.values())) == width:
            layout = proposal
            break
    for i, phrase in enumerate(phrases):
        n = int(layout.get(f"n{i}", "0"))
        for j in range(1, n + 1):
            yield f'Phrase {i + 1} "{phrase}"' + (f", item {j} of {n}" if n > 1 else "")


def _output(i, fields, chosen):
    op = chosen[f"op{i}"]
    if op == "rows":
        return Output(None, "count")
    field = fields[chosen[f"x{i}"]]
    if op == "raw":
        grain = chosen.get(f"time{i}", "plain")
        if grain != "plain" and not temporal(field.kind):
            raise InvalidPlan("Calendar key requires a date")
        return Output(field, calc=grain)
    if op not in {"min", "max", "count", "unique"} and not numeric(field.kind):
        raise InvalidPlan("Non-numeric measure")
    steps = []
    for j, step in enumerate(_ROWS[chosen.get(f"calc{i}", "plain")][1]):
        key = chosen.get(f"arg{i}_{j}")
        if key not in fields:
            raise InvalidPlan("Incomplete expression")
        steps.append((step, fields[key]))
    digits = chosen.get(f"digits{i}", "no")
    return Formula(
        "value", Measure(field, op, tuple(steps)), digits=None if digits == "no" else int(digits)
    )


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Recover projection width from independent decisions within coordinated lists."""
    width = int(shape["width"])
    if not trees or not fields or len(fields) > 65 or not 4 <= width <= 32:
        return
    if not _AGGREGATE.search(question) or (
        width < 6 and not _SIGNAL.search(question) and len(_AGGREGATE.findall(question)) < 2
    ):
        return
    if any(shape.get(k, "none") != "none" for k in ("set", "window", "reduce")):
        return
    if shape.get("join") == "anti" or shape.get("having") == "yes" or shape.get("rollup") == "yes":
        return
    phrases = list(_phrases(question))
    if not 2 <= len(phrases) <= 64:
        return
    state = request + "\nSchema:\n" + schema.describe({f.table for f in fields.values()})
    state += "\nRequest phrases in order:\n" + "\n".join(
        f"{i + 1}. {p}" for i, p in enumerate(phrases)
    )
    contexts = _shared_attributes(phrases)
    tasks = {f"n{i}": _count_task(i, p, width, contexts) for i, p in enumerate(phrases)}
    items, text = periods(question, today), question.casefold()
    joint = composite_constraints(fields, items, text)
    for key, field in fields.items():
        options = dict.fromkeys([*joint.get(key, ()), *constraints(field, items, text)])
        if options:
            tasks["where_" + key] = (
                f"Which explicit restriction applies to {field.label} before aggregation? Ignore formulas, precision and ordering.",
                {"no": "None"} | {f"w{i}": sql for i, sql in enumerate(list(options)[:60])},
            )
    first = ask(client, state, tasks)
    slots = list(_slots(phrases, first, width))
    width = len(slots)
    if not 3 <= width <= 32:
        return
    labels = {k: f.label for k, f in fields.items()}
    nums = {k: f.label for k, f in fields.items() if numeric(f.kind)}
    parts = {}
    for i, slot in enumerate(slots, 1):
        prompt = slot + ". Use the surrounding list for implied operations. "
        parts[f"op{i}"] = (
            prompt
            + "What is this output? A list of fields inherits the nearest preceding statistic unless a new one is given.",
            OPS | {"rows": "Count records, COUNT(*)", "count": "Count non-null values of X"},
        )
        parts[f"x{i}"] = (
            prompt + "Which field is the key or first operand X, before adjustment?",
            labels,
        )
        if nums:
            parts[f"calc{i}"] = (
                prompt
                + "Which row expression is inside this aggregate? Use X only for a simple field or count.",
                {k: v[0] for k, v in _ROWS.items()},
            )
    second = ask(client, state, parts)
    outline = best(second)
    details = {}
    names = []
    for i, slot in enumerate(slots, 1):
        field = fields[outline[f"x{i}"]]
        op = outline[f"op{i}"]
        expr, steps = _ROWS[outline.get(f"calc{i}", "plain")]
        names.append(
            f"{i}. {slot}: {op}({expr.replace('X', field.label)})"
            if op != "rows"
            else f"{i}. Record count"
        )
        if op == "raw" and temporal(field.kind):
            details[f"time{i}"] = (f"{slot}. Which calendar grouping?", TIME)
        if op in {"raw", "rows"}:
            continue
        for j in range(len(steps)):
            details[f"arg{i}_{j}"] = (
                f"{slot}. For {op}({expr}) with X = {field.label}, select operand {'YZW'[j]}.",
                nums,
            )
        if re.search(r"\b(?:round\w*|decimal\w*|places?)\b", text):
            details[f"digits{i}"] = (
                f"{slot}. Decimal places to round this result?",
                {"no": "No rounding"} | count(10),
            )
    order = list(range(1, width + 1))
    grouped = sorted(order, key=lambda i: outline[f"op{i}"] != "raw")
    if grouped != order:
        details["keys"] = (
            "Should the final output display the grouping columns before the measures?",
            {
                "first": "Yes, default to keys then measures",
                "listed": "No, explicitly given interleaved or measure-first output order",
            },
        )
    for i in range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1):
        details[f"s{i}"] = (
            f"Which output and direction is sort key #{i}, including tie breakers?",
            {"stop": "No further ordering"} | _order_options(width),
        )
    ns = limits(question)
    details["limit"] = (
        "How many final rows? Ignore filter values and decimal precision.",
        {"no": "Unlimited", "one": "Single winner"} | {k: str(n) for k, n in ns.items() if n != 1},
    )
    details["tree"] = (
        "Which relationships connect the requested dimensions and measures?",
        {
            str(i): ", ".join(f"{e.left}.{x}={e.right}.{y}" for e in tree for x, y in e.pairs)
            or "Base table"
            for i, tree in enumerate(trees)
        },
    )
    third = ask(client, state + "\nProposed columns:\n" + "\n".join(names), details)
    votes = {k: v for k, v in first.items() if k.startswith("where_")} | second | third
    for chosen, changes in alternatives(votes, limit=48):
        try:
            out = tuple(_output(i, fields, chosen) for i in range(1, width + 1))
            if sum(o.aggregate for o in out) < 2:
                continue
            filters = tuple(
                ("where", tasks[k][1][v])
                for k, v in chosen.items()
                if k.startswith("where_") and v != "no"
            )
            tree = tuple(trees[int(chosen["tree"])])
            limit = ns.get(chosen["limit"], 1 if chosen["limit"] == "one" else None)
            sort = _sort(chosen, width)
            if chosen.get("keys") == "first":
                out = tuple(out[i - 1] for i in grouped)
                sort = tuple((grouped.index(i) + 1, desc) for i, desc in sort)
            plan = Plan(root, tree, out, order=sort, limit=limit)
            yield (
                Report(plan, filters, shape.get("join") == "left", (), False),
                {"metrics": changes},
            )
        except InvalidPlan:
            continue
