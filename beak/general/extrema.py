"""Bounded search for tied maxima/minima and independently qualified groups."""

import re
from dataclasses import dataclass, replace
from itertools import islice

from beak.general.algebra import COMPARISONS, InvalidPlan, Output, Plan, Test, literal_sql, numeric
from beak.general.choices import alternatives, ask, best
from beak.general.literals import Literal, ranking_limits
from beak.general.report import Report, _possible_outputs, _sort, constraints, periods

_EXTREME = re.compile(
    r"\b(?:top|bottom|highest|lowest|largest|smallest|greatest|maximum|minimum|most|least|"
    r"fewest|best|worst|latest|earliest|newest|oldest|longest|shortest|ties|tied|winners?)\b",
    re.IGNORECASE,
)
_THRESHOLD = re.compile(
    r"\b(?:at least|at most|minimum of|maximum of|more than|less than|fewer than|"
    r"above|below|over|under|exceed\w*|exactly|no more than)\b|[<>]=?",
    re.IGNORECASE,
)
_REPEATED = re.compile(r"\b(?:twice|multiple|more than once|at least two)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Extrema:
    plan: Plan
    where: tuple[str, ...]
    having: tuple[tuple[Output, str, Literal], ...]
    any_threshold: bool
    grain: tuple[Output, ...]
    partition: tuple[Output, ...]
    score: Output | None
    descending: bool
    places: int
    dense: bool

    @property
    def root(self):
        return self.plan.root

    @property
    def tree(self):
        return self.plan.tree

    def sql(self):
        visible = self.plan.outputs
        if not visible or len(set(visible)) != len(visible):
            raise InvalidPlan("Repeated or empty projection")
        if not self.score and not self.having:
            raise InvalidPlan("No extrema or qualifying thresholds")
        hidden = [*self.grain, *self.partition, *(metric for metric, _, _ in self.having)]
        if self.score:
            hidden.append(self.score)
        columns = tuple(dict.fromkeys((*visible, *hidden)))
        grouped = any(col.aggregate for col in columns)
        if self.score and self.score.aggregate != grouped:
            raise InvalidPlan("Ranking a raw field in a grouped report")
        if grouped and not any(not col.aggregate for col in columns):
            raise InvalidPlan("A comparison of groups requires a key")
        if any(c.aggregate for c in (*self.partition, *self.grain)):
            raise InvalidPlan("Grouping and partitioning require dimensions")
        if self.score in self.partition:
            raise InvalidPlan("Partitioning by the ranked value would tie every row")
        # The selected grain can include a key not requested in the final result.
        # Thresholds and ranking metrics likewise need not occupy output positions.
        inner = replace(self.plan, outputs=columns, order=(), limit=None, distinct=False)
        filters = tuple(("where", condition) for condition in self.where)
        source = Report(inner, filters, inner.join == "left", (), False).sql()
        if self.having:
            tests = []
            for target, cmp, val in self.having:
                if not target.aggregate or val.kind != "number":
                    raise InvalidPlan("Expected a numeric group threshold")
                field = target.field or next(c.field for c in columns if c.field)
                tests.append(Test(field, cmp, val, "having").sql(target.expr()))
            source += "\nHAVING " + (" OR " if self.any_threshold else " AND ").join(tests)

        aliases = {col: f"v{i}" for i, col in enumerate(columns, 1)}
        projection = ", ".join(aliases[col] for col in visible)
        distinct = "DISTINCT " if self.plan.distinct else ""
        sql = f"SELECT {distinct}{projection}\nFROM (\n{source}\n) AS eligible({', '.join(aliases.values())})"
        if self.score:
            # Never include display tie-breakers in the peer definition.
            metric = aliases[self.score]
            spec = ""
            if self.partition:
                keys = ", ".join(dict.fromkeys(aliases[k] for k in self.partition))
                spec = f"PARTITION BY {keys} "
            direction = "DESC" if self.descending else "ASC"
            method = "dense_rank" if self.dense else "rank"
            sql += f"\nWHERE {metric} IS NOT NULL"
            sql += f"\nQUALIFY {method}() OVER ({spec}ORDER BY {metric} {direction}) <= {int(self.places)}"
        order = list(self.plan.order)
        seen = {i for i, _ in order}
        order.extend((i, False) for i in range(1, len(visible) + 1) if i not in seen)
        sql += "\nORDER BY " + ", ".join(
            f"{int(i)} {'DESC' if desc else 'ASC'}" for i, desc in order
        )
        return sql


def _bounds(items, text):
    numbers = [v for v in items if v.kind == "number"]
    if _REPEATED.search(text) and not any(v.value == "2" for v in numbers):
        numbers.insert(0, Literal("Two occurrences", "number", "2"))
    if re.search(r"\b(?:zero|positive|negative|non-negative|nonzero|nonnegative)\b", text):
        numbers.append(Literal("zero", "number", "0"))
    pairs = [(op, value) for value in numbers[:15] for op in COMPARISONS]
    return {f"b{i}": pair for i, pair in enumerate(pairs)}


def _layout(fields, text, trees, root, items, bounds):
    tasks = {
        "layout": (
            "What is selected? A group extremum compares GROUP aggregates, not individual rows. Ordinary aggregates alone are not a competition.",
            {
                "raw": "Individual rows tied at an extreme field value",
                "groups": "Winning groups ranked by their aggregate",
                "having": "Groups with thresholds but no ranking",
                "skip": "None of these, including requests for a single tie-broken row",
            },
        ),
        "tree": (
            "Which join relationships are needed?",
            {
                str(i): ", ".join(f"{e.left}.{a}={e.right}.{b}" for e in tree for a, b in e.pairs)
                or root
                for i, tree in enumerate(trees)
            },
        ),
    }
    if bounds:
        tasks["thresholds"] = (
            "How many independent aggregate thresholds in HAVING? Ignore row filters, dates, sort order and how many winners.",
            {
                "0": "No group thresholds",
                "1": "One",
                "2": "Two",
                "3": "Three",
                "many": "More than three",
            },
        )
    for k, f in fields.items():
        if len(fields) > 14:
            tasks["use_" + k] = (
                f"Is {f.label} needed in a displayed field, grouping, ranking or aggregate threshold? Ignore fields only used for joining or row restrictions.",
                {"yes": "Needed", "no": "No"},
            )
        options = list(dict.fromkeys(constraints(f, items, text)))[:80]
        if options:
            tasks["filter_" + k] = (
                f"Is {f.label} filtered before aggregation or ranking? Exclude group thresholds, counts, ranking criteria and limits.",
                {"none": "No row restriction"} | {f"v{i}": v for i, v in enumerate(options)},
            )
    return tasks


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Yield bounded expression choices for binding and intent review."""
    if (
        not fields
        or not trees
        or not (
            _EXTREME.search(question)
            or _REPEATED.search(question)
            or shape.get("having") == "yes"
            or len(_THRESHOLD.findall(question)) >= 2
        )
    ):
        return
    if shape.get("width") == "many" or not 1 <= int(shape["width"]) <= 10:
        return
    width = int(shape["width"])
    text = question.casefold()
    items = periods(question, today)
    bounds = _bounds(items, text)
    state = request + "\n" + schema.describe({f.table for f in fields.values()})
    focus = _layout(fields, text, trees, root, items, bounds)
    first = ask(client, state, focus)
    initial = best(first)
    layout = initial["layout"]
    if layout == "skip" or (layout != "raw" and initial.get("thresholds") == "many"):
        return
    ntests = 0 if layout == "raw" else int(initial.get("thresholds", "0"))
    if layout == "having" and not ntests:
        return
    basis = list(fields.values())
    if len(basis) > 14:
        basis = [
            fields[k]
            for k in sorted(fields, key=lambda k: -first["use_" + k]["probabilities"]["yes"])[:14]
        ]
    # Reuse the catalog's typed expression set. No SQL text or numbers from
    # the model are used directly. Score and thresholds may refer to hidden terms.
    options = tuple(dict.fromkeys(islice(_possible_outputs(basis, (), text), 180)))
    expressions = {f"e{i}": v for i, v in enumerate(options)}
    labels = {k: v.expr() for k, v in expressions.items()}
    keys = {k: labels[k] for k, v in expressions.items() if not v.aggregate}
    metrics = {k: labels[k] for k, v in expressions.items() if v.aggregate}
    numeric_metrics = {
        k: metrics[k]
        for k, v in expressions.items()
        if v.aggregate
        and (v.op in {"count", "unique", "span"} or (v.field and numeric(v.field.kind)))
    }
    tasks = {
        f"out{i}": (
            f"Exact expression of requested output column {i} of {width}? Include labels and values in requested order, never a field used solely for filtering or ranking.",
            keys if layout == "raw" else labels,
        )
        for i in range(1, width + 1)
    }
    if layout != "raw":
        tasks["grain"] = (
            "Is a hidden grouping key required in addition to the displayed nonaggregate columns? Default none.",
            {"none": "Group by the displayed dimensions"} | keys,
        )
    counts = ranking_limits(question, shape.get("row_limit"))
    if layout != "having":
        tasks["score"] = (
            "Which value determines who wins? Include the aggregate for grouped scores even when not shown.",
            keys if layout == "raw" else metrics,
        )
        tasks["direction"] = (
            "Which values win?",
            {"desc": "Largest, latest or most", "asc": "Smallest, earliest or fewest"},
        )
        tasks["places"] = (
            "How many ranked places, including ties at the cutoff? Ignore aggregate thresholds, field restrictions and the final display limit.",
            {"one": "Only first place"} | {k: str(n) for k, n in counts.items() if n > 1},
        )
        if any(n > 1 for n in counts.values()):
            tasks["dense"] = (
                "How are ties counted?",
                {"rank": "Use competition positions", "dense": "Use distinct score levels"},
            )
        for i in (1, 2):
            tasks[f"part{i}"] = (
                f"Partition key #{i} defining independent competitions? Ignore the identifier of each competitor and final sorting.",
                {"none": "No such partition"} | keys,
            )
    for i in range(1, ntests + 1):
        tasks[f"metric{i}"] = (
            f"Aggregate tested in HAVING condition #{i} in mention order?",
            numeric_metrics,
        )
        tasks[f"bound{i}"] = (
            f"Comparison and literal for HAVING condition #{i}? Keep strict vs inclusive.",
            {k: f"{COMPARISONS[op]} {literal_sql(v)}" for k, (op, v) in bounds.items()},
        )
    if ntests > 1:
        tasks["combine"] = (
            "How must group thresholds be satisfied?",
            {"and": "All restrictions", "or": "Any restriction"},
        )
    second = ask(client, state + "\nProposed layout: " + focus["layout"][1][layout], tasks)
    choices = best(second)
    sort_options = {"stop": "No further sort key"}
    for i in range(1, width + 1):
        for d in ("asc", "desc"):
            sort_options[f"{i}{d}"] = f"Column {i} ({labels[choices[f'out{i}']]}) {d.upper()}"
    sort_tasks = {
        f"s{i}": (
            f"Final display sort key #{i} in priority order? Sort after selecting all ties. Stop if not requested.",
            sort_options,
        )
        for i in range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1)
    }
    votes = ask(client, state, sort_tasks)
    votes.update(second)
    votes.update({k: v for k, v in first.items() if k.startswith("filter_") or k == "tree"})
    for chosen, changes in alternatives(votes, limit=32):
        out = tuple(expressions[chosen[f"out{i}"]] for i in range(1, width + 1))
        hidden = tuple(expressions[chosen[k]] for k in ("grain",) if chosen.get(k) in expressions)
        partition = tuple(
            dict.fromkeys(
                expressions[chosen[k]] for k in ("part1", "part2") if chosen.get(k) in expressions
            )
        )
        score = expressions.get(chosen.get("score"))
        # The threshold count is provisional. A AND A and A OR A are both
        # just A. Do not invent another restriction to fill a repeated slot.
        checks = tuple(
            dict.fromkeys(
                (expressions[chosen[f"metric{i}"]], *bounds[chosen[f"bound{i}"]])
                for i in range(1, ntests + 1)
            )
        )
        filters = tuple(
            focus[k][1][v] for k, v in chosen.items() if k.startswith("filter_") and v != "none"
        )
        tree = tuple(trees[int(chosen["tree"])])
        plan = Plan(
            root,
            tree,
            out,
            order=_sort(chosen, width),
            join="left" if tree and shape.get("join") == "left" else "inner",
            distinct=layout == "raw" and shape.get("distinct") == "yes",
        )
        candidate = Extrema(
            plan,
            filters,
            checks,
            chosen.get("combine") == "or",
            hidden,
            partition,
            score,
            chosen.get("direction") == "desc",
            counts.get(chosen.get("places"), 1),
            chosen.get("dense") == "dense",
        )
        details = {"extrema": layout, "thresholds": len(checks), "alternatives": changes}
        yield candidate, details
        if score and not changes and shape.get("row_limit"):
            # The display order may point opposite the competition. Preserve
            # both directions in the first batch, even for a confident vote.
            inverse = replace(candidate, descending=not candidate.descending)
            yield inverse, details | {"reverse_score": True}
            if len(partition) > 1:
                for item in (candidate, inverse):
                    yield (
                        replace(item, partition=partition[:1]),
                        details | {"single_partition": True, "reverse_score": item is inverse},
                    )
