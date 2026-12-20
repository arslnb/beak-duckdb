"""Bounded arithmetic built from row operands, reductions and final combinations."""

import re
from dataclasses import dataclass, replace

from .algebra import Field, InvalidPlan, Output, Plan, numeric, temporal
from .choices import OPS, TIME, alternatives, ask, best
from .extrema import Extrema
from .literals import _QUOTED, limits, ranking_limits
from .report import Report, _order_options, _sort, constraints, periods

_SIGNAL = re.compile(
    r"[%*/×÷]|\b(?:weighted|ratios?|rates?|shares?|percent\w*|fraction\w*|proportion\w*|"
    r"divid\w*|times|multipl\w*|product of|difference|spread|range between|minus|plus|per unit|"
    r"discount\w*|markup|gross|net|profit\w*|revenue|margin|change|growth)\b",
    re.IGNORECASE,
)

_LAYOUT = {
    "key": "Grouping label, date or unaggregated field",
    "value": "One measure, possibly computed from several fields BEFORE aggregation",
    "weighted": "Weighted average of X with weights Y: sum(X * Y) / sum(Y)",
    "ratio": "Ratio of two separate aggregates, possibly using different fields",
    "rate": "Fraction matching a condition within the group: filtered measure / same unfiltered measure",
    "share": "Group measure divided by the grand total of that measure across output groups",
    "difference": "Difference of two aggregates, including spread (maximum minus minimum)",
    "change": "Relative change between aggregates: (first - second) / second",
}
# A chain describes row arithmetic, before any aggregate. Operands are chosen
# separately so a wide schema never needs a Cartesian product of its fields.
_STEPS = {
    "plain": ("X only", ()),
    "mul": ("X * Y", ("mul",)),
    "add": ("X + Y", ("add",)),
    "sub": ("X - Y", ("sub",)),
    "div": ("X / Y", ("div",)),
    "discount": ("X * (1 - Y)", ("discount",)),
    "markup": ("X * (1 + Y)", ("markup",)),
    "net": ("X * (1 - Y) * (1 + Z)", ("discount", "markup")),
    "extended": ("X * Y * (1 - Z)", ("mul", "discount")),
    "adjusted": ("X * Y * (1 - Z) * (1 + W)", ("mul", "discount", "markup")),
    "spread": ("(X - Y) * Z", ("sub", "mul")),
    "cost": ("X * Y - Z", ("mul", "sub")),
    "triple": ("X * Y * Z", ("mul", "mul")),
}
_COMBINE = {"ratio", "difference", "change"}
_RATIO = {"weighted", "rate", "ratio", "share", "change"}


@dataclass(frozen=True)
class Measure:
    """A row expression and its reduction. Conditions come from report.constraints."""

    field: Field | None
    op: str
    steps: tuple[tuple[str, Field], ...] = ()
    condition: str = ""

    def sql(self):
        if not self.steps:
            return Output(self.field, self.op).expr(self.condition)
        if not self.field or not numeric(self.field.kind):
            raise InvalidPlan("A row calculation requires a numeric operand")
        value = self.field.sql
        for step, field in self.steps:
            if not numeric(field.kind):
                raise InvalidPlan("Non-numeric arithmetic operand")
            rhs = field.sql
            expression = {
                "mul": f"{value} * {rhs}",
                "add": f"{value} + {rhs}",
                "sub": f"{value} - {rhs}",
                "div": f"{value} / nullif({rhs}, 0)",
                "discount": f"{value} * (1 - {rhs})",
                "markup": f"{value} * (1 + {rhs})",
            }.get(step)
            if not expression:
                raise InvalidPlan("Invalid arithmetic operator")
            value = f"({expression})"
        if self.op == "raw" and not self.condition:
            return value
        if self.op not in {"sum", "avg", "max", "min", "count", "median"}:
            raise InvalidPlan("Invalid reduction for arithmetic")
        result = f"{self.op}({value})"
        if self.condition:
            result += f" FILTER (WHERE {self.condition})"
        return result


@dataclass(frozen=True)
class Formula:
    """Output compatible with Report, including post-aggregation arithmetic."""

    kind: str
    left: Measure
    right: Measure | None = None
    percent: bool = False
    digits: int | None = None

    @property
    def aggregate(self):
        return self.left.op != "raw"

    @property
    def op(self):
        return self.left.op if self.kind == "value" else self.kind

    def expr(self, condition=""):
        if condition or self.kind not in _LAYOUT or self.kind == "key":
            raise InvalidPlan("Invalid formula layout or scope")
        if self.kind != "value" and not self.aggregate:
            raise InvalidPlan("Combined measures require aggregates")
        left = self.left.sql()
        if self.kind == "value":
            result = left
        else:
            if self.kind == "share":
                right = f"sum({left}) OVER ()"
            elif self.kind == "rate":
                if not self.left.condition:
                    raise InvalidPlan("Missing numerator restriction")
                right = replace(self.left, condition="").sql()
                if self.left.op == "sum":
                    left = f"coalesce({left}, 0)"
            else:
                if not self.right or self.right.op == "raw":
                    raise InvalidPlan("Missing second aggregate")
                right = self.right.sql()
            if self.kind == "difference":
                result = f"({left} - {right})"
            else:
                if self.kind == "change":
                    left = f"({left} - {right})"
                result = f"({left} / nullif({right}, 0))"
        if self.percent:
            if self.kind not in _RATIO:
                raise InvalidPlan("Invalid percentage")
            result = f"(100.0 * {result})"
        if self.digits is not None:
            if type(self.digits) is not int or not 0 <= self.digits <= 10:
                raise InvalidPlan("Invalid rounding precision")
            result = f"round({result}, {self.digits})"
        return result


def _initial(fields, width, items, text):
    labels = {k: f.label for k, f in fields.items()}
    tasks = {}
    for i in range(1, width + 1):
        tasks[f"kind{i}"] = (
            f"Which formula describes output column {i} of {width}? Follow the requested column order.",
            _LAYOUT,
        )
        tasks[f"x{i}"] = (
            f"First input X for output column {i} of {width}? For ratios use the numerator, for weighted means the value, for a count of rows use rows.",
            {"rows": "Count records, COUNT(*)"} | labels,
        )
    conditions = {}
    for key, f in fields.items():
        options = list(dict.fromkeys(constraints(f, items, text)))[:60]
        if options:
            conditions[key] = options
            tasks["where_" + key] = (
                f"Does {f.label} restrict the entire population, including the denominators? Ignore conditions specific to a numerator or individual measure.",
                {"no": "No global restriction"} | {f"w{i}": sql for i, sql in enumerate(options)},
            )
    return tasks, conditions


def _parts(fields, outline, width, question):
    tasks = {}
    labels = {k: f.label for k, f in fields.items()}
    nums = {k: f.label for k, f in fields.items() if numeric(f.kind)}
    for i in range(1, width + 1):
        kind = outline[f"kind{i}"]
        field = fields.get(outline[f"x{i}"])
        desc = f"Output {i}, {_LAYOUT[kind]}, X = {field.label if field else 'records'}."
        if kind == "key":
            if field and temporal(field.kind):
                tasks[f"time{i}"] = (f"{desc} Which calendar grain?", TIME)
            continue
        if kind == "weighted" and nums:
            tasks[f"weight{i}"] = (f"{desc} What field supplies the weights?", nums)
        if kind in _COMBINE:
            tasks[f"y{i}"] = (
                f"{desc} Which field starts the second aggregate (denominator for a ratio)?",
                {"rows": "Count all rows"} | labels,
            )
        for side in ("a", "b"):
            if side == "a" and (not field or kind == "weighted"):
                continue
            if side == "b" and kind not in _COMBINE:
                continue
            name = (
                "first aggregate (numerator)" if side == "a" else "second aggregate (denominator)"
            )
            tasks[f"{side}op{i}"] = (
                f"{desc} Which statistic for the {name}?",
                {k: v for k, v in OPS.items() if k != "raw" or kind == "value"},
            )
            if kind == "rate":
                measures = {
                    "rows": "Fraction of all records meeting the condition, count(*)",
                    "count": "Fraction of non-null X values meeting the condition",
                    "unique": "Fraction of distinct X identifiers meeting the condition",
                }
                if numeric(field.kind):
                    measures["sum"] = "Fraction of the total amount, sum(X)"
                tasks[f"{side}op{i}"] = (
                    (
                        f"{desc} What is being measured in the denominator? "
                        "Use all records when X is just an attribute describing the qualifying rows."
                    ),
                    measures,
                )
            if nums and (side == "b" or numeric(field.kind)):
                tasks[f"{side}row{i}"] = (
                    f"{desc} Which row arithmetic BEFORE the {name}? Ignore calculations between aggregates.",
                    {k: v[0] for k, v in _STEPS.items()},
                )
        if kind in _RATIO and kind != "weighted":
            tasks[f"pct{i}"] = (
                f"{desc} What scale is requested?",
                {"no": "Raw ratio or fraction", "yes": "Percentage, multiply by 100"},
            )
        if re.search(
            r"\b(?:round\w*|decimal\w*|precision|to \w+ places?)\b", question, re.IGNORECASE
        ):
            tasks[f"digits{i}"] = (
                f"{desc} Round this final result to how many decimal places?",
                {"no": "No rounding"} | {str(n): str(n) for n in range(11)},
            )
    return tasks


def _details(fields, width, chosen, conditions, trees, limits_, sorts):
    tasks = {}
    nums = {k: f.label for k, f in fields.items() if numeric(f.kind)}
    # Front-load the same number of candidates from each field.
    tests = [options[n] for n in range(60) for options in conditions.values() if n < len(options)]
    predicates = {f"c{i}": value for i, value in enumerate(tests[:140])}
    for i in range(1, width + 1):
        kind = chosen[f"kind{i}"]
        if kind in {"key", "weighted"}:
            continue
        for side, x in (("a", "x"), ("b", "y")):
            if side == "b" and kind not in _COMBINE:
                continue
            field = fields.get(chosen[f"{x}{i}"])
            row = chosen.get(f"{side}row{i}", "plain") if field else "plain"
            description, steps = _STEPS[row]
            op = chosen.get(f"{side}op{i}", "count") if field else "count"
            context = f"Output {i}, {kind}, {'first' if side == 'a' else 'second'} measure: {op}({description}), X = {field.label if field else 'rows'}."
            for j in range(len(steps) if op != "rows" else 0):
                tasks[f"{side}{i}_{j}"] = (f"{context} Select operand {'YZW'[j]}.", nums)
            if predicates and op != "raw":
                tasks[f"{side}when{i}"] = (
                    f"{context} Condition specific to this measure only? For a rate use the numerator's condition. Exclude restrictions on the entire population.",
                    {"no": "No local condition"} | predicates,
                )
    for i in range(1, min(width, max(sorts, 2)) + 1):
        tasks[f"s{i}"] = (
            f"Final sort key #{i}, including tie breakers?",
            {"stop": "No further key"} | _order_options(width),
        )
    tasks["tree"] = (
        "Choose report relationships.",
        {
            str(n): ", ".join(f"{e.left}.{a}={e.right}.{b}" for e in tree for a, b in e.pairs)
            or "Base table"
            for n, tree in enumerate(trees)
        },
    )
    tasks["limit"] = (
        "How many result rows? Ignore filters and precision.",
        {"no": "Unlimited", "one": "One winner"}
        | {k: str(v) for k, v in limits_.items() if v != 1},
    )
    return tasks, predicates


def _ranking(question, shape, outline, width):
    """Keep competition order independent of the requested display order."""
    text = _QUOTED.sub(" ", question.casefold())
    if not (
        shape.get("include_ties")
        or re.search(
            r"\b(?:tied (?:for|at)|all tied|(?:with|include|including|keep|retain) (?:all )?ties)\b",
            text,
        )
    ):
        return {}
    scores = {
        str(i): f"Column {i}"
        for i in range(1, width + 1)
        if outline[f"kind{i}"] != "key" and outline.get(f"aop{i}") != "raw"
    }
    if not scores or len(scores) == width:
        return {}
    high = re.search(r"\b(?:top|highest|largest|greatest|most|maximum|best)\b", text)
    low = re.search(r"\b(?:bottom|lowest|smallest|fewest|least|minimum|worst)\b", text)
    directions = {"desc": "Largest value", "asc": "Smallest value"}
    if bool(high) != bool(low):
        del directions["asc" if high else "desc"]
    places = ranking_limits(question, shape.get("row_limit"))
    return {
        "score": ("Which result determines the winners before display sorting?", scores),
        "direction": ("Which values win?", directions),
        "places": (
            "How many ranked places including ties? Ignore filters and rounding.",
            {"1": "Only first place"} | {str(n): str(n) for n in places.values() if n > 1},
        ),
    }


def _output(i, fields, chosen, predicates):
    kind = chosen[f"kind{i}"]
    x = fields.get(chosen[f"x{i}"])
    if kind == "key":
        if not x:
            raise InvalidPlan("Missing group field")
        return Output(x, calc=chosen.get(f"time{i}", "plain"))

    def measure(side, field):
        when = predicates.get(chosen.get(f"{side}when{i}"), "")
        op = chosen.get(f"{side}op{i}", "count") if field else "count"
        if op == "rows":
            return Measure(None, "count", condition=when)
        steps = _STEPS[chosen.get(f"{side}row{i}", "plain")][1] if field else ()
        inputs = []
        for j, step in enumerate(steps):
            key = chosen.get(f"{side}{i}_{j}")
            if key not in fields:
                raise InvalidPlan("Missing arithmetic operand")
            inputs.append((step, fields[key]))
        return Measure(field, op, tuple(inputs), when)

    if kind == "weighted":
        weight = fields.get(chosen.get(f"weight{i}"))
        if not x or not weight or x == weight:
            raise InvalidPlan("Missing weight or value")
        left = Measure(x, "sum", (("mul", weight),))
        right = Measure(weight, "sum")
    else:
        left = measure("a", x)
        right = measure("b", fields.get(chosen[f"y{i}"])) if kind in _COMBINE else None
    digits = chosen.get(f"digits{i}", "no")
    return Formula(
        kind, left, right, chosen.get(f"pct{i}") == "yes", None if digits == "no" else int(digits)
    )


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Select formula structure, statistics and typed operands in bounded batches."""
    if not trees or not fields or not _SIGNAL.search(question):
        return
    width = int(shape["width"])
    if width > 9 or len(fields) > 65:
        return
    state = request + "\n" + schema.describe({f.table for f in fields.values()})
    tasks, conditions = _initial(fields, width, periods(question, today), question.casefold())
    first = ask(client, state, tasks)
    outline = best(first)
    summaries = []
    for i in range(1, width + 1):
        label = tasks[f"x{i}"][1][outline[f"x{i}"]]
        summaries.append(f"Column {i}: {outline[f'kind{i}']} from {label}")
    state += "\n" + "\n".join(summaries)
    second = ask(client, state, _parts(fields, outline, width, question))
    selected = outline | best(second)
    ns = limits(question)
    details, predicates = _details(
        fields, width, selected, conditions, trees, ns, int(shape.get("sorts", 0))
    )
    ranking = _ranking(question, shape, selected, width)
    if ranking:
        # A row cap would split tied groups. Explicit final caps are handled by bind().
        del details["limit"]
    third = ask(client, state, details | ranking)
    # The first pass determines the available slots. Keep its layout fixed.
    votes = {k: v for k, v in first.items() if not k.startswith("kind")} | second | third
    for values, changes in alternatives(votes, limit=45):
        chosen = outline | values
        try:
            outputs = tuple(_output(i, fields, chosen, predicates) for i in range(1, width + 1))
            filters = tuple(
                ("where", tasks[k][1][v])
                for k, v in chosen.items()
                if k.startswith("where_") and v != "no"
            )
            tree = tuple(trees[int(chosen["tree"])])
            plan = Plan(root, tree, outputs, order=_sort(chosen, width))
            if "score" in chosen:
                index = int(chosen["score"])
                desc = chosen["direction"] == "desc"
                # Rank at full precision. A display rounding can otherwise create false ties.
                score = replace(outputs[index - 1], digits=None)
                ranked = replace(
                    plan,
                    order=plan.order or ((index, desc),),
                    join="left" if shape.get("join") == "left" else "inner",
                )
                yield (
                    Extrema(
                        ranked,
                        where=tuple(test for _, test in filters),
                        having=(),
                        any_threshold=False,
                        grain=(),
                        partition=(),
                        score=score,
                        descending=desc,
                        places=int(chosen["places"]),
                        dense=False,
                    ),
                    {"arithmetic": changes, "ranked": index},
                )
                continue
            limit = ns.get(chosen["limit"], 1 if chosen["limit"] == "one" else None)
            yield (
                Report(replace(plan, limit=limit), filters, shape.get("join") == "left", (), False),
                {"arithmetic": changes},
            )
        except InvalidPlan:
            continue
