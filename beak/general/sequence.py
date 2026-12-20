"""Typed event windows. Select ordered records first, then count or summarize pairs."""

import re
from dataclasses import dataclass, replace

from beak.periods import _PERIOD

from .algebra import (
    AGGREGATES,
    COMPARISONS,
    GRAINS,
    Field,
    InvalidPlan,
    Plan,
    ident,
    literal_sql,
    numeric,
    temporal,
)
from .choices import COMPARE, OPS, alternatives, ask, best
from .literals import _QUOTED, Literal, limits
from .report import _order_options, _sort, constraints, periods

_SEQUENCE = re.compile(
    r"\b(?:next|previous|subsequent|preceding|prior|following|consecutive|successive|"
    r"adjacent|lead|lag|gaps?|elapsed|durations?|intervals?|time between|time until|how long|time difference|"
    r"first|last|earliest|latest|oldest|newest|most recent|within|followed by|"
    r"seconds?|minutes?|hours?|milliseconds?)\b",
    re.IGNORECASE,
)
_UNITS = {
    "millisecond": 1_000,
    "second": 1_000_000,
    "minute": 60_000_000,
    "hour": 3_600_000_000,
    "day": 86_400_000_000,
    "week": 604_800_000_000,
}
_COUNTS = {
    "rows": "Count all eligible records (denominator)",
    "matches": "Count qualifying records (numerator)",
    "fraction": "Qualifying fraction of records (0 to 1)",
    "percent": "Qualifying percent of records (0 to 100)",
    "entities": "Count distinct eligible entities",
    "matched_entities": "Count distinct entities with a qualifying record",
    "entity_fraction": "Qualifying fraction of distinct entities (0 to 1)",
    "entity_percent": "Qualifying percent of distinct entities (0 to 100)",
}


@dataclass(frozen=True)
class Column:
    kind: str
    field: Field | None = None
    op: str = "raw"
    grain: str | None = None

    @property
    def aggregate(self):
        return self.kind in _COUNTS or self.op in AGGREGATES


@dataclass(frozen=True)
class Sequence:
    plan: Plan
    columns: tuple[Column, ...]
    event: Field
    entity: Field | None = None
    tie: Field | None = None
    tie_desc: bool = False
    peer: str = "next"
    position: str = "all"
    presence: str = "any"
    start: Field | None = None
    end: Field | None = None
    unit: str = "day"
    # Only predicates enumerated by report.constraints can be selected.
    filters: tuple[tuple[str, str], ...] = ()
    threshold: tuple[Column, str, Literal] | None = None
    compare: tuple[Field, str] | None = None

    @property
    def root(self):
        return self.plan.root

    @property
    def tree(self):
        return self.plan.tree

    def sql(self):
        if not temporal(self.event.kind) or self.unit not in _UNITS:
            raise InvalidPlan("Invalid event time or duration unit")
        partition = "PARTITION BY " + self.entity.sql + " " if self.entity else ""
        sort = [(self.event, False)]
        if self.tie and self.tie != self.event:
            sort.append((self.tie, self.tie_desc))

        def window(reverse=False, full=False):
            keys = ", ".join(f.sql + (" DESC" if desc != reverse else " ASC") for f, desc in sort)
            frame = " ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING" if full else ""
            return f"OVER ({partition}ORDER BY {keys}{frame})"

        # Computations used in SELECT and in restrictions share an inner column.
        inner = {}

        def project(expr, role="current"):
            return inner.setdefault(expr, f"{role}_{len(inner)}")

        def other(expr):
            function = {
                "next": "lead",
                "previous": "lag",
                "first": "first_value",
                "last": "last_value",
            }.get(self.peer)
            if not function:
                raise InvalidPlan("Missing neighboring event")
            return project(
                f"{function}({expr}) {window(full=self.peer in ('first', 'last'))}", self.peer
            )

        def pair(left, right):
            if self.peer == "row":
                return project(left.sql), project(right.sql)
            if self.peer in {"previous", "first"}:
                return other(left.sql), project(right.sql)
            return project(left.sql), other(right.sql)

        def value(col):
            field = col.field
            if col.kind == "elapsed":
                start, end = self.start or self.event, self.end or self.event
                if (
                    not temporal(start.kind)
                    or not temporal(end.kind)
                    or (start == end and self.peer == "row")
                ):
                    raise InvalidPlan("Duration needs two timestamps")
                a, b = pair(start, end)
                # Count elapsed microseconds rather than crossed hour/minute boundaries.
                return f"(date_diff('microseconds', {a}, {b}) / {_UNITS[self.unit]})"
            if field is None:
                raise InvalidPlan("Missing event value")
            if col.kind in {"current", "peer"}:
                expr = project(field.sql) if col.kind == "current" else other(field.sql)
                if col.grain is not None:
                    if not temporal(field.kind) or col.grain not in GRAINS:
                        raise InvalidPlan("Invalid calendar grouping")
                    expr = f"CAST(date_trunc('{col.grain}', {expr}) AS DATE)"
                return expr
            if col.kind == "delta" and numeric(field.kind) and self.peer != "row":
                a, b = pair(field, field)
                return f"({b} - {a})"
            raise InvalidPlan("Unsupported event value")

        before, eligible, qualifying = [], [], []
        for scope, expr in self.filters:
            if scope == "input":
                before.append(expr)
            elif scope == "anchor":
                eligible.append(project(expr))
            elif scope == "current":
                qualifying.append(project(expr))
            elif scope == "peer":
                qualifying.append(other(expr))
            else:
                raise InvalidPlan("Unsupported event restriction")
        if self.position != "all":
            if self.position not in {"first", "last"}:
                raise InvalidPlan("Unknown event position")
            if (self.position, self.peer) in {("first", "previous"), ("last", "next")} and any(
                c.kind in {"elapsed", "peer", "delta"} for c in self.columns
            ):
                raise InvalidPlan("Endpoint restriction would make every paired value null")
            rank = project("row_number() " + window(reverse=self.position == "last"), "position")
            eligible.append(rank + " = 1")
        if self.presence not in {"any", "paired", "missing"}:
            raise InvalidPlan("Unknown neighboring record policy")
        if self.presence != "any":
            if self.peer in ("first", "last"):
                n = project(f"count(*) OVER ({partition.strip()})")
                eligible.append(n + (" > 1" if self.presence == "paired" else " = 1"))
            else:
                eligible.append(
                    other("1") + (" IS NOT NULL" if self.presence == "paired" else " IS NULL")
                )
        if self.threshold:
            col, op, limit = self.threshold
            if op not in COMPARISONS or limit.kind != "number":
                raise InvalidPlan("Invalid pair threshold")
            qualifying.append(f"{value(col)} {COMPARISONS[op]} {literal_sql(limit)}")
        if self.compare:
            field, op = self.compare
            if op not in COMPARISONS or self.peer == "row":
                raise InvalidPlan("Invalid event comparison")
            a, b = pair(field, field)
            qualifying.append(f"{b} {COMPARISONS[op]} {a}")
        condition = " AND ".join(qualifying)
        conditional = any(
            c.kind in _COUNTS and c.kind not in {"rows", "entities"} for c in self.columns
        )
        if (
            conditional
            and not condition
            and self.presence == "any"
            and self.peer in {"previous", "next"}
        ):
            condition = other("1") + " IS NOT NULL"
        if not conditional:
            eligible.extend(qualifying)

        def expression(col):
            if col.kind in _COUNTS:
                distinct = col.kind in {
                    "entities",
                    "matched_entities",
                    "entity_fraction",
                    "entity_percent",
                }
                if distinct and not self.entity:
                    raise InvalidPlan("Distinct entity count needs a partition key")
                arg = "DISTINCT " + project(self.entity.sql) if distinct else "*"
                total = f"count({arg})"
                if col.kind in {"rows", "entities"}:
                    return total
                if not condition:
                    raise InvalidPlan("Missing qualification condition")
                hits = total + f" FILTER (WHERE {condition})"
                if col.kind in {"matches", "matched_entities"}:
                    return hits
                scale = "100.0" if col.kind.endswith("percent") else "1.0"
                return f"{scale} * {hits} / nullif({total}, 0)"
            expr = value(col)
            if col.op == "raw":
                return expr
            if col.op not in AGGREGATES:
                raise InvalidPlan("Unknown event statistic")
            return f"count(DISTINCT {expr})" if col.op == "unique" else f"{col.op}({expr})"

        outputs = [expression(c) for c in self.columns]
        if not outputs or len(outputs) != len(set(outputs)):
            raise InvalidPlan("Missing or repeated sequence columns")
        if not inner:
            project("1")
        projections = ", ".join(f"{expr} AS {name}" for expr, name in inner.items())
        sql = f"SELECT {', '.join(outputs)}\nFROM (SELECT {projections}\nFROM {ident(self.root)}"
        for edge in self.tree:
            keys = " AND ".join(
                f"{ident(edge.left)}.{ident(a)} = {ident(edge.right)}.{ident(b)}"
                for a, b in edge.pairs
            )
            sql += f"\nJOIN {ident(edge.right)} ON {keys}"
        if before:
            sql += "\nWHERE " + " AND ".join(before)
        sql += ") AS events"
        if eligible:
            sql += "\nWHERE " + " AND ".join(eligible)
        groups = [i for i, c in enumerate(self.columns, 1) if not c.aggregate]
        if groups and len(groups) < len(outputs):
            sql += "\nGROUP BY " + ", ".join(map(str, groups))
        if groups:
            order = list(self.plan.order)
            order.extend((i, False) for i in groups if not any(k == i for k, _ in order))
            sql += "\nORDER BY " + ", ".join(
                f"{int(i)} {'DESC' if desc else 'ASC'}" for i, desc in order
            )
            if self.plan.limit:
                sql += f"\nLIMIT {int(self.plan.limit)}"
        return sql


def _tasks(fields, dates, trees, items, text, width):
    cols = {k: f.label for k, f in fields.items()}
    tasks = {
        "peer": (
            "How are the two observations related? The current row is the anchor of the report.",
            {
                "row": "Both timestamps or values on the SAME row, or one record per entity",
                "next": "The immediately following event in chronological order",
                "previous": "The immediately preceding event",
                "last": "Last event in the entire sequence paired with an earlier anchor",
                "first": "First event in the entire sequence paired with a later anchor",
                "bounds": "Compare FIRST AND LAST events in each sequence, one anchor per entity",
            },
        ),
        "event": ("Timestamp establishing chronological event order?", dates),
        "entity": (
            "Which column identifies an entity whose events form one sequence? Ignore final grouping fields.",
            {"none": "All events in one sequence"} | cols,
        ),
        "tie": (
            "Explicit secondary tie-breaking field among simultaneous events?",
            {"none": "None requested"} | cols,
        ),
        "position": (
            "Restrict to an endpoint ONLY? A request to keep unmatched events still uses all rows.",
            {
                "all": "All anchor events including first or last",
                "first": "First event only",
                "last": "Last event only",
            },
        ),
        "presence": (
            "Which anchor records enter the eligible population BEFORE checking outcomes? Keep unmatched anchors in denominators unless explicitly excluded.",
            {
                "any": "Every eligible row, even with no neighbor",
                "paired": "Only rows with a neighbor",
                "missing": "Only rows without a neighbor",
            },
        ),
        "start": (
            "Earlier timestamp field for elapsed time, including end of prior event for gaps?",
            dates,
        ),
        "end": (
            "Later timestamp field for elapsed time, including start of following event for gaps?",
            dates,
        ),
        "unit": ("Unit for elapsed time or gap threshold?", {u: u.title() + "s" for u in _UNITS}),
        "tree": (
            "Join path for event attributes?",
            {
                str(i): ", ".join(f"{e.left}.{a} -> {e.right}.{b}" for e in t for a, b in e.pairs)
                or "One table"
                for i, t in enumerate(trees)
            },
        ),
    }
    types = {
        "current": "Anchor event field, including group labels",
        "peer": "Field of the neighboring event",
        "elapsed": "Elapsed time or duration",
        "delta": "Numeric field change, later minus earlier",
    } | _COUNTS
    for i in range(1, width + 1):
        name = f"final column #{i} of {width}, in requested order, including labels"
        tasks[f"type{i}"] = (
            f"What is {name}? Use rows for a simple count, matches only for a conditional numerator.",
            types,
        )
        tasks[f"arg{i}"] = (
            f"Underlying field of {name}, ignoring time calculations and row counts?",
            cols,
        )
        tasks[f"op{i}"] = (
            f"Operation applied to {name} after the pair or duration is computed? Use raw for grouping labels or details.",
            OPS,
        )
    numbers = {f"n{i}": v for i, v in enumerate(items) if v.kind == "number"}
    if re.search(r"\ban?\s+(?:millisecond|second|minute|hour|day|week)\b", text):
        numbers["unit"] = Literal("One unit", "number", "1")
    if numbers:
        tasks["test"] = (
            "Is a calculated value subject to a numerical cutoff?",
            {"none": "No", "elapsed": "Duration or gap", "delta": "Change in a numeric field"},
        )
        tasks["bound"] = (
            "Threshold on that calculated value?",
            {k: v.label for k, v in numbers.items()},
        )
        tasks["operator"] = (
            "How does the calculated value compare with the cutoff? Within means at most.",
            COMPARE,
        )
        tasks["difference"] = ("Which field changes for that cutoff?", cols)
    if re.search(
        r"\b(?:different|same|equal|match\w*|higher|lower|greater|more|less|larger|smaller|increased|decreased|changed|unchanged)\b",
        text,
    ):
        tasks["compare"] = (
            "Which column must satisfy an explicit comparison across two rows? Exclude the partition key, timestamp order, literal cutoffs and projected changes.",
            {"none": "No explicit comparison"} | cols,
        )
        tasks["comparison"] = ("How should the later field compare with the earlier one?", COMPARE)
    available = {}
    for k, f in fields.items():
        tests = list(dict.fromkeys(constraints(f, items, text)))[:65]
        if tests:
            available[k] = {f"v{i}": test for i, test in enumerate(tests)}
            tasks["filter_" + k] = (
                f"Any explicit condition on {f.label} for the input sequence or anchor? Ignore neighboring outcomes, gap thresholds and ordering.",
                {"none": "No"} | available[k],
            )
    return tasks, available, numbers


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Propose type-checked pair calculations for the shared bind and intent review."""
    dates = {k: f.label for k, f in fields.items() if temporal(f.kind)}
    # An ordinary time range such as 'last month' is not an event sequence.
    if not dates or not trees or not _SEQUENCE.search(_PERIOD.sub(" ", _QUOTED.sub(" ", question))):
        return
    width = int(shape["width"])
    if not 1 <= width <= 9:
        return
    state = request + "\n" + schema.describe({f.table for f in fields.values()})
    tasks, available, numbers = _tasks(
        fields, dates, trees, periods(question, today), question.casefold(), width
    )
    votes = ask(client, state, tasks)
    initial = best(votes)
    detail = {}
    for i in range(1, width + 1):
        if initial[f"arg{i}"] in dates and initial[f"type{i}"] in {"current", "peer"}:
            detail[f"grain{i}"] = (
                f"Is the timestamp in output #{i} a calendar grouping? Ignore date filters and elapsed time units.",
                {"none": "Original timestamp"} | {k: f"Calendar {k}" for k in sorted(GRAINS)},
            )
    if initial["peer"] in {"first", "last", "bounds"}:
        for i in range(1, width + 1):
            detail[f"side{i}"] = (
                f"For the comparison of endpoints, identify the role of final column #{i} of {width}. Ignore provisional operations. Min and max are different from first and last.",
                {
                    "label": "Identifier or grouping label",
                    "first": "Value at first event",
                    "last": "Value at last event",
                    "elapsed": "Elapsed time from first to last",
                    "delta": "Last value minus first value",
                    "other": "Other operation",
                },
            )
    predicates = {}
    for k, tests in available.items():
        pick = initial["filter_" + k]
        if pick != "none":
            predicates[k] = tests[pick]
            detail["scope_" + k] = (
                f"When should {tests[pick]} apply?",
                {
                    "input": "Before ordering, changing the sequence of events",
                    "anchor": "Only to anchor rows after computing the window",
                    "current": "As a qualifying outcome for conditional counts or rates",
                    "none": "This restriction was not requested",
                },
            )
    peer_options = [t for values in available.values() for t in values.values()]
    if peer_options and initial["peer"] != "row":
        detail["neighbor"] = (
            "Which explicit condition must the paired event satisfy? Ignore anchor and input filters.",
            {"none": "No such condition"} | {f"p{i}": s for i, s in enumerate(peer_options[:180])},
        )
    if initial["tie"] != "none":
        detail["tie_desc"] = (
            "Which direction breaks timestamp ties?",
            {"asc": "Ascending", "desc": "Descending"},
        )
    for i in range(1, min(width, max(1, int(shape.get("sorts", 0)))) + 1):
        detail[f"s{i}"] = (
            f"Final output sort column and direction #{i} in requested display order? Ignore the window order.",
            {"stop": "None"} | _order_options(width),
        )
    ns = limits(question)
    if ns:
        detail["limit"] = (
            "Requested maximum number of output rows? Exclude duration thresholds.",
            {"none": "All rows"} | {k: str(n) for k, n in ns.items()},
        )
    review = state + "\nProposed event relationship: " + tasks["peer"][1][initial["peer"]]
    votes.update(ask(client, review, detail))
    vary = {k: v for k, v in votes.items() if not k.startswith("filter_")}
    for i in range(1, width + 1):
        if initial[f"type{i}"] in _COUNTS:
            vary.pop(f"arg{i}", None)
            vary.pop(f"op{i}", None)
    for variants, changes in alternatives(vary, limit=45):
        chosen = initial | variants
        peer, position = chosen["peer"], chosen["position"]
        if peer == "bounds":
            peer, position = "last", "first"
        cols = []
        for i in range(1, width + 1):
            kind, op = chosen[f"type{i}"], chosen[f"op{i}"]
            side = chosen.get(f"side{i}", "other")
            if side != "other" and peer in ("first", "last"):
                kind = (
                    ("peer" if side == peer else "current")
                    if side in {"first", "last", "label"}
                    else side
                )
                op = "raw"
            grain = chosen.get(f"grain{i}", "none")
            cols.append(
                Column(kind, fields[chosen[f"arg{i}"]], op, None if grain == "none" else grain)
            )
        filters = [
            (chosen["scope_" + k], v)
            for k, v in predicates.items()
            if chosen["scope_" + k] != "none"
        ]
        if chosen.get("neighbor", "none") != "none":
            filters.append(("peer", detail["neighbor"][1][chosen["neighbor"]]))
        threshold = None
        if chosen.get("test", "none") != "none":
            threshold = (
                Column(chosen["test"], fields[chosen["difference"]]),
                chosen["operator"],
                numbers[chosen["bound"]],
            )
        compare = (
            None
            if chosen.get("compare", "none") in {"none", chosen["entity"]}
            else (fields[chosen["compare"]], chosen["comparison"])
        )
        tree = tuple(trees[int(chosen["tree"])])
        plan = Plan(root, tree, (), order=_sort(chosen, width), limit=ns.get(chosen.get("limit")))
        sequence = Sequence(
            plan,
            tuple(cols),
            fields[chosen["event"]],
            fields.get(chosen["entity"]),
            fields.get(chosen["tie"]),
            chosen.get("tie_desc") == "desc",
            peer,
            position,
            chosen["presence"],
            fields[chosen["start"]],
            fields[chosen["end"]],
            chosen["unit"],
            tuple(filters),
            threshold,
            compare,
        )
        yield sequence, {"sequence": changes}
        if compare:
            yield replace(sequence, compare=None), {"sequence": changes | {"compare": "none"}}
        if position != "all" and peer in {"previous", "next"}:
            yield replace(sequence, position="all"), {"sequence": changes | {"position": "all"}}
