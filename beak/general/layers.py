"""Group first, then summarize, qualify or compare the intermediate rows.

All available expressions are constructed from typed input columns, aggregates
and literal bounds. The final projection references only intermediate columns.
"""

import re
from dataclasses import dataclass
from itertools import islice, zip_longest

from .algebra import COMPARISONS, InvalidPlan, Plan, ident, literal_sql, numeric
from .choices import alternatives, ask, best, count, distinct_slots
from .literals import Literal, limits
from .ranges import composite_constraints
from .report import Report, _order_options, _possible_outputs, _sort, constraints, periods

_RELEVANT = re.compile(
    r"\b(?:per|each|every|groups?|distinct|unique|different|multiple|average|mean|median|"
    r"share|proportion|percentage|ratio|percent|fraction|at least|more than|fewer than|"
    r"total|maximum|minimum|above|below|both|twice|higher|lower|exceed\w*)\b",
    re.IGNORECASE,
)
_FUNCTIONS = ("sum", "avg", "min", "max", "median", "stddev_samp")


@dataclass(frozen=True)
class Expression:
    sql: str
    aggregated: bool = False
    analytic: bool = False


@dataclass(frozen=True)
class Layered:
    inner: Report
    keys: int
    expressions: tuple[Expression, ...]
    restrictions: tuple[str, ...]
    analytic_filter: str
    order: tuple
    limit: int | None

    @property
    def tree(self):
        return self.inner.tree

    @property
    def root(self):
        return self.inner.root

    def sql(self):
        outputs = self.inner.plan.outputs
        if not 0 < self.keys < len(outputs):
            raise InvalidPlan("Need grouping keys and measures")
        if any(o.aggregate != (i >= self.keys) for i, o in enumerate(outputs)):
            raise InvalidPlan("Unbound first-stage measure")
        if len({e.sql for e in self.expressions}) != len(self.expressions):
            raise InvalidPlan("Repeated outer field")
        columns = [f"g{i + 1}" for i in range(self.keys)] + [
            f"m{i + 1}" for i in range(len(outputs) - self.keys)
        ]
        groups = [str(i) for i, e in enumerate(self.expressions, 1) if not e.aggregated]
        aggregated = any(e.aggregated for e in self.expressions)
        if aggregated and any(e.analytic for e in self.expressions):
            raise InvalidPlan("A window on the initial groups must precede a second aggregation")
        # Expand internal slot names only in compiler-generated operations.
        # Keep identifiers and literals in the inner query untouched.
        aliases = {}
        for key, out in zip(columns, outputs, strict=True):
            name = out.field.column if out.field else "rows"
            operation = out.op if out.aggregate else "group"
            aliases[key] = ident(f"{key}_{operation}_{name}")

        def expand(fragment):
            return re.sub(r"\b[gm]\d+\b", lambda m: aliases[m[0]], fragment)

        body = self.inner.sql()
        projections = ", ".join(expand(e.sql) for e in self.expressions)
        source = "grouped_values"
        if self.restrictions:
            source += "\nWHERE " + " AND ".join(map(expand, self.restrictions))
        if self.analytic_filter:
            source += "\nQUALIFY " + expand(self.analytic_filter)
            if aggregated:
                # Compare the individual summaries first. A QUALIFY in the
                # final SELECT would see the re-aggregated rows instead.
                source = f"(SELECT * FROM {source}) AS qualified_groups"
        sql = (
            f"WITH grouped_values ({', '.join(aliases.values())}) AS (\n{body}\n)\n"
            f"SELECT {projections}\nFROM {source}"
        )
        if aggregated and groups:
            sql += "\nGROUP BY " + ", ".join(groups)
        if self.order:
            sql += "\nORDER BY " + ", ".join(
                f"{int(i)} {'DESC' if d else 'ASC'}" for i, d in self.order
            )
        if self.limit is not None:
            sql += f"\nLIMIT {int(self.limit)}"
        return sql


def _bounds(items, text):
    values = [
        v for v in items if v.kind == "number" and not re.fullmatch(r"(?:19|20|21)\d\d", v.value)
    ]
    for word, n in (
        (r"\b(?:zero|positive|negative|none|never|no)\b", 0),
        (r"\b(?:once|single|one|multiple|more than one)\b", 1),
        (r"\b(?:twice|multiple|both|two|repeat\w*)\b", 2),
    ):
        if re.search(word, text):
            values.append(Literal("implied", "number", str(n)))
    return tuple(dict.fromkeys(literal_sql(v) for v in values))[:10]


def _catalog(nkeys, measures, numbers, partition, text):
    """Produce only complete SQL expressions over columns of the bound subquery."""
    keys = [f"g{i + 1}" for i in range(nkeys)]
    metrics = [f"m{i + 1}" for i in range(len(measures))]
    windows = f"OVER ({'PARTITION BY ' + partition if partition else ''})"
    exprs = {Expression(k): None for k in keys + metrics}
    exprs[Expression("count(*)", True)] = None
    checks = {}
    peers = {}

    def add(expr, group=False, window=False):
        exprs[Expression(expr, group, window)] = None

    for k in keys:
        add(f"count(DISTINCT {k})", True)
    for m, measure in zip(metrics, measures, strict=True):
        is_number = measure.op in {"count", "unique"} or (
            measure.field and numeric(measure.field.kind)
        )
        for fn in _FUNCTIONS if is_number else ("min", "max"):
            add(f"{fn}({m})", True)
        if not is_number:
            continue
        for num in numbers:
            for op in COMPARISONS.values():
                checks[f"{m} {op} {num}"] = None
        for other in metrics:
            if m != other:
                for op in COMPARISONS.values():
                    checks[f"{m} {op} {other}"] = None
                add(f"{m} - {other}")
                add(f"{m} / nullif({other}, 0)")
                add(f"sum({m}) / nullif(sum({other}), 0)", True)
                add(f"100.0 * sum({m}) / nullif(sum({other}), 0)", True)
        for fn in ("avg", "sum", "min", "max", "median"):
            target = f"{fn}({m}) {windows}"
            add(target, window=True)
            if fn in ("avg", "sum"):
                add(f"{m} / nullif({target}, 0)", window=True)
                add(f"100.0 * {m} / nullif({target}, 0)", window=True)
                add(f"{m} - {target}", window=True)
            for op in (">", "<", "=", ">=", "<="):
                peers[f"{m} {op} {target}"] = None
            if fn in ("avg", "sum"):
                for v in numbers[:3]:
                    for op in (">", "<"):
                        peers[f"{m} {op} {v} * {target}"] = None
                        if re.search("higher|above|more|exceed|greater|below|lower|less", text):
                            sign = "+" if op == ">" else "-"
                            peers[f"{m} {op} (1 {sign} {v}) * {target}"] = None
    if re.search("share|proportion|percent|fraction|how many|rate", text):
        for test in list(checks)[:24]:
            add(f"count(*) FILTER (WHERE {test})", True)
            add(f"avg(CAST({test} AS INTEGER))", True)
            add(f"100.0 * avg(CAST({test} AS INTEGER))", True)
    return (
        {f"e{i}": e for i, e in enumerate(exprs)},
        {f"c{i}": v for i, v in enumerate(checks)},
        {f"w{i}": v for i, v in enumerate(peers)},
    )


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Plan a group-level intermediate independently of the final report."""
    if (
        not trees
        or not _RELEVANT.search(question)
        or shape["width"] == "many"
        or int(shape["width"]) > 10
    ):
        return
    text = question.casefold()
    items = periods(question, today)
    joint = composite_constraints(fields, items, text)
    state = (
        request
        + "\nAvailable fields and relationships:\n"
        + schema.describe({f.table for f in fields.values()})
    )
    tasks = {
        "layout": (
            "Is a per-entity/per-period summary needed BEFORE the final step? Use two levels when a count or statistic operates on group totals, or group metrics are compared to a population or used to qualify groups.",
            {
                "skip": "No. Ordinary raw listing, simple totals, joins, sorting, or unsupported operation",
                "reduce": "Summarize groups again, including a distribution of counts, average of sums, fraction meeting a threshold or count of groups exceeding their peers' average",
                "compare": "Display each group's metrics, possibly with a share or a filter such as above average across peer groups. Includes HAVING or a comparison between aggregates.",
            },
        ),
        "keys": (
            "How many fields define each INNER group? Include any outer group labels and the entity or time bucket within it. Exclude measures.",
            count(6, 1),
        ),
        "metrics": (
            "How many independent INNER aggregates are needed to compute all final results and thresholds? Count a reused measure just once.",
            count(4, 1),
        ),
        "keep": (
            "Which joins supply the inner totals?",
            {
                "inner": "Matching records only",
                "left": "Keep unmatched base entities for zero counts",
            },
        ),
        "tree": (
            "Choose the relationships for the inner groups.",
            {
                str(i): ", ".join(f"{e.left}.{a}={e.right}.{b}" for e in tree for a, b in e.pairs)
                or root
                for i, tree in enumerate(trees)
            },
        ),
    }
    for k, f in fields.items():
        tasks["use_" + k] = (
            f"Is {f.label} used in a grouping or measurement, including an implicit group key? Ignore fields used only to connect or filter tables.",
            {"yes": "Required", "no": "Not part of the calculations"},
        )
        options = list(dict.fromkeys([*joint.get(k, ()), *constraints(f, items, text)]))[:65]
        if options:
            tasks["filter_" + k] = (
                f"Which restriction applies to {f.label} before the first grouping? Do not apply thresholds on aggregates to individual rows.",
                {"none": "No restriction"} | {f"v{i}": v for i, v in enumerate(options)},
            )
    votes = ask(client, state, tasks)
    focus = best(votes)
    if focus["layout"] == "skip":
        return
    if int(shape["width"]) == 1 and re.search(
        r"\b(?:fraction|proportion|percentage|percent|how many|number) of\b", text
    ):
        focus["layout"] = "reduce"
    nkeys = int(focus["keys"])
    nmetrics = int(focus["metrics"])
    ordered = sorted(fields, key=lambda k: -votes["use_" + k]["probabilities"]["yes"])
    basis = [fields[k] for k in ordered[:15]]
    operands = [
        fields[k] for k in ordered if focus["use_" + k] == "yes" and numeric(fields[k].kind)
    ][:4]
    exprs = {
        f"x{i}": out for i, out in enumerate(islice(_possible_outputs(basis, operands, text), 190))
    }
    keys = {k: out.expr() for k, out in exprs.items() if not out.aggregate}
    metrics = {k: out.expr() for k, out in exprs.items() if out.aggregate}
    slots = {}
    for i in range(1, nkeys + 1):
        slots[f"g{i}"] = (
            f"Select grouping key {i} of {nkeys} for the INNER summary, ordered from the final grouping labels to the finer entities or buckets. Do not repeat fields.",
            keys,
        )
    for i in range(1, nmetrics + 1):
        slots[f"m{i}"] = (
            f"Which aggregate is INNER measure {i} of {nmetrics}? Calculate this WITHIN each group, before the outer selection or comparison.",
            metrics,
        )
    filters = tuple(
        ("where", tasks[k][1][v])
        for k, v in focus.items()
        if k.startswith("filter_") and v != "none"
    )
    stage = (
        state
        + f"\nFirst aggregate at the grain of {nkeys} keys with {nmetrics} measures. Then {tasks['layout'][1][focus['layout']]}."
    )
    inner_votes = distinct_slots(ask(client, stage, slots), (f"g{i+1}" for i in range(nkeys)))
    tree = tuple(trees[int(focus["tree"])])
    seen = set()
    pending = []
    for picked, edits in alternatives(inner_votes, limit=10):
        outputs = tuple(dict.fromkeys(exprs[picked[k]] for k in slots))
        if outputs in seen:
            continue
        seen.add(outputs)
        if len(seen) > 2:
            break
        nkeys = sum(not out.aggregate for out in outputs)
        names = [f"g{i + 1}" for i in range(nkeys)] + [
            f"m{i + 1}" for i in range(len(outputs) - nkeys)
        ]
        inner = Report(
            Plan(root, tree, outputs),
            filters,
            focus["keep"] == "left",
            (),
            shape.get("zero", False),
        )
        try:
            ddl = inner.sql()
        except InvalidPlan:
            continue
        context = (
            state
            + "\nINNER SQL:\n"
            + ddl
            + "\nAvailable columns after grouping:\n"
            + "\n".join(f"{k} = {v.expr()}" for k, v in zip(names, outputs, strict=True))
        )
        partition = ""
        if nkeys > 1:
            parts = {"none": "Entire result set"} | {
                f"g{i + 1}": out.expr() for i, out in enumerate(outputs[:nkeys])
            }
            key = ask(
                client,
                context,
                {
                    "part": (
                        "Which field restarts the comparison or share? Ignore the field being compared.",
                        parts,
                    )
                },
            )["part"]["choice"]
            if key != "none":
                partition = key
        numbers = _bounds(items, text)
        menu, checks, peer = _catalog(nkeys, outputs[nkeys:], numbers, partition, text)
        if focus["layout"] == "reduce":
            menu = {k: v for k, v in menu.items() if v.aggregated or v.sql.startswith("g")}
        else:
            menu = {k: v for k, v in menu.items() if not v.aggregated}
        width = int(shape["width"])
        choices = {k: v.sql for k, v in menu.items()}
        final = {
            f"out{i}": (
                f"Final SELECT column {i} of {width}, preserving the requested output order. Choose the operation over the intermediate groups, never the raw table.",
                choices,
            )
            for i in range(1, width + 1)
        }
        if checks:
            for i in range(1, 3):
                final[f"condition{i}"] = (
                    f"Is there a required group-level filter #{i} before computing final results? A threshold used inside a final proportion is NOT a group filter.",
                    {"none": "No further filter"} | checks,
                )
        if peer:
            final["peer"] = (
                "Must each inner group pass a comparison to peer groups before the final result is calculated? Omit for ordinary summaries, literal thresholds and comparisons only displayed.",
                {"none": "No eligibility test"} | peer,
            )
        ns = limits(question)
        if width > 1 and (ns or focus["layout"] != "reduce"):
            final["limit"] = (
                "Maximum returned rows? Ignore thresholds.",
                {"none": "All rows", "single": "Single winner"}
                | {k: str(n) for k, n in ns.items()},
            )
        outside = ask(client, context, final)
        if width > 1:
            description = ", ".join(
                f"{i}. {choices[outside[f'out{i}']['choice']]}" for i in range(1, width + 1)
            )
            sorts = {
                f"s{i}": (
                    f"Final sort key {i} including direction, or stop when no more are required.",
                    {"stop": "No further ordering"} | _order_options(width),
                )
                for i in range(1, min(width, max(2, int(shape.get("sorts", "0")))) + 1)
            }
            outside.update(ask(client, context + "\nFinal SELECT positions: " + description, sorts))
        batch = []
        for selected, changes in alternatives(outside, limit=12):
            where = tuple(
                dict.fromkeys(
                    checks[v]
                    for k, v in selected.items()
                    if k.startswith("condition") and v != "none"
                )
            )
            outer = tuple(menu[selected[f"out{i}"]] for i in range(1, width + 1))
            limit = ns.get(selected.get("limit"), 1 if selected.get("limit") == "single" else None)
            if focus["layout"] == "reduce" and not any(expr.aggregated for expr in outer):
                continue
            candidate = (
                Layered(
                    inner,
                    nkeys,
                    outer,
                    where,
                    peer.get(selected.get("peer"), ""),
                    _sort(selected, width),
                    limit,
                ),
                {"layers": focus["layout"], "inner": edits, "outer": changes},
            )
            batch.append(candidate)
            if len(batch) == 1:
                yield candidate
        pending.append(batch[1:])

    # Share a bounded verification budget across distinct inner groupings.
    # The first proposal above is lazy so a single result needs just one inner.
    for row in zip_longest(*pending):
        yield from (candidate for candidate in row if candidate is not None)
