"""Score individual observations or entity summaries against their own distribution.

The comparison is a per-member expression. Keep that flag until projection so
a count or fraction can include partitions in which nobody passed the test.
"""

import re
from dataclasses import dataclass
from decimal import Decimal

from .algebra import COMPARISONS, InvalidPlan, Output, Plan, literal_sql, numeric
from .branches import _paths
from .choices import COMPARE, OPS, alternatives, ask, best, distinct_slots
from .literals import _QUOTED, Literal, final_limit, ranking_limits, thresholds
from .population import _factors
from .ranges import composite_constraints
from .report import DIRECTIONS, Report, _possible_outputs, _sort, constraints, periods

_DISTRIBUTION = re.compile(
    r"\b(?:percentiles?|quantiles?|quartiles?|p\d{1,2}|z[- ]?scores?|standard deviations?|peers?)\b"
    r"|\b(?:top|bottom) \d+(?:\.\d+)?\s*%"
)
_REFERENCE = re.compile(
    r"\b(?:averages?|avg|means?|medians?|maximum|minimum|totals?|sum|overall)\b"
)
_RELATIVE = re.compile(
    r"[<>%]|\b(?:above|below|exceed\w*|higher|lower|greater|less|more|fewer|"
    r"twice|double|half|times|percent(?:age)?|fraction|share|ratio|relative|compared|versus|vs|deviation|away)\b"
)
_RANK = re.compile(r"\b(?:rank\w*|top|bottom|highest|lowest|best|worst|largest|smallest)\b")
_ORDERED_PAGE = re.compile(
    r"\b(?:show|return|give|display|take|list|keep) (?:only )?(?:the )?(?:first |up to )"
    r"(?:\d{1,3}(?:,\d{3})+|\d{1,7}) (?P<label>[\w-]+(?: [\w-]+){0,2}) "
    r"in (?P<direction>ascending|descending) order[.!?]?\s*$"
)
_STATS = {"avg", "sum", "median", "min", "max"}
_MEMBER = {
    "value": "Value being compared",
    "baseline": "Peer statistic before adjustment",
    "cutoff": "Comparison threshold after adjustment",
    "difference": "Value minus the peer statistic",
    "ratio": "Value divided by peer statistic",
    "percent": "Value as a percentage of peer statistic",
    "lift": "Percent above or below peer statistic",
    "z": "Z-score relative to the peer mean",
    "position": "Rank in peer group",
    "members": "Number of members in the parent group",
    "known": "Number of non-null values in the parent group",
}
_TOTAL = {
    "matches": "Count of members satisfying comparison",
    "members": "Total count before comparison",
    "known": "Total count with a non-null value",
    "fraction": "Fraction of all members satisfying comparison",
    "percent": "Percentage of all members satisfying comparison",
    "valid_percent": "Percentage among non-null values satisfying comparison",
    "matched_sum": "Sum of qualifying values",
    "matched_avg": "Average of qualifying values",
}
_RATES = {
    "matches": "count(*) FILTER (WHERE passed)",
    "members": "count(*)",
    "known": "count(x)",
    "fraction": "count(*) FILTER (WHERE passed) / nullif(count(*), 0)",
    "percent": "100.0 * count(*) FILTER (WHERE passed) / nullif(count(*), 0)",
    "valid_percent": "100.0 * count(*) FILTER (WHERE passed) / nullif(count(x), 0)",
    "matched_sum": "sum(x) FILTER (WHERE passed)",
    "matched_avg": "avg(x) FILTER (WHERE passed)",
}


def _number(value):
    if value.kind != "number":
        raise InvalidPlan("Expected a numeric threshold")
    return literal_sql(value)


def _ordered_page(text, width):
    """A single returned attribute can name the rows in a final display cap."""
    if width != 1:
        return
    text = _QUOTED.sub(" ", text)
    match = _ORDERED_PAGE.search(text)
    if not match or re.search(r"\b(?:per|within|each|every|ties)\b", match["label"]):
        return
    # Delegate ambiguity checks (including earlier per-group qualifiers) and
    # numeric bounds to the same parser as an explicit "first N rows".
    start, end = match.span("label")
    if cap := final_limit(text[:start] + "rows" + text[end:]):
        return ((1, match["direction"] == "descending"),), cap


def _relevant(text):
    if _DISTRIBUTION.search(text):
        return True
    # A simple HAVING on an absolute amount is not a peer comparison.
    relative = re.sub(
        r"(?:[<>]=?|\b(?:above|below|higher than|lower than|greater than|less than|more than|exceed\w*))\s*[$£€]?\d+(?:\.\d+)?\b",
        "",
        text,
    )
    return _REFERENCE.search(text) and _RELATIVE.search(relative)


@dataclass(frozen=True)
class Adjustment:
    kind: str
    amount: Literal

    def sql(self):
        amount = _number(self.amount)
        if self.kind == "scale":
            return f"{amount} * baseline"
        if self.kind == "shift":
            return f"baseline + ({amount})"
        if self.kind == "sigma":
            return f"baseline + ({amount}) * spread"
        raise InvalidPlan("Unknown adjustment")


@dataclass(frozen=True)
class Bound:
    measure: str
    op: str
    amount: Literal

    def sql(self, expressions):
        if self.measure not in expressions or self.op not in COMPARISONS:
            raise InvalidPlan("Unbound comparison")
        return f"{expressions[self.measure]} {COMPARISONS[self.op]} {_number(self.amount)}"


@dataclass(frozen=True)
class Distribution:
    # Intermediate outputs are the visible and hidden dimensions followed by x.
    report: Report
    parents: tuple[Output, ...]
    statistic: str | Literal
    adjustment: Adjustment | None
    comparison: str
    columns: tuple[Output | str, ...]
    summary: bool
    order: tuple
    exclude_self: bool = False
    sample: bool = False
    parent_bound: Bound | None = None
    having: Bound | None = None
    rank: str = "rank"
    descending: bool = True
    places: int | None = None
    limit: int | None = None
    digits: int | None = None
    full_population: bool = False

    @property
    def root(self):
        return self.report.root

    @property
    def tree(self):
        return self.report.tree

    def _reference(self):
        if isinstance(self.statistic, Literal):
            q = _number(self.statistic)
            if not 0 <= Decimal(q) <= 1:
                raise InvalidPlan("Percentile outside the distribution")
            return f"quantile_cont(x, {q})"
        if self.statistic not in _STATS:
            raise InvalidPlan("Unknown reference statistic")
        return f"{self.statistic}(x)"

    def _independent(self, metric, names, inputs, event_aliases, stats):
        """Compute the peer baseline before the event join can reweight observations."""
        if (
            self.exclude_self
            or not metric.field
            or metric.op != "raw"
            or metric.calc != "plain"
            or "position" in self.columns
            or self.places
            or any(not p.field or p.field.table != metric.field.table for p in self.parents)
        ):
            raise InvalidPlan("A separate peer population requires a common source table")
        reference = Plan(metric.field.table, (), (*self.parents, metric)).sql()
        keys = [names[p] for p in self.parents]
        aliases = ", ".join([*keys, "x"])
        aggregates = [f"{expression} AS {name}" for expression, name in stats]
        projection = ", ".join([*keys, *aggregates])
        totals = f"SELECT {projection}\nFROM (\n{reference}\n) AS population({aliases})"
        if keys:
            totals += "\nGROUP BY " + ", ".join(keys)
        on = " AND ".join(f"events.{k} IS NOT DISTINCT FROM peers.{k}" for k in keys)
        values = ", ".join("peers." + name for _, name in stats)
        return (
            f"SELECT events.*, {values}\nFROM {inputs} AS events({event_aliases})\n"
            f"JOIN (\n{totals}\n) AS peers ON {on or 'TRUE'}"
        )

    def sql(self):
        *keys, metric = self.report.plan.outputs
        if any(o.aggregate for o in keys) or (
            metric.aggregate and not set(keys) - set(self.parents)
        ):
            raise InvalidPlan("Missing member identity for an aggregate")
        if metric.op not in ("count", "unique") and not (
            metric.field and numeric(metric.field.kind)
        ):
            raise InvalidPlan("Expected numeric distribution")
        names = {key: f"k{i}" for i, key in enumerate(keys)}
        if len(names) != len(keys) or not set(self.parents) <= names.keys():
            raise InvalidPlan("Invalid partition or repeated dimension")
        if not self.columns or len(set(self.columns)) != len(self.columns):
            raise InvalidPlan("Invalid projection")
        partition = ", ".join(names[o] for o in self.parents)
        spec = f"PARTITION BY {partition} " if partition else ""
        frame = (
            "ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING EXCLUDE CURRENT ROW"
            if self.exclude_self
            else ""
        )
        window = f"OVER ({(spec + frame).strip()})"
        stats = [(self._reference(), "baseline")]
        if (self.adjustment and self.adjustment.kind == "sigma") or "z" in self.columns:
            spread = "stddev_samp" if self.sample else "stddev_pop"
            stats.append((f"{spread}(x)", "spread"))
        if "z" in self.columns:
            stats.append(("avg(x)", "center"))
        windows = [f"{expr} {window} AS {name}" for expr, name in stats]
        for key, fn in (("members", "count(*)"), ("known", "count(x)"), ("total", "sum(x)")):
            if (not self.summary and key in self.columns) or (
                self.parent_bound and self.parent_bound.measure == key
            ):
                stats.append((fn, key))
                windows.append(f"{fn} OVER ({spec.strip()}) AS {key}")
        if "position" in self.columns or self.places:
            if self.rank not in {"rank", "dense_rank", "row_number"}:
                raise InvalidPlan("Unknown ranking method")
            direction = "DESC" if self.descending else "ASC"
            sort = [f"x {direction} NULLS LAST"]
            if self.rank == "row_number":
                tie = {self.columns[i - 1]: d for i, d in self.order if 1 <= i <= len(self.columns)}
                for key in dict.fromkeys((*tie, *keys)):
                    if key in names and key not in self.parents:
                        sort.append(f"{names[key]} {'DESC' if tie.get(key) else 'ASC'}")
            windows.append(
                f"CASE WHEN x IS NOT NULL THEN {self.rank}() OVER ({spec}ORDER BY {', '.join(sort)}) END AS position"
            )
        source = self.report.sql()
        aliases = ", ".join([*names.values(), "x"])
        inputs = f"(\n{source}\n)"
        if self.full_population:
            scored = self._independent(metric, names, inputs, aliases, stats)
        else:
            scored = f"SELECT *, {', '.join(windows)}\nFROM {inputs} AS members_input({aliases})"
        threshold = self.adjustment.sql() if self.adjustment else "baseline"
        if self.comparison not in COMPARISONS and self.comparison != "none":
            raise InvalidPlan("Unknown peer comparison")
        check = (
            f"x {COMPARISONS[self.comparison]} ({threshold})"
            if self.comparison != "none"
            else "TRUE"
        )
        flags = f"SELECT *, {threshold} AS cutoff, {check} AS passed\nFROM (\n{scored}\n) AS scores"
        expressions = (
            _RATES
            if self.summary
            else {
                "value": "x",
                "baseline": "baseline",
                "cutoff": "cutoff",
                "position": "position",
                "members": "members",
                "known": "known",
                "difference": "x - baseline",
                "ratio": "x / nullif(baseline, 0)",
                "percent": "100.0 * x / nullif(baseline, 0)",
                "lift": "100.0 * (x - baseline) / nullif(baseline, 0)",
                "z": "(x - center) / nullif(spread, 0)",
            }
        )
        cols, groups = [], []
        for i, key in enumerate(self.columns, 1):
            if key in names:
                cols.append(names[key])
                groups.append(str(i))
            elif key in expressions:
                expr = expressions[key]
                if self.digits is not None and key not in {
                    "members",
                    "known",
                    "matches",
                    "position",
                }:
                    expr = f"round({expr}, {int(self.digits)})"
                cols.append(expr)
            else:
                raise InvalidPlan("Unknown projection")
        sql = f"SELECT {', '.join(cols)}\nFROM (\n{flags}\n) AS compared"
        checks = [] if self.summary or self.comparison == "none" else ["passed"]
        if self.parent_bound:
            checks.append(
                self.parent_bound.sql(
                    {
                        "members": "members",
                        "known": "known",
                        "total": "total",
                        "baseline": "baseline",
                    }
                )
            )
        if self.places:
            checks.append(f"position <= {int(self.places)}")
        if checks:
            sql += "\nWHERE " + " AND ".join(checks)
        if self.summary:
            if len(groups) == len(cols):
                raise InvalidPlan("Missing final aggregate")
            if groups:
                sql += "\nGROUP BY " + ", ".join(groups)
            if self.having:
                sql += "\nHAVING " + self.having.sql(_RATES)
        if self.order:
            sql += "\nORDER BY " + ", ".join(
                f"{int(i)} {'DESC' if d else 'ASC'}" for i, d in self.order
            )
        if self.limit:
            sql += f"\nLIMIT {int(self.limit)}"
        return sql


def _quantiles(text):
    values = []
    for raw in re.findall(
        r"\b(\d{1,3}(?:\.\d+)?)(?:st|nd|rd|th)?\s*(?:percentile|% quantile)\b|\bp(\d{1,2})\b", text
    ):
        values.append(Decimal(raw[0] or raw[1]) / 100)
    for side, raw in re.findall(r"\b(top|bottom) (\d{1,3}(?:\.\d+)?)\s*%", text):
        tail = Decimal(raw) / 100
        values.append(1 - tail if side == "top" else tail)
    for side, q in (("first|lower|bottom", "0.25"), ("third|upper|top", "0.75")):
        if re.search(rf"\b(?:{side}) quartile\b", text):
            values.append(Decimal(q))
    return {
        f"q{i}": Literal(f"Continuous quantile {q}", "number", format(q, "f"))
        for i, q in enumerate(dict.fromkeys(values))
        if 0 <= q <= 1
    }


def _adjustments(items, text):
    options = {v.label: Adjustment("scale", v) for v in _factors(items, text).values()}
    sigma = "standard deviation" in text
    nums = [
        Decimal(v.value)
        for v in items
        if v.kind == "number" and "%" not in v.label and "percent" not in v.label.casefold()
    ]
    if sigma:
        nums.insert(0, Decimal(1))
    for n in list(dict.fromkeys(nums))[:8]:
        if n <= 0:
            continue
        for sign in (1, -1):
            label = f"Reference {'plus' if sign > 0 else 'minus'} {n}" + (
                " standard deviations" if sigma else " units"
            )
            options[label] = Adjustment(
                "sigma" if sigma else "shift", Literal(label, "number", format(n * sign, "f"))
            )
    return {f"a{i}": v for i, v in enumerate(options.values())}


def _bounds(text, targets):
    result = {}
    for op, amount in thresholds(text):
        for key in targets:
            if key == "fraction" and Decimal(amount.value) > 1:
                continue
            label = f"{targets[key]} {COMPARISONS[op]} {amount.value}"
            result[label] = Bound(key, op, amount)
    return {f"b{i}": v for i, v in enumerate(result.values()) if i < 40}, {
        "none": "No extra threshold"
    } | {f"b{i}": label for i, label in enumerate(result) if i < 40}


def _layout(fields, trees, root, items, text, labels, quantiles):
    refs = {k: OPS[k] for k in OPS if k in _STATS} | {k: v.label for k, v in quantiles.items()}
    tasks = {
        "mode": (
            "Is a comparison against a distribution needed? A member can be a row or a per-entity summary.",
            {
                "skip": "No distribution comparison",
                "detail": "Return the individual members, possibly filtered or ranked",
                "summary": "Summarize members passing the comparison, including counts or fractions",
            },
        ),
        "metric": (
            "Which field supplies the member value x? It will be compared to other values of x.",
            {k: f.label for k, f in fields.items()} | {"rows": "Count records per member"},
        ),
        "op": (
            "How is one value x obtained before the peer comparison? Use raw if each row is a member. Do not choose the peer statistic here.",
            OPS,
        ),
        "entity": (
            "If x is aggregated per member, what key identifies each member inside the parent? Include hidden identifiers.",
            {"none": "No extra member key"} | labels,
        ),
        "parent": (
            "What is the peer population? Choose the field that must match between members, ignoring final result grouping.",
            {"all": "All members"} | labels,
        ),
        "parent2": (
            "Is a second, different matching field required? Ignore member identifiers.",
            {"none": "No second partition field"} | labels,
        ),
        "reference": (
            "Which statistic across member values is the comparison based on? For share of a total choose sum.",
            refs,
        ),
        "comparison": (
            "How must x compare to the adjusted reference in order to qualify? Ignore separate thresholds.",
            {"none": "Only display comparisons, no test"} | COMPARE,
        ),
        "tree": (
            "Which join roles supply the observations?",
            {
                str(i): ", ".join(f"{e.left}.{a}={e.right}.{b}" for e in tree for a, b in e.pairs)
                or root
                for i, tree in enumerate(trees)
            },
        ),
    }
    if re.search(
        r"\b(?:other|others|exclude|excluding|except|remaining|itself|rest|peers?)\b", text
    ):
        tasks["exclude"] = (
            "Is the member itself excluded when calculating the reference?",
            {"no": "Include the current member", "yes": "Only other members"},
        )
    if "deviation" in text or re.search("z[- ]?score", text):
        tasks["spread"] = (
            "Which standard deviation?",
            {"population": "Population", "sample": "Sample"},
        )
    joint = composite_constraints(fields, items, text)
    for key, field in fields.items():
        opts = dict.fromkeys([*joint.get(key, ()), *constraints(field, items, text)])
        if opts:
            tasks["where_" + key] = (
                f"Which restriction applies to {field.label} before measuring any members? Exclude group thresholds, ranks and the comparison itself.",
                {"none": "No restriction"} | {f"v{i}": v for i, v in enumerate(list(opts)[:50])},
            )
    return tasks


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Bounded comparison, per-parent ranking and conditional cohort aggregation."""
    text = question.casefold()
    if not trees or not fields or len(fields) > 55 or not _relevant(text):
        return
    if shape["width"] == "many" or not 1 <= int(shape["width"]) <= 32:
        return
    width = int(shape["width"])
    items = periods(question, today)
    raw = [Output(f) for f in fields.values()]
    buckets = [
        o
        for f in fields.values()
        for o in _possible_outputs([f], [], text)
        if not o.aggregate and o.calc != "plain"
    ]
    dimensions = {f"d{i}": o for i, o in enumerate((raw + buckets)[:120])}
    labels = {k: v.expr() for k, v in dimensions.items()}
    quantiles = _quantiles(text)
    tasks = _layout(fields, trees, root, items, text, labels, quantiles)
    state = request + "\n" + schema.describe({f.table for f in fields.values()})
    votes = ask(client, state, tasks)
    first = best(votes)
    if first["mode"] == "skip":
        return
    summary = first["mode"] == "summary"
    metric = Output(
        fields.get(first["metric"]), first["op"] if first["metric"] != "rows" else "count"
    )
    state += f"\nOne member's value x = {metric.expr()}. Reference = {tasks['reference'][1][first['reference']]} over {tasks['parent'][1][first['parent']]}. Test x: {tasks['comparison'][1][first['comparison']]}."
    menu = labels | (_TOTAL if summary else _MEMBER)
    slots = {
        f"out{i}": (
            f"Final column #{i} of {width} in requested order. For x itself choose the compared value.",
            menu,
        )
        for i in range(1, width + 1)
    }
    if (
        metric.op == "raw"
        and metric.field
        and (metric.field.table != root or re.search(r"\b(?:all|overall|entire|global)\b", text))
    ):
        slots["population"] = (
            f"Which rows should contribute to the reference statistic for {metric.field.label}? Distinguish all entities from their frequency in matched events.",
            {
                "observed": "Use only the report rows after joining and filtering",
                "full": f"Use every record in {metric.field.table} once, even records not involved in the requested events. Match the partition fields.",
            },
        )
    shifts = _adjustments(items, text)
    slots["shift"] = (
        "What adjustment scales or shifts the threshold? Distinguish percent OF from percent ABOVE.",
        {"none": "Use the unmodified reference"} | {k: s.amount.label for k, s in shifts.items()},
    )
    parent_bounds, parent_options = _bounds(
        text,
        {
            "members": "Total parent member count",
            "known": "Non-null member count",
            "total": "Parent sum",
            "baseline": "Peer statistic",
        },
    )
    slots["size"] = (
        "Is a separate threshold imposed on the whole parent before filtering members?",
        parent_options,
    )
    places = ranking_limits(question, shape.get("row_limit"))
    maxima = {"one": "One winner"} | {k: str(n) for k, n in places.items() if n != 1}
    if _RANK.search(text) and not shape.get("row_limit"):
        slots["limit"] = (
            "Is there a global cutoff after final sorting? Exclude top N within each peer group.",
            {"none": "No global limit"} | maxima,
        )
    if summary:
        bounds, options = _bounds(
            text, {"matches": "Count passing", "fraction": "Fraction passing"}
        )
        slots["having"] = (
            "Is there a threshold on the number or fraction passing? Ignore the threshold on x.",
            options,
        )
    elif _RANK.search(text):
        slots["places"] = (
            "How many places are kept within each peer group? Ignore the display limit.",
            {"none": "No within-group cutoff"} | maxima,
        )
        slots["rank"] = (
            "What ranking is required?",
            {
                "rank": "Rank with ties and gaps",
                "dense_rank": "Rank distinct values",
                "row_number": "Sequential positions, breaking ties",
            },
        )
        slots["direction"] = (
            "How should x be ranked?",
            {"desc": "Largest first", "asc": "Smallest first"},
        )
    if re.search(r"\b(?:decimal|round|precision)", text):
        slots["round"] = (
            "Decimal places requested for final numeric results?",
            {"none": "No rounding"} | {str(i): str(i) for i in range(9)},
        )
    details = distinct_slots(
        ask(client, state, slots), (f"out{i}" for i in range(1, width + 1))
    )
    if shape.get("sorts") not in ("0", 0):
        selection = best(details)
        order_opts = {
            f"{i}{d}": f"{i}. {menu[selection[f'out{i}']]} {direction}"
            for i in range(1, width + 1)
            for d, direction in DIRECTIONS.items()
        }
        details.update(
            ask(
                client,
                state,
                {
                    f"s{i}": (
                        f"Final sort key #{i}, including tie breaks?",
                        {"stop": "No more sorting"} | order_opts,
                    )
                    for i in range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1)
                },
            )
        )
    proposals = {k: v for k, v in votes.items() if k != "mode"} | details
    page = _ordered_page(text, width)
    for chosen, changes in alternatives(proposals, limit=40):
        value = Output(
            fields.get(chosen["metric"]), chosen["op"] if chosen["metric"] != "rows" else "count"
        )
        codes = [chosen[f"out{i}"] for i in range(1, width + 1)]
        columns = tuple(
            "value" if not summary and dimensions.get(code) == value else dimensions.get(code, code)
            for code in codes
        )
        parents = tuple(
            dict.fromkeys(
                dimensions[chosen[k]] for k in ("parent", "parent2") if chosen[k] in dimensions
            )
        )
        entity = dimensions.get(chosen["entity"]) if value.aggregate else None
        if value.aggregate and value.field and value.op not in ("count", "unique"):
            # Adding a raw operand to GROUP BY splits a member's statistic
            # into one per distinct reading. It can only be a key when the
            # requested entity or parent independently requires that grain.
            operand = Output(value.field)
            if operand in columns and operand not in parents and operand != entity:
                continue
        keys = [*parents, *(c for c in columns if isinstance(c, Output))]
        if entity:
            keys.append(entity)
        if value in keys:
            continue
        outputs = (*dict.fromkeys(keys), value)
        used = {o.field.table for o in outputs if o.field}
        filters = []
        for k, v in chosen.items():
            if k.startswith("where_") and v != "none":
                used.add(fields[k[6:]].table)
                filters.append(("where", tasks[k][1][v]))
        plan = Plan(root, tuple(trees[int(chosen["tree"])]), outputs)
        for source in dict.fromkeys([root, value.field.table if value.field else root]):
            paths = _paths(schema, plan, source)
            if used <= paths.keys():
                edges = tuple(dict.fromkeys(e for t in sorted(used) for e in paths[t]))
                break
        else:
            continue
        report = Report(Plan(source, edges, outputs), tuple(filters), False, (), False)
        counts = {"one": 1} | places
        ranking = chosen.get("rank", "rank")
        if shape.get("include_ties") and ranking == "row_number":
            ranking = "rank"
        order, limit = page or (_sort(chosen, width), counts.get(chosen.get("limit")))
        yield (
            Distribution(
                report,
                parents,
                quantiles.get(chosen["reference"], chosen["reference"]),
                shifts.get(chosen["shift"]),
                chosen["comparison"],
                columns,
                summary,
                order,
                exclude_self=chosen.get("exclude") == "yes",
                sample=chosen.get("spread") == "sample",
                parent_bound=parent_bounds.get(chosen["size"]),
                having=bounds.get(chosen["having"]) if summary else None,
                rank=ranking,
                descending=chosen.get("direction") != "asc",
                places=counts.get(chosen.get("places")),
                limit=limit,
                digits=int(chosen["round"]) if chosen.get("round", "none") != "none" else None,
                full_population=chosen.get("population") == "full",
            ),
            {"peers": changes},
        )
