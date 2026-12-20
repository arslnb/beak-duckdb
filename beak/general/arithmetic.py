"""Choose a row expression once and apply the requested statistics to it."""

import re
from dataclasses import dataclass, replace
from itertools import combinations, product

from .algebra import AGGREGATES, Field, InvalidPlan, Output, Plan, numeric, temporal
from .branches import _paths
from .choices import OPS, TIME, alternatives, ask, best, count, distinct_slots
from .formulas import Measure
from .literals import _QUOTED, ranking_limits
from .metrics import _ROWS
from .ranges import composite_constraints
from .report import Report, _sort, constraints, periods

_STAT = re.compile(
    r"\b(?:(?P<sum>totals?|sums?|summed)|(?P<avg>averages?|means?|avg)|"
    r"(?P<min>minimums?|min)|(?P<max>maximums?|max)|(?P<median>medians?)|"
    r"(?P<count>counts?|number of)|(?P<stddev_samp>stddev|standard deviations?))\b"
)
_COMPOUND = re.compile(
    r"[*×+]|\s-\s|\b(?:adjust\w*|increas\w*|decreas\w*|reduc\w*|discount\w*|mark(?:ed)?\s*up|"
    r"multipl\w*|times|products?|spread|difference|minus|plus|deduct\w*|surcharge|rates?)\b"
)
_LIST = re.compile(r"\b(?:and|both|each|respectively)\b|[,;]")


@dataclass(frozen=True)
class _Shape:
    label: str
    left: tuple[str, ...]
    sign: str = ""
    right: tuple[str, ...] = ()

    @property
    def width(self):
        return 1 + len(self.left) + int(bool(self.sign)) + len(self.right)


_SHAPES = {k: _Shape(label, steps) for k, (label, steps) in _ROWS.items()}
for _a, _b, _sign in product(
    ("mul", "discount", "markup"), ("mul", "discount", "markup"), ("+", "-")
):
    _left = _ROWS[_a][0]
    _right = _ROWS[_b][0].replace("X", "Z").replace("Y", "W")
    _name = "plus" if _sign == "+" else "minus"
    _SHAPES[f"{_a}_{_name}_{_b}"] = _Shape(f"({_left}) {_sign} ({_right})", (_a,), _sign, (_b,))


@dataclass(frozen=True)
class Statistic:
    """A single reduction over one or two arithmetic terms evaluated per row."""

    op: str
    left: Measure
    sign: str = ""
    right: Measure | None = None

    @property
    def aggregate(self):
        return True

    def expr(self, condition=""):
        if self.op not in AGGREGATES or any(
            m.op != "raw" or m.condition or not m.field or not numeric(m.field.kind)
            for m in (self.left, self.right)
            if m is not None
        ):
            raise InvalidPlan("Expected one statistic over raw operands")
        value = self.left.sql()
        if self.sign or self.right:
            if self.sign not in {"+", "-"} or not self.right:
                raise InvalidPlan("Invalid arithmetic combination")
            value = f"({value} {self.sign} {self.right.sql()})"
        expr = f"count(DISTINCT {value})" if self.op == "unique" else f"{self.op}({value})"
        return expr + (f" FILTER (WHERE {condition})" if condition else "")


def _statistics(mentioned):
    # Enumerate subsets of requested statistics, never products of catalog fields.
    kinds = [k for k in OPS if k != "raw"]
    choices = {op: (op,) for op in kinds}
    for width in range(2, len(mentioned) + 1):
        for subset in combinations(mentioned, width):
            choices["_".join(subset)] = subset
    choices["rows"] = ("rows",)
    return choices


def _layouts(groups, values, mentioned):
    keys = tuple(groups)
    measures = tuple((key, op) for key, ops in values.items() for op in ops)
    priority = list(dict.fromkeys([*mentioned, *(op for _, op in measures)]))
    by_stat = tuple(sorted(measures, key=lambda pair: priority.index(pair[1])))
    orders = {}
    for bundle in (measures, by_stat):
        for order in (keys + bundle, bundle + keys):
            orders.setdefault(order, f"layout{len(orders)}")
    return {key: layout for layout, key in orders.items()}


def _report(schema, root, trees, fields, chosen, shapes, groups, layouts, restrictions, ns, shape):
    order = layouts[chosen["layout"]]
    tree = tuple(trees[int(chosen["tree"])])
    plan = Plan(root, tree, ())
    preserve = shape.get("join") == "left"
    terms = {}
    owners = set()
    for key, layout in shapes.items():
        if (key, "rows") in order:
            continue
        args = [fields[chosen[f"{key}_{name}"]] for name in "XYZW"[: layout.width]]
        owners.update(f.table for f in args)
        split = len(layout.left) + 1
        left = Measure(args[0], "raw", tuple(zip(layout.left, args[1:split], strict=True)))
        right = None
        if layout.sign:
            right = Measure(
                args[split], "raw", tuple(zip(layout.right, args[split + 1 :], strict=True))
            )
        terms[key] = left, layout.sign, right
    # Every joined relation must be reachable from one measured row through
    # outbound references. Crossing independent children would multiply rows.
    tables = {root, *(edge.right for edge in tree)}
    if not owners or not owners <= tables:
        raise InvalidPlan("Missing numeric source")
    selected = {*tree, *(edge.reverse() for edge in tree)}
    links = replace(schema, edges=[e for e in schema.edges if e in selected])
    source = next((t for t in sorted(owners) if tables <= _paths(links, plan, t).keys()), None)
    if not source:
        raise InvalidPlan("Independent facts have no shared row-level computation")
    row_key = None
    if preserve and source != root:
        edge = next(e for e in tree if e.right == source)
        col = edge.pairs[0][1]
        row_key = Field(source, col, schema.tables[source][col])
    outputs = []
    for slot in order:
        if slot in groups:
            field = fields[chosen[slot]]
            grain = chosen.get("time_" + slot, "plain")
            if grain != "plain" and not temporal(field.kind):
                raise InvalidPlan("Time grouping requires a calendar field")
            outputs.append(Output(field, calc=grain))
            continue
        key, op = slot
        if op == "rows":
            outputs.append(Output(row_key, "count"))
            continue
        outputs.append(Statistic(op, *terms[key]))
    # Sort slots use stable identities, independent of the display permutation.
    base = layouts["layout0"]
    sorting = tuple((order.index(base[i - 1]) + 1, desc) for i, desc in _sort(chosen, len(base)))
    limit = ns.get(chosen["limit"], 1 if chosen["limit"] == "one" else None)
    filters = []
    for key, options in restrictions.items():
        if chosen[key] == "no":
            continue
        test = options[chosen[key]]
        if preserve and fields[key.removeprefix("where_")].table != root:
            filters.extend((f"o{i}", test) for i, out in enumerate(outputs, 1) if out.aggregate)
        else:
            filters.append(("where", test))
    plan = replace(plan, outputs=tuple(outputs), order=sorting, limit=limit)
    return Report(plan, tuple(filters), preserve, (), shape.get("zero", False))


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Re-estimate the output list from groups and statistics per row expression."""
    if not trees or not fields or len(fields) > 55 or int(shape["width"]) > 32:
        return
    if any(shape.get(k, "none") != "none" for k in ("set", "window", "reduce")):
        return
    if shape.get("join") == "anti" or shape.get("having") == "yes" or shape.get("rollup") == "yes":
        return
    text = question.casefold()
    plain = _QUOTED.sub(" ", text)
    statistics = [m.lastgroup for m in _STAT.finditer(plain)]
    mentioned = tuple(dict.fromkeys(statistics))
    ops = _COMPOUND.findall(plain)
    if not 1 <= len(mentioned) <= 5 or not (
        len(ops) >= 2 or (len(statistics) >= 2 and (ops or _LIST.search(plain)))
    ):
        return
    labels = {k: f.label for k, f in fields.items()}
    nums = {k: f.label for k, f in fields.items() if numeric(f.kind)}
    if not nums or (len(nums) == 1 and len(mentioned) == 1):
        return
    state = request + "\nSchema:\n" + schema.describe({f.table for f in fields.values()})
    tasks = {
        "groups": (
            "How many grouping fields are returned? Ignore keys only used to join.",
            count(5),
        ),
        "values": (
            "How many distinct row values are summarized? Count the same expression once across different statistics, and count each stage separately if both original and adjusted values are returned. Include a separate entry for a row count. Ignore operands used only inside formulas.",
            count(8, 1),
        ),
        "tree": (
            "Which join path supplies each measured row and its grouping fields?",
            {
                str(i): ", ".join(f"{e.left}.{a}={e.right}.{b}" for e in t for a, b in e.pairs)
                or root
                for i, t in enumerate(trees)
            },
        ),
    }
    ns = ranking_limits(question, shape.get("row_limit"))
    tasks["limit"] = (
        "Final row limit, ignoring conditions and the number of output columns?",
        {"no": "Unlimited", "one": "One winner"} | {k: str(v) for k, v in ns.items() if v != 1},
    )
    items = periods(question, today)
    joint = composite_constraints(fields, items, text)
    restrictions = {}
    for k, field in fields.items():
        tests = dict.fromkeys(
            [*joint.get(k, ()), *constraints(replace(field, terms=()), items, text)]
        )
        if tests:
            key = "where_" + k
            restrictions[key] = {f"w{i}": test for i, test in enumerate(list(tests)[:48])}
            tasks[key] = (
                f"What restriction on {field.label} applies to all rows before aggregation? Ignore arithmetic, sorting and operand names.",
                {"no": "No restriction"} | restrictions[key],
            )
    first = ask(client, state, tasks)
    groups = [f"g{i + 1}" for i in range(int(first["groups"]["choice"]))]
    values = [f"v{i + 1}" for i in range(int(first["values"]["choice"]))]
    reductions = _statistics(mentioned)
    stats = {
        k: ", then ".join(OPS[o] if o != "rows" else "Count all rows" for o in ops)
        for k, ops in reductions.items()
    }
    parts = {
        k: (f"Grouping field {i} in the requested order?", labels) for i, k in enumerate(groups, 1)
    }
    for i, key in enumerate(values, 1):
        cue = f"Distinct row value #{i} of {len(values)}, in order of first mention. "
        parts[key + "_stats"] = (
            cue
            + "Which statistics are requested for this same value? Include every requested statistic, including ones shared by several values.",
            stats,
        )
        parts[key + "_formula"] = (
            cue
            + "Which expression is evaluated per row, before aggregation? Use plain for a field or record count.",
            {k: s.label for k, s in _SHAPES.items()},
        )
        parts[key + "_X"] = (
            cue + "Which numeric field is X, the initial value before adjustments?",
            nums,
        )
    second = distinct_slots(ask(client, state, parts), groups)
    outline = best(second)
    shapes = {k: _SHAPES[outline[k + "_formula"]] for k in values}
    requested = {k: reductions[outline[k + "_stats"]] for k in values}
    width = len(groups) + sum(map(len, requested.values()))
    if width > 32 or (width == len(groups) + 1 and all(s.width < 3 for s in shapes.values())):
        return
    layouts = _layouts(groups, requested, mentioned)
    detailed = {}
    names = {}
    for key in groups:
        names[key] = labels[outline[key]]
        if temporal(fields[outline[key]].kind):
            detailed["time_" + key] = (f"Calendar grain for {names[key]}?", TIME)
    for key, layout in shapes.items():
        x = nums[outline[key + "_X"]]
        description = layout.label.replace("X", x)
        for op in requested[key]:
            names[key, op] = (
                f"{op}({description}) [value {key[1:]}]" if op != "rows" else "count(*)"
            )
        if requested[key] != ("rows",):
            for operand in "YZW"[: layout.width - 1]:
                detailed[key + "_" + operand] = (
                    f"Row value {key[1:]}: {description}. Which field is {operand}? Keep operands identical across its statistics.",
                    nums,
                )
    detailed["layout"] = (
        "Choose final display order. Default grouping fields first, then requested statistics in mention order.",
        {k: ", ".join(names[n] for n in order) for k, order in layouts.items()},
    )
    for i in range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1):
        detailed[f"s{i}"] = (
            f"Which result and direction are final sort key #{i}, including tie breaks?",
            {"stop": "No further ordering"}
            | {
                f"{n}{suffix}": names[slot] + " " + suffix.upper()
                for n, slot in enumerate(layouts["layout0"], 1)
                for suffix in ("asc", "desc")
            },
        )
    third = ask(client, state, detailed)
    votes = {
        k: v
        for k, v in (first | second | third).items()
        if k not in {"groups", "values"} and not k.endswith(("_stats", "_formula"))
    }
    for chosen, changes in alternatives(votes, limit=32):
        try:
            report = _report(
                schema,
                root,
                trees,
                fields,
                chosen,
                shapes,
                groups,
                layouts,
                restrictions,
                ns,
                shape,
            )
            yield (
                report,
                {
                    "row_expressions": len(values),
                    "statistics": width - len(groups),
                    "changes": changes,
                },
            )
        except InvalidPlan:
            continue
