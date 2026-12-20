"""Expand a calendar axis into ordered, separately filtered measures."""

import re
from dataclasses import dataclass, replace

from beak.periods import _MONTHS

from .algebra import Field, InvalidPlan, Output, Plan, ident, numeric, string, temporal
from .choices import OPS, TIME, alternatives, ask, best, count
from .literals import _QUOTED, _SMALL, limits
from .ranges import _calendar, _parts, composite_constraints
from .report import Report, _order_options, _sort, constraints, periods

_WIDE = re.compile(
    r"\b(?:columns?|pivot\w*|side[ -]by[ -]side|cross[ -]?tab\w*|wide format|separate metrics)\b"
)
_RANGE = re.compile(r"\s*(?:through|thru|to|[-–—])\s*")
_LABELS = {
    "weekday": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
    "month": tuple(m.title() for m in _MONTHS),
    "quarter": ("Q1", "Q2", "Q3", "Q4"),
}
_UNITS = {
    "weekday": r"weekdays?|days? of (?:the )?week",
    "month": r"months?",
    "quarter": r"quarters?",
}


def _tokens(unit):
    options = {}
    for i, name in enumerate(_LABELS[unit], 1):
        name = name.lower()
        options[name] = i
        if unit == "quarter":
            options[f"quarter {i}"] = i
            options[("first", "second", "third", "fourth")[i - 1] + " quarter"] = i
        else:
            options[name[:3]] = i
    if unit == "weekday":
        options.update(tues=2, thur=4, thurs=4)
    if unit == "month":
        options["sept"] = 9
    return options


def _axis(question):
    """Extract column order, leaving year and other restrictions for periods()."""
    text = _QUOTED.sub(lambda m: " " * len(m[0]), question).lower()
    stated = re.search(
        r"\b(\d{1,2}|"
        + "|".join(_SMALL[2:13])
        + r") (?:separate )?(?:sums?|totals?|averages?|means?|counts?)\b",
        text,
    )
    if not _WIDE.search(text) and not stated:
        return
    possible = []
    for unit, pattern in _UNITS.items():
        if re.search(rf"\brows? (?:per|for each|for every) (?:calendar )?(?:{pattern})\b", text):
            continue
        tokens = _tokens(unit)
        matches = list(re.finditer(r"\b(?:" + "|".join(tokens) + r")\b", text))
        full = re.search(
            rf"\b(?:(?:(?:each|every|per|all(?: (?:seven|four|twelve|7|4|12))?|columns? for) (?:calendar )?)(?:{pattern})|(?:{pattern}) columns?)\b",
            text,
        )
        cleaned = list(question)
        n = len(_LABELS[unit])
        values = []
        previous = None
        for m in matches:
            value = tokens[m[0]]
            if previous:
                sep = text[previous.end() : m.start()].lstrip(".")
                if _RANGE.fullmatch(sep) or (
                    sep.strip() == "and" and re.search(r"\bbetween\s*$", text[: previous.start()])
                ):
                    start = tokens[previous[0]]
                    cleaned[previous.end() : m.start()] = " " * (m.start() - previous.end())
                    values.extend((start + j - 1) % n + 1 for j in range(1, (value - start) % n))
            values.append(value)
            previous = m
        values = list(dict.fromkeys(values))
        if unit != "weekday" and not matches:
            edge = re.search(rf"\b(?:first|last|final) \w+ {unit}s\b", text)
            if edge and re.search(r"\b(?:year|\d{4})\b", text):
                values = list(_parts(edge[0]).get(unit, ()))
                cleaned[edge.start() : edge.end()] = " " * len(edge[0])
        if len(values) < 2:
            if not full:
                continue
            if (
                unit == "weekday"
                and "weekday" in full[0]
                and not re.search(r"\b(?:7|seven|weekend|sunday|saturday)\b", text)
            ):
                n = 5
            start = (
                values[0] if values and re.search(r"\b(?:starting|beginning|first)\b", text) else 1
            )
            values = [(start + i - 1) % n + 1 for i in range(n)]
        if stated and not _WIDE.search(text):
            expected = int(stated[1]) if stated[1].isdigit() else _SMALL.index(stated[1])
            if len(values) != expected:
                continue
        # An explicit axis is stronger than a neighboring date restriction
        # ("Monday to Sunday as columns for January through March").
        priority = 3 if full else 0
        if matches:
            prior = text[: matches[0].start()]
            following = text[matches[-1].end() :]
            if re.match(r"\s+(?:as )?columns?\b", following):
                priority = max(priority, 2)
            elif re.search(r"\bcolumns?\s*(?:for|:)?\s*$", prior):
                priority = max(priority, 1)
            if intro := re.search(r"\b(?:from|between)\s*$", prior):
                cleaned[intro.start() : intro.end()] = " " * len(intro[0])
        for m in matches:
            cleaned[m.start() : m.end()] = " " * len(m[0])
        if full:
            cleaned[full.start() : full.end()] = " " * len(full[0])
        possible.append((priority, unit, tuple(values), "".join(cleaned)))
    possible.sort(reverse=True)
    if possible and (len(possible) == 1 or possible[0][0] > possible[1][0]):
        return possible[0][1:]


def _part(field, unit):
    if unit not in _LABELS:
        raise InvalidPlan("Unknown calendar axis")
    if temporal(field.kind):
        function = "dayofweek" if unit == "weekday" else unit
        return f"{function}({field.sql})"
    if field.kind == "VARCHAR" and unit in {"month", "weekday"}:
        name = re.sub(r"[^a-z]", "", field.column.lower())
        terms = {s[:3].lower() for s in field.terms}
        if (
            unit in name
            or (unit == "weekday" and ("dayofweek" in name or "dayname" in name))
            or len(terms & set(_tokens(unit))) >= 2
        ):
            return f"lower(left(trim({field.sql}), 3))"
    if role := _calendar(field):
        if role[1] == unit:
            return field.sql
        if unit == "quarter" and role[1] == "month":
            return f"ceil({field.sql} / 3)"
    raise InvalidPlan("Unusable calendar field")


def _code(event, unit, number):
    if event.kind == "VARCHAR":
        return string(_LABELS[unit][number - 1][:3].lower())
    return str(number % 7 if unit == "weekday" else number)


@dataclass(frozen=True)
class Bucket:
    event: Field
    unit: str
    number: int
    measure: Output
    missing: str
    aggregate = True
    op = "calendar"

    def expr(self, condition=""):
        col = _part(self.event, self.unit)
        if type(self.number) is not int or not 1 <= self.number <= len(_LABELS[self.unit]):
            raise InvalidPlan("Invalid bucket")
        if not self.measure.aggregate or self.missing not in {"natural", "null", "zero"}:
            raise InvalidPlan("Invalid calendar measure")
        code = _code(self.event, self.unit, self.number)
        test = f"{col} = {code}"
        if condition:
            test += f" AND ({condition})"
        value = self.measure.expr(test)
        if self.missing == "zero":
            value = f"coalesce({value}, 0)"
        if self.missing == "null" and self.measure.op in {"count", "unique"}:
            value = f"CASE WHEN count(*) FILTER (WHERE {test}) > 0 THEN {value} END"
        return f"{value} AS {ident(_LABELS[self.unit][self.number - 1])}"


def repeated(fields, raw, question):
    """Reuse a repeated aggregate when the user specified one complete calendar axis."""
    if not (axis := _axis(question)):
        return
    unit, numbers, _ = axis
    # Partial axes need a separate decision on which groups to keep.
    if len(numbers) != len(_LABELS[unit]):
        return
    plan = next((p for p, _ in raw if isinstance(p, Plan)), None)
    if (
        not plan
        or plan.join not in {"left", "inner"}
        or plan.combine != "and"
        or any(
            (
                plan.set_op,
                plan.window,
                plan.reduce_by,
                plan.distinct,
                plan.rollup,
                plan.having,
                plan.relations,
            )
        )
        or any(t.scope != "where" for t in plan.tests)
    ):
        return
    keys, metrics = plan.outputs[: -len(numbers)], plan.outputs[-len(numbers) :]
    if (
        len(metrics) != len(numbers)
        or any(k.aggregate for k in keys)
        or not metrics[0].aggregate
        or len(set(metrics)) != 1
        or metrics[0].op not in OPS
        or metrics[0].calc != "plain"
    ):
        return
    try:
        filters = tuple(("where", t.sql()) for t in plan.tests)
    except InvalidPlan:
        return
    text = _QUOTED.sub(" ", question.casefold())
    missing = "zero" if plan.zero else "natural"
    if re.search(r"\b(?:missing|absent|empty)\b[^.;]{0,40}\bnulls?\b", text):
        missing = "null"
    path = {plan.root, *(edge.right for edge in plan.tree)}
    events = {}
    for field in fields.values():
        if field.table not in path:
            continue
        try:
            events.setdefault(_part(field, unit), field)
        except InvalidPlan:
            continue
    # A stored calendar label and a date-derived bucket can disagree.
    # Keep both available for review when the event has multiple encodings.
    tables = {t.field.table for t in plan.tests if temporal(t.field.kind) or _calendar(t.field)}
    aligned = [f for f in events.values() if f.table in tables]
    ranked = sorted(aligned or events.values(), key=lambda f: temporal(f.kind))
    for event in ranked[:4]:
        cells = tuple(Bucket(event, unit, i, metrics[0], missing) for i in numbers)
        base = replace(plan, outputs=(*keys, *cells), tests=())
        yield Report(base, filters, plan.join == "left", (), False), {"calendar_axis": unit}


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Ask for a common metric and group keys, independent of the estimated width."""
    if not trees or not fields or len(fields) > 65 or not (axis := _axis(question)):
        return
    unit, numbers, clean = axis
    calendar = {}
    for k, f in fields.items():
        try:
            calendar[k] = _part(f, unit)
        except InvalidPlan:
            continue
    if not calendar:
        return
    labels = {k: f.label for k, f in fields.items()}
    names = [_LABELS[unit][i - 1] for i in numbers]
    state = request + "\nSchema:\n" + schema.describe({f.table for f in fields.values()})
    state += "\nProposed measure columns in order: " + ", ".join(names)
    tasks = {
        "scope": (
            "Is one measure repeated across these calendar columns, and which groups should appear?",
            {
                "skip": "No, this is not the requested layout",
                "selected": "Only groups with records in the selected buckets",
                "all": "Keep all groups after shared restrictions, even if these buckets are empty",
                "left": "Keep all entities in the base table even without matching events",
            },
        ),
        "event": ("Which calendar field determines the column?", calendar),
        "keys": (
            "Number of grouping fields shown before these measures? Exclude the pivot columns.",
            count(5),
        ),
        "op": (
            "Which aggregate is repeated in each column?",
            {k: v for k, v in OPS.items() if k != "raw"},
        ),
        "arg": (
            "Which measure is aggregated separately in every bucket?",
            {"rows": "Count all records"} | labels,
        ),
        "missing": (
            "How should empty calendar cells appear?",
            {
                "natural": "Normal SQL aggregate, counts zero and other statistics NULL",
                "zero": "Replace missing values with zero",
                "null": "Explicit NULL for empty buckets including counts",
            },
        ),
        "tree": (
            "Which relationships supply these records?",
            {
                str(i): ", ".join(f"{e.left}.{a}={e.right}.{b}" for e in tree for a, b in e.pairs)
                or root
                for i, tree in enumerate(trees)
            },
        ),
    }
    items, text = periods(clean, today), clean.casefold()
    joint = composite_constraints(fields, items, text)
    for k, f in fields.items():
        options = dict.fromkeys([*joint.get(k, ()), *constraints(f, items, text)])
        if options:
            tasks["where_" + k] = (
                f"Explicit restriction on {f.label} shared by all columns? Ignore bucket names.",
                {"no": "None"} | {f"w{i}": s for i, s in enumerate(list(options)[:50])},
            )
    first = ask(client, state, tasks)
    initial = best(first)
    if initial["scope"] == "skip":
        return
    n = int(initial["keys"])
    width = n + len(numbers)
    groups = {k: Output(f) for k, f in fields.items()}
    for k, f in fields.items():
        if temporal(f.kind) and len(groups) < 180:
            groups.update({k + "_" + g: Output(f, calc=g) for g in TIME if g != "plain"})
    details = {
        f"g{i}": (
            f"Which expression forms grouping column {i + 1} of {n}?",
            {k: v.expr() for k, v in groups.items()},
        )
        for i in range(n)
    }
    ns = limits(clean)
    details["limit"] = (
        "Maximum rows to display?",
        {"no": "Unlimited"} | {k: str(v) for k, v in ns.items()},
    )
    for i in range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1):
        details[f"s{i}"] = (
            f"Final ordering key #{i}, counting {n} group keys before the calendar columns?",
            {"stop": "No further key"} | _order_options(width),
        )
    votes = {k: v for k, v in first.items() if k != "keys"} | ask(client, state, details)
    for chosen, changes in alternatives(votes, limit=32):
        mode = chosen["scope"]
        event = fields[chosen["event"]]
        metric = Output(fields.get(chosen["arg"]), chosen["op"])
        if mode == "skip" or (not metric.field and metric.op != "count"):
            continue
        if (
            metric.field
            and not numeric(metric.field.kind)
            and metric.op not in {"unique", "count", "min", "max"}
        ):
            continue
        keys = tuple(groups[chosen[f"g{i}"]] for i in range(n))
        cells = tuple(Bucket(event, unit, i, metric, chosen["missing"]) for i in numbers)
        filters = []
        if mode == "selected":
            values = ", ".join(_code(event, unit, i) for i in numbers)
            filters.append(("where", f"{_part(event, unit)} IN ({values})"))
        for k, f in fields.items():
            key = "where_" + k
            if chosen.get(key, "no") == "no":
                continue
            test = tasks[key][1][chosen[key]]
            if mode == "left" and f.table != root:
                filters.extend((f"o{j}", test) for j in range(n + 1, width + 1))
            else:
                filters.append(("where", test))
        order = _sort(chosen, width)
        if re.search(
            r"\b(?:sort|order)(?:ed)? by all (?:output )?(?:fields|columns) in order\b", text
        ):
            order = tuple((i, False) for i in range(1, width + 1))
        plan = Plan(
            root,
            tuple(trees[int(chosen["tree"])]),
            keys + cells,
            order=order,
            limit=ns.get(chosen["limit"]),
        )
        yield (
            Report(plan, tuple(filters), mode == "left", (), False),
            {"calendar_pivot": names, "choices": changes},
        )
