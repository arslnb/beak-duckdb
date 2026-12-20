"""Hierarchical reports with explicit grouping bits and optional peer ranks."""

import re
from dataclasses import dataclass, replace
from itertools import combinations, pairwise, permutations

from .algebra import Field, InvalidPlan, Output, ident, numeric, temporal
from .choices import TIME, alternatives, ask, best, count, distinct_slots
from .literals import _QUOTED, ranking_limits
from .ranges import composite_constraints
from .report import _sort, constraints, periods

_HIERARCHY = re.compile(
    r"\b(?:sub[ -]?totals?|grand[ -]?totals?|roll[ -]?ups?|hierarchical totals?|"
    r"grouping[ _-](?:sets?|id|flags?|indicators?|levels?))\b|\bgrouping\s*\("
)
_SHARE = re.compile(
    r"(?:\b(?:shares?|fractions?|proportions?|percent(?:age)?s?)|%) of (?:the )?grand[ -]?total\b"
)
_RANK = re.compile(r"\b(?:ranks?|ranked|ranking|positions?|row[ _-]?numbers?|dense_rank)\b")
_KINDS = {
    "sum": "Sum of X",
    "avg": "Average of X",
    "rows": "Count rows",
    "count": "Count non-null X",
    "unique": "Count distinct X",
    "ratio": "Ratio SUM(X) / SUM(Y), e.g. a margin when X is the gain",
    "margin": "Relative difference (SUM(X) - SUM(Y)) / SUM(X)",
    "pct_ratio": "100 times SUM(X) / SUM(Y)",
    "pct_margin": "100 times (SUM(X) - SUM(Y)) / SUM(X)",
    "difference": "SUM(X) - SUM(Y)",
    "product": "Sum of row products X * Y",
}
_BINARY = {"ratio", "margin", "pct_ratio", "pct_margin", "difference", "product"}
_RANKS = {
    "none": "No returned rank; sorting alone does not require a rank column",
    "rank": "Rank with ties and gaps after ties",
    "dense_rank": "Rank with ties but no gaps",
    "row_number": "Distinct sequential position even for equal values",
}


@dataclass(frozen=True)
class Measure:
    kind: str
    x: Field
    y: Field | None = None

    def expr(self):
        if self.kind == "rows":
            return "count(*)"
        if self.kind in {"count", "unique"}:
            return Output(self.x, self.kind).expr()
        if not numeric(self.x.kind):
            raise InvalidPlan("Expected a numeric subtotal field")
        if self.kind in {"sum", "avg"}:
            return Output(self.x, self.kind).expr()
        if self.kind not in _BINARY or not self.y or not numeric(self.y.kind):
            raise InvalidPlan("Invalid subtotal measure")
        if self.kind == "product":
            return Output(self.x, "sum", "mul", self.y).expr()
        x, y = (Output(f, "sum").expr() for f in (self.x, self.y))
        if self.kind == "difference":
            return f"({x} - {y})"
        numerator, denominator = (f"({x} - {y})", x) if self.kind.endswith("margin") else (x, y)
        scale = "100.0 * " if self.kind.startswith("pct_") else ""
        return f"({scale}{numerator} / nullif({denominator}, 0))"


@dataclass(frozen=True)
class Subtotals:
    root: str
    tree: tuple
    keys: tuple[Output, ...]
    measures: tuple[Measure, ...]
    columns: tuple[str, ...]
    depths: tuple[int, ...]
    reverse: bool = False
    rank: str = "none"
    rank_by: Measure | None = None
    scope: str = "parent"
    descending: bool = True
    filters: tuple[str, ...] = ()
    preserve: bool = False
    order: tuple = ()
    limit: int | None = None
    detail_keys: tuple[str, ...] = ()
    nulls: str | None = None

    def _rank(self, path, level):
        if self.rank not in _RANKS or self.rank == "none" or not self.rank_by:
            raise InvalidPlan("Invalid peer rank")
        partition = [level]
        if self.scope == "parent":
            # At depth d the parent is the first d-1 keys. Only keep a key
            # when its child is present, including an actual NULL-valued child.
            partition.extend(
                f"CASE WHEN grouping({child}) = 0 THEN {parent} END"
                for parent, child in pairwise(path)
            )
        elif self.scope != "level":
            raise InvalidPlan("Unknown rank scope")
        direction = "DESC" if self.descending else "ASC"
        sort = f"{self.rank_by.expr()} {direction}"
        if self.rank == "row_number":
            sort += ", " + ", ".join(path)
        return f"{self.rank}() OVER (PARTITION BY {', '.join(partition)} ORDER BY {sort})"

    def sql(self):
        keys = [key.expr() for key in self.keys]
        path = keys[::-1] if self.reverse else keys
        n = len(keys)
        if not 1 <= n <= 5 or len(set(keys)) != n:
            raise InvalidPlan("Expected distinct hierarchy keys")
        if n not in self.depths or not set(self.depths) <= set(range(n + 1)):
            raise InvalidPlan("Unsupported hierarchy levels")
        clauses = [f"grouping({key})" for key in keys]
        mask = f"grouping_id({', '.join(path)})"
        slots = {f"g{i}": k for i, k in enumerate(keys, 1)}
        slots.update({f"flag{i}": c for i, c in enumerate(clauses, 1)})
        slots.update({f"m{i}": m.expr() for i, m in enumerate(self.measures, 1)})
        slots.update(
            level=" + ".join(clauses),
            mask=mask,
            subtotal=f"grouping({path[-1]})",
            grand=f"grouping({path[0]})",
        )
        if self.rank != "none":
            slots["rank"] = self._rank(path, mask)
        if not self.columns or not set(self.columns) <= slots.keys():
            raise InvalidPlan("Invalid subtotal projection")
        projection = [slots[k] for k in self.columns]
        if len(projection) != len(set(projection)):
            raise InvalidPlan("Repeated subtotal output")
        sql = f"SELECT {', '.join(projection)}\nFROM {ident(self.root)}"
        for edge in self.tree:
            predicate = " AND ".join(
                f"{ident(edge.left)}.{ident(a)} = {ident(edge.right)}.{ident(b)}"
                for a, b in edge.pairs
            )
            sql += f"\n{'LEFT ' if self.preserve else ''}JOIN {ident(edge.right)} ON {predicate}"
        if self.filters:
            sql += "\nWHERE " + " AND ".join(f"({test})" for test in self.filters)
        if set(self.depths) == set(range(n + 1)):
            sql += f"\nGROUP BY ROLLUP ({', '.join(path)})"
        else:
            sets = ", ".join(f"({', '.join(path[:d])})" for d in self.depths)
            sql += f"\nGROUP BY GROUPING SETS ({sets})"
        if self.order:
            order = []
            for i, desc in self.order:
                if not 1 <= i <= len(self.columns):
                    raise InvalidPlan("Missing sort column")
                key = self.columns[i - 1]
                expr = str(int(i))
                if key in self.detail_keys:
                    # Sorting by the raw parent key here would reorder sibling
                    # subtotals that should instead compete by their measure.
                    expr = f"CASE WHEN {mask} = 0 THEN {slots[key]} END"
                clause = expr + (" DESC" if desc else " ASC")
                if self.detail_keys and self.nulls in {"first", "last"}:
                    clause += f" NULLS {self.nulls.upper()}"
                order.append(clause)
            sql += "\nORDER BY " + ", ".join(order)
        if self.limit is not None:
            sql += f"\nLIMIT {int(self.limit)}"
        return sql


def _depths(n):
    """Return the detail rows plus each non-empty subset of shallower levels."""
    options = {}
    for size in range(n, 0, -1):
        for levels in combinations(range(n - 1, -1, -1), size):
            key = "full" if size == n else "depths_" + "_".join(map(str, levels))
            options[key] = (n, *levels)
    return options


def _flags(n):
    flags = tuple(f"flag{i + 1}" for i in range(n))
    return {
        "none": (),
        "each": flags,
        "subtotal": ("subtotal",),
        "grand": ("grand",),
        "level": ("level",),
        "mask": ("mask",),
        **({"each_level": (*flags, "level"), "each_mask": (*flags, "mask")} if n > 1 else {}),
        **{key: (key,) for key in flags},
    }


def _layouts(groups, measures, flags, ranked):
    blocks = {"k": groups, "m": measures, "f": flags, "r": ("rank",) if ranked else ()}
    active = [key for key, block in blocks.items() if block]
    return {
        "".join(order): tuple(slot for name in order for slot in blocks[name])
        for order in permutations(active)
    }


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Propose only reports explicitly requesting rows at multiple grains."""
    text = question.casefold()
    plain = _QUOTED.sub(" ", text)
    if not _HIERARCHY.search(_SHARE.sub(" ", plain)) or not trees or not fields or len(fields) > 60:
        return
    if shape.get("join") == "anti" or shape.get("having") == "yes":
        return
    if any(shape.get(k, "none") != "none" for k in ("set", "reduce")):
        return
    state = request + "\nSchema:\n" + schema.describe({f.table for f in fields.values()})
    labels = {k: f.label for k, f in fields.items()}
    nums = {k: f.label for k, f in fields.items() if numeric(f.kind)}
    tasks = {
        "groups": (
            "How many grouping keys define the finest detail? Exclude flags and metrics.",
            count(5, 1),
        ),
        "measures": (
            "How many numeric statistics are returned? Ignore flags, level and rank. Count a returned ratio once.",
            count(4, 1),
        ),
        "tree": (
            "Which join path provides the detailed rows?",
            {
                str(i): ", ".join(f"{e.left}.{a}={e.right}.{b}" for e in t for a, b in e.pairs)
                or root
                for i, t in enumerate(trees)
            },
        ),
        "rank": (
            "Is a rank column requested, and how are tied values ranked?",
            _RANKS
            if _RANK.search(plain) or shape.get("window") in _RANKS.keys() - {"none"}
            else {"none": "No"},
        ),
    }
    ns = ranking_limits(question, shape.get("row_limit"))
    tasks["limit"] = (
        "Limit after ordering all rows including totals?",
        {"no": "Unlimited"} | {k: str(v) for k, v in ns.items()},
    )
    items = periods(question, today)
    joint = composite_constraints(fields, items, text)
    filters = {}
    for k, field in fields.items():
        tests = dict.fromkeys(
            [*joint.get(k, ()), *constraints(replace(field, terms=()), items, text)]
        )
        if tests:
            key = "where_" + k
            filters[key] = {f"w{i}": test for i, test in enumerate(list(tests)[:48])}
            tasks[key] = (
                f"Which restriction on {field.label} applies before grouping? Exclude grouping flags, ranks and null placement.",
                {"no": "No filter"} | filters[key],
            )
    first = ask(client, state, tasks)
    initial = best(first)
    n = int(initial["groups"])
    groups = tuple(f"g{i + 1}" for i in range(n))
    measures = tuple(f"m{i + 1}" for i in range(int(initial["measures"])))
    ranked = initial["rank"] != "none"
    flags = _flags(n)
    depths = _depths(n)
    names = {
        "subtotal": "One 0/1 flag for any subtotal including grand total",
        "grand": "One 0/1 flag only for the grand total",
        "level": "Level number, how many keys are rolled up (0 detail)",
        "mask": "GROUPING_ID bit mask",
        "rank": initial["rank"],
        **{f"flag{i + 1}": f"GROUPING(key {i + 1})" for i in range(n)},
    }
    parts = {
        "flags": (
            "Which grouping indicators should be displayed?",
            {k: ", ".join(names[j] for j in v) or "None" for k, v in flags.items()},
        ),
        "levels": (
            "Which rows accompany the full detail? Each subtotal retains the specified number of outer hierarchy keys.",
            {
                k: ", ".join(f"subtotal keeping {d} keys" if d else "grand total" for d in v[1:])
                for k, v in depths.items()
            },
        ),
    }
    for i, key in enumerate(groups, 1):
        parts[key] = (f"Grouping key {i} in requested display order (not the sort order)?", labels)
    kinds = _KINDS if nums else {k: _KINDS[k] for k in ("rows", "count", "unique")}
    for i, key in enumerate(measures, 1):
        parts[key] = (
            f"Statistic {i} in requested display order? Evaluate separately at every hierarchy level.",
            kinds,
        )
        parts[key + "_x"] = (
            f"Main operand X of statistic {i}? For a ratio select the numerator, for a relative difference use the base amount.",
            labels,
        )
    if ranked:
        parts["scope"] = (
            "Which groups compete in each rank?",
            {
                "parent": "Reset within each immediate parent and hierarchy level. Subtotals compete with siblings.",
                "level": "Reset by level only. All groups at the same depth compete.",
            },
        )
        parts["direction"] = ("Which value ranks first?", {"desc": "Largest", "asc": "Smallest"})
        parts["rank_by"] = (
            "Which statistic determines rank? Use an extra expression only if it is not returned.",
            {k: f"Returned statistic {i}" for i, k in enumerate(measures, 1)}
            | ({k: "Unreturned " + _KINDS[k] for k in ("sum", "ratio", "margin")} if nums else {}),
        )
    second = distinct_slots(ask(client, state, parts), groups)
    outline = best(second)
    shown = flags[outline["flags"]]
    layouts = _layouts(groups, measures, shown, ranked)
    detail = {}
    for key in groups:
        names[key] = labels[outline[key]]
        if temporal(fields[outline[key]].kind):
            detail["time_" + key] = (f"Calendar grain for {names[key]}?", TIME)
    if n > 1 and not shape.get("reverse_rollup"):
        detail["path"] = (
            "In what hierarchy, from outermost to innermost, are the grouping keys nested?",
            {
                "normal": " then ".join(names[k] for k in groups),
                "reverse": " then ".join(names[k] for k in reversed(groups)),
            },
        )
    for key in measures:
        op = outline[key]
        names[key] = _KINDS[op].replace("X", labels[outline[key + "_x"]])
        if op in _BINARY:
            detail[key + "_y"] = (f"Second operand Y of {names[key]}?", nums)
    rank_by = outline.get("rank_by")
    if ranked and rank_by not in measures:
        detail["rank_x"] = (f"Operand X for ranking by {_KINDS[rank_by]}?", nums)
        if rank_by in _BINARY:
            detail["rank_y"] = (f"Operand Y for ranking by {_KINDS[rank_by]}?", nums)
    detail["layout"] = (
        "Requested output column sequence?",
        {k: ", ".join(names[j] for j in v) for k, v in layouts.items()},
    )
    base = next(iter(layouts.values()))
    for i in range(1, min(len(base), max(4, int(shape.get("sorts", 0)))) + 1):
        detail[f"s{i}"] = (
            f"Final display sort key {i}? Distinguish ordering rows from computing ranks.",
            {"stop": "No more ordering"}
            | {
                f"{j}{d}": names[slot] + " " + d.upper()
                for j, slot in enumerate(base, 1)
                for d in ("asc", "desc")
            },
        )
    scoped = re.search(
        r"\b(?:detail(?:ed)?(?: rows?)? only|only (?:for |on |at )?(?:the )?detail|"
        r"when (?:the )?(?:grouping )?level (?:is |=[ ]?)?(?:0|zero))\b",
        plain,
    )
    if scoped:
        for key in groups:
            detail["scope_" + key] = (
                f"Should {names[key]} be a sorting criterion for detail rows only, so subtotal rows are free to sort by other keys?",
                {"all": "Always or not a sort key", "detail": "Only for detail rows"},
            )
    third = ask(client, state, detail)
    frozen = {"groups", "measures", "rank", "rank_by", "flags", *measures}
    votes = {k: v for k, v in (first | second | third).items() if k not in frozen}
    for chosen, changes in alternatives(votes, limit=32):
        keys = tuple(
            Output(fields[chosen[k]], calc=chosen.get("time_" + k, "plain")) for k in groups
        )
        if any(o.calc != "plain" and not temporal(o.field.kind) for o in keys):
            continue
        metrics = {
            k: Measure(outline[k], fields[chosen[k + "_x"]], fields.get(chosen.get(k + "_y")))
            for k in measures
        }
        target = metrics.get(rank_by)
        if ranked and not target:
            target = Measure(rank_by, fields[chosen["rank_x"]], fields.get(chosen.get("rank_y")))
        columns = layouts[chosen["layout"]]
        order = tuple(
            (columns.index(base[i - 1]) + 1, desc) for i, desc in _sort(chosen, len(base))
        )
        if shape.get("sort_groups") and order:
            positions = [columns.index(k) + 1 for k in groups]
            directions = dict(order)
            order = tuple((i, d) for i, d in order if i not in positions) + tuple(
                (i, directions.get(i, False)) for i in positions
            )
        plan = Subtotals(
            root,
            tuple(trees[int(chosen["tree"])]),
            keys,
            tuple(metrics.values()),
            columns,
            depths[chosen["levels"]],
            reverse=bool(shape.get("reverse_rollup") or chosen.get("path") == "reverse"),
            rank=initial["rank"],
            rank_by=target,
            scope=chosen.get("scope", "parent"),
            descending=chosen.get("direction") != "asc",
            filters=tuple(opts[chosen[k]] for k, opts in filters.items() if chosen[k] != "no"),
            preserve=shape.get("join") == "left",
            order=order,
            limit=ns.get(chosen["limit"]),
            detail_keys=tuple(k for k in groups if chosen.get("scope_" + k) == "detail"),
            nulls=shape.get("nulls"),
        )
        yield plan, {"subtotal_depths": plan.depths, "rank": plan.rank, "changes": changes}
