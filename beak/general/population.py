"""Compare rows or group statistics against a separately selected population."""

import re
from dataclasses import dataclass, replace
from decimal import Decimal
from itertools import islice

from beak.general.algebra import COMPARISONS, InvalidPlan, Output, Plan, ident, literal_sql, numeric
from beak.general.branches import _paths
from beak.general.choices import COMPARE, alternatives, ask, best
from beak.general.literals import Literal, limits
from beak.general.ranges import composite_constraints
from beak.general.report import (
    Report,
    _order_options,
    _possible_outputs,
    _sort,
    constraints,
    periods,
)

_QUANTITY = re.compile(
    r"\b(?:avg|average\w*|mean\w*|median\w*|max(?:imum)?|min(?:imum)?|sum|total|population|overall)\b",
    re.IGNORECASE,
)
_COMPARE = re.compile(
    r"[><%]|\b(?:above|below|higher|lower|larger|smaller|exceed\w*|greater|more|less|fewer|under|over|than|equal\w*|times|twice|half|compare\w*)\b",
    re.IGNORECASE,
)
_STATISTICS = {
    "avg": "Average of individual non-null observations",
    "median": "Median",
    "min": "Minimum",
    "max": "Maximum",
    "sum": "Total",
}


@dataclass(frozen=True)
class Population:
    """The reference outputs peer keys (if any), then one raw-population statistic."""

    report: Report
    reference: Report
    measure: Output
    comparison: str
    factor: Literal | None = None
    count_groups: bool = False

    @property
    def root(self):
        return self.report.root

    @property
    def tree(self):
        return self.report.tree

    @property
    def tables(self):
        return (self.reference.root, *(e.right for e in self.reference.tree))

    @property
    def relations(self):
        # Register the reference tables with the empty-schema binder independently.
        return (self,)

    def _threshold(self, peers):
        body = self.reference.sql()
        if peers:
            reserved = {self.root.casefold(), *(e.right.casefold() for e in self.tree)}
            alias = "__population"
            while alias in reserved:
                alias += "_"
            alias = ident(alias)
            keys = [f"k{i}" for i in range(len(peers))]
            match = " AND ".join(
                f"{alias}.{key} IS NOT DISTINCT FROM {peer.expr()}"
                for key, peer in zip(keys, peers, strict=True)
            )
            # The derived table prevents outer joins and restrictions from
            # implicitly changing the grain of the reference statistic.
            body = f"SELECT {alias}.baseline FROM (\n{body}\n) AS {alias}({', '.join(keys)}, baseline) WHERE {match}"
        result = f"(\n{body}\n)"
        if self.factor is not None:
            if self.factor.kind != "number":
                raise InvalidPlan("Expected numeric population multiplier")
            result = f"{literal_sql(self.factor)} * {result}"
        return result

    def sql(self):
        projections = self.reference.plan.outputs
        if not projections or not projections[-1].aggregate or self.comparison not in COMPARISONS:
            raise InvalidPlan("Expected a scalar reference statistic and comparison")
        peers = projections[:-1]
        if any(o.aggregate for o in peers) or len(set(peers)) != len(peers):
            raise InvalidPlan("Invalid peer grouping")
        grouped = self.measure.aggregate
        if self.count_groups and not grouped:
            raise InvalidPlan("Counting groups requires a per-group measure")
        predicate = f"{self.measure.expr()} {COMPARISONS[self.comparison]} {self._threshold(peers)}"
        scope = "having" if grouped else "where"
        plan = self.report.plan
        visible = plan.outputs
        hidden = tuple(o for o in peers if grouped and o not in visible)
        if hidden or self.count_groups:
            plan = replace(plan, outputs=(*visible, *hidden), order=(), limit=None)
        sql = replace(
            self.report, plan=plan, filters=(*self.report.filters, (scope, predicate))
        ).sql()
        if self.count_groups:
            return f"SELECT count(*) FROM (\n{sql}\n) AS qualified"
        if hidden:
            names = [f"c{i}" for i in range(len(plan.outputs))]
            sql = f"SELECT {', '.join(names[: len(visible)])} FROM (\n{sql}\n) AS qualified({', '.join(names)})"
            if self.report.plan.order:
                sql += "\nORDER BY " + ", ".join(
                    f"{int(i)} {'DESC' if d else 'ASC'}" for i, d in self.report.plan.order
                )
            if self.report.plan.limit is not None:
                sql += f"\nLIMIT {int(self.report.plan.limit)}"
        return sql


def _factors(items, text):
    values = {}
    for item in items:
        if item.kind != "number":
            continue
        n = Decimal(item.value)
        if not 0 < n < 1000:
            continue
        if "%" in item.label or "percent" in item.label.casefold():
            values[n] = f"{item.label} OF the reference"
            if n <= 1:
                values[1 + n] = f"{item.label} MORE than the reference"
                values[1 - n] = f"{item.label} LESS than the reference"
        elif re.search(r"\b(?:times|factor|multiple)\b|[×*]", text):
            values[n] = f"{n} times the reference"
    if re.search(r"\b(?:twice|double)\b", text):
        values[Decimal(2)] = "Twice the reference"
    if re.search(r"\bhalf\b", text):
        values[Decimal("0.5")] = "Half of the reference"
    return {
        f"m{i}": Literal(label, "number", format(n, "f"))
        for i, (n, label) in enumerate(values.items())
        if n != 1
    }


def _initial(fields, trees, root, text, items, factors):
    cols = {key: f.label for key, f in fields.items()}
    nums = {key: f.label for key, f in fields.items() if numeric(f.kind)}
    tasks = {
        "metric": (
            "Which numeric field is tested against the reference? Select the field used in the comparison, not an unrelated output or count.",
            nums,
        ),
        "stat": (
            "What is on the LEFT of the comparison? Compare individual observations before counting or grouping unless a whole group's own statistic must qualify.",
            {"raw": "Individual field value, even if the qualifying rows will then be aggregated"}
            | _STATISTICS,
        ),
        "op": (
            "Compare the tested row value or group statistic (left) with the reference (right).",
            COMPARE,
        ),
        "baseline": (
            "What statistic is calculated directly over the reference records, before grouping by output keys?",
            _STATISTICS,
        ),
        "peer": (
            "Is the reference restricted to a matching peer group? Ignore ordinary final grouping. Use global for overall comparisons.",
            {"global": "All records in one population"} | cols,
        ),
        "factor": (
            "Which explicit multiplier scales the baseline? Distinguish a percentage OF from a percentage ABOVE.",
            {"no": "No multiplier"} | {k: v.label for k, v in factors.items()},
        ),
        "tree": (
            "Which relationships supply the displayed rows?",
            {
                str(i): ", ".join(f"{e.left}.{a}={e.right}.{b}" for e in tree for a, b in e.pairs)
                or root
                for i, tree in enumerate(trees)
            },
        ),
    }
    joint = composite_constraints(fields, items, text)
    for key, f in fields.items():
        tasks["use_" + key] = (
            f"Is {f.label} returned, measured or grouped in the final result?",
            {"yes": "Used", "no": "Not a final output"},
        )
        options = list(dict.fromkeys([*joint.get(key, ()), *constraints(f, items, text)]))[:60]
        if options:
            tasks["filter_" + key] = (
                f"Is {f.label} separately restricted? Ignore the population comparison itself, its multiplier and output thresholds.",
                {"no": "No other restriction"} | {f"v{i}": v for i, v in enumerate(options)},
            )
    return tasks


def _details(fields, first, tasks, width, expressions, ns, sorts):
    cols = {k: f.label for k, f in fields.items()}
    nums = {k: f.label for k, f in fields.items() if numeric(f.kind)}
    field = fields[first["metric"]]
    tables = list(dict.fromkeys(f.table for f in fields.values()))
    sources = {f"t{i}": t for i, t in enumerate(tables)}
    slots = {
        "source": (
            f"Which table supplies one observation per row for the REFERENCE statistic? Use the owner of {field.label} for an average over all entities. Do not weight entities by an unrelated number of events.",
            sources,
        ),
        "arg": (
            "Does the reference measure a different field?",
            {"same": f"Same field as tested: {field.label}"}
            | {k: v for k, v in nums.items() if k != first["metric"]},
        ),
        "limit": (
            "Which maximum number of final rows? Ignore the population multiplier.",
            {"no": "Unlimited", "one": "One winner"} | {k: str(n) for k, n in ns.items() if n != 1},
        ),
    }
    if first["peer"] != "global":
        slots["other"] = (
            "Is a second peer field explicitly required to match?",
            {"no": "No second peer field"} | {k: v for k, v in cols.items() if k != first["peer"]},
        )
    if width == 1 and first["stat"] != "raw":
        slots["count"] = (
            "Is the final result just the number of qualifying groups? If so, select the group identifier.",
            {"no": "Show the requested column directly"} | cols,
        )
    for k, v in first.items():
        if k.startswith("filter_") and v != "no":
            slots["scope_" + k] = (
                f"Where does {tasks[k][1][v]} apply? Consider whether the reference is also restricted.",
                {
                    "both": "Both populations",
                    "outer": "Only the main report rows",
                    "inner": "Only the reference population",
                    "no": "Ignore spurious restriction",
                },
            )
    for i in range(1, width + 1):
        slots[f"o{i}"] = (
            f"Final output column {i} of {width}. Do not return comparison operands unless requested.",
            {k: v.expr() for k, v in expressions.items()},
        )
    for i in range(1, min(width, max(2, sorts)) + 1):
        slots[f"s{i}"] = (
            f"Final sort key #{i} including tie breaks?",
            {"stop": "No additional key"} | _order_options(width),
        )
    return slots, sources


def _branches(schema, plan, reference, source, fields, chosen, tasks, lhs):
    outer_tables = {f.table for o in (*plan.outputs, lhs) for f in (o.field, o.other) if f}
    outer_tables.update(peer.field.table for peer in reference[:-1])
    inner_tables = {o.field.table for o in reference}
    outer_filters, inner_filters = [], []
    for name, scope in chosen.items():
        if not name.startswith("scope_filter_") or scope == "no":
            continue
        key = name.removeprefix("scope_")
        table = fields[key.removeprefix("filter_")].table
        test = ("where", tasks[key][1][chosen[key]])
        if scope in ("both", "outer"):
            outer_tables.add(table)
            outer_filters.append(test)
        if scope in ("both", "inner"):
            inner_tables.add(table)
            inner_filters.append(test)
    # A peer statistic at entity grain must not traverse a reverse edge into
    # that entity's events. Only forward lookup paths can decorate a reference.
    paths = _paths(schema, plan, source)
    if not inner_tables <= paths.keys():
        raise InvalidPlan("Reference field or restriction requires a different grain")
    refs = tuple(dict.fromkeys(e for t in sorted(inner_tables) for e in paths[t]))
    baseline = Report(Plan(source, refs, reference), tuple(inner_filters), False, (), False)

    # Avoid bringing a lookup needed only by the reference into the displayed
    # population. Conversely, report-only conditions never enter the reference.
    edges = []
    for edge in reversed(plan.tree):
        if edge.right in outer_tables:
            edges.append(edge)
            outer_tables.add(edge.left)
    report = Report(
        replace(plan, tree=tuple(reversed(edges))), tuple(outer_filters), False, (), False
    )
    return report, baseline


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Choose a raw-population reference without reading any rows."""
    if not trees or not _QUANTITY.search(question) or not _COMPARE.search(question):
        return
    if not any(numeric(f.kind) for f in fields.values()) or len(fields) > 65:
        return
    width = int(shape["width"])
    if not 1 <= width <= 9:
        return
    text = question.casefold()
    items = periods(question, today)
    factors = _factors(items, text)
    state = request + "\n" + schema.describe({f.table for f in fields.values()})
    tasks = _initial(fields, trees, root, text, items, factors)
    votes = ask(client, state, tasks)
    first = best(votes)
    used = sorted(fields, key=lambda k: -votes["use_" + k]["probabilities"]["yes"])
    basis = [fields[k] for k in used[:15]]
    exprs = {f"e{i}": out for i, out in enumerate(islice(_possible_outputs(basis, [], text), 180))}
    ns = limits(question)
    slots, sources = _details(fields, first, tasks, width, exprs, ns, int(shape.get("sorts", 0)))
    label = fields[first["metric"]].label
    state += f"\nComparison: {first['stat']}({label}) {COMPARISONS[first['op']]} {first['baseline']} over reference rows."
    details = ask(client, state, slots)
    choices = {k: v for k, v in votes.items() if not k.startswith(("filter_", "use_"))} | details
    for alternative, changes in alternatives(choices, limit=40):
        chosen = first | alternative
        try:
            left = Output(fields[chosen["metric"]], chosen["stat"])
            peer_keys = tuple(
                Output(fields[chosen[key]])
                for key in ("peer", "other")
                if chosen.get(key) in fields
            )
            arg = fields.get(chosen["arg"], left.field)
            reference = (*peer_keys, Output(arg, chosen["baseline"]))
            if chosen.get("count") in fields:
                outputs = (Output(fields[chosen["count"]]),)
                count = True
            else:
                outputs = tuple(exprs[chosen[f"o{i}"]] for i in range(1, width + 1))
                count = False
            limit = ns.get(chosen["limit"], 1 if chosen["limit"] == "one" else None)
            plan = Plan(
                root,
                tuple(trees[int(chosen["tree"])]),
                outputs,
                order=_sort(chosen, width),
                limit=limit,
            )
            report, baseline = _branches(
                schema, plan, reference, sources[chosen["source"]], fields, chosen, tasks, left
            )
            yield (
                Population(
                    report, baseline, left, chosen["op"], factors.get(chosen["factor"]), count
                ),
                {"population": changes},
            )
        except InvalidPlan:
            continue
