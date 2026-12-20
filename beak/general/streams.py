"""Align independent event rows before aggregation or set membership."""

import re
from collections import defaultdict
from dataclasses import dataclass

from .algebra import (
    COMPARISONS,
    Field,
    InvalidPlan,
    Output,
    ident,
    literal_sql,
    numeric,
    string,
    temporal,
)
from .choices import OPS, TIME, alternatives, ask, best
from .literals import Literal, final_limit, limits, ranking_limits, thresholds
from .report import _order_options, _sort, constraints, periods
from .schema import Edge

_SIGNAL = re.compile(
    r"\b(?:combin\w*|pool\w*|together|across|jointly|both|either|common|intersect\w*|"
    r"overlap\w*|union|merg\w*|concatenat\w*|all (?:sources|channels|tables)|per source|pivot|side.by.side|"
    r"separate(?:ly)?|regardless of source)\b",
    re.IGNORECASE,
)
_MODES = {
    "events": "Combine event rows including duplicates before reporting totals, averages, groups or separate measures",
    "common": "Keep only grouping keys represented in ALL requested sources",
    "unique": "List distinct keys from ANY requested source, removing duplicates",
    "count_common": "One total count of distinct keys present in ALL sources",
    "count_unique": "One total count of distinct keys present in ANY source",
    "other": "Sources must be joined at the individual record level or no combination is required",
}
_RANK = re.compile(
    r"\b(?:top|bottom|best|worst|highest|lowest|largest|smallest|most|fewest|ties|rank\w*)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Column:
    op: str
    source: str | None = None
    grain: str = "plain"

    @property
    def group(self):
        return self.op in {"raw", "source"}


@dataclass(frozen=True)
class Stream:
    """One event source plus only the lookup paths needed by this branch."""

    root: str
    tree: tuple[Edge, ...]
    values: tuple[Field | None, ...]
    where: tuple[str, ...] = ()
    conditions: tuple[str, ...] = ()

    @property
    def tables(self):
        return (self.root, *(e.right for e in self.tree))

    def project(self, column, field, condition):
        if column.source and self.root != column.source:
            return "NULL"
        if column.op == "source":
            return string(self.root)
        if column.op == "count":
            expr = f"CASE WHEN {field.sql} IS NOT NULL THEN 1 END" if field else "1"
        elif not field:
            raise InvalidPlan("Missing aligned field")
        else:
            if column.grain not in TIME or (column.grain != "plain" and not temporal(field.kind)):
                raise InvalidPlan("Invalid time projection")
            expr = Output(field, calc=column.grain).expr()
        if condition:
            if column.group:
                raise InvalidPlan("Conditional keys are not supported")
            expr = f"CASE WHEN {condition} THEN {expr} END"
        return expr

    def sql(self, columns, index):
        if len(self.values) != len(columns) or (
            self.conditions and len(self.conditions) != len(columns)
        ):
            raise InvalidPlan("Unaligned stream")
        exprs = [
            self.project(column, field, self.conditions[i] if self.conditions else "")
            for i, (column, field) in enumerate(zip(columns, self.values, strict=True))
        ]
        if index is not None:
            exprs.append(str(int(index)))
        sql = f"SELECT {', '.join(exprs)} FROM {ident(self.root)}"
        for edge in self.tree:
            keys = " AND ".join(
                f"{ident(edge.left)}.{ident(a)} = {ident(edge.right)}.{ident(b)}"
                for a, b in edge.pairs
            )
            sql += f"\nJOIN {ident(edge.right)} ON {keys}"
        if self.where:
            sql += "\nWHERE " + " AND ".join(f"({test})" for test in self.where)
        return sql


def _family(kind):
    if numeric(kind):
        return "number"
    if temporal(kind):
        return "time"
    return kind


@dataclass(frozen=True)
class Ranking:
    """One-based projection positions, resolved only after pooling and grouping."""

    method: str
    partition: tuple[int, ...]
    order: tuple[tuple[int, bool], ...]
    places: int

    def sql(self, groups, projections):
        if self.method not in {"row_number", "rank", "dense_rank"} or not self.order:
            raise InvalidPlan("Missing group ranking")
        if not set(self.partition) < set(groups) or self.order[0][0] in groups:
            raise InvalidPlan("Rank a measure across distinct groups")
        if type(self.places) is not int or self.places < 1:
            raise InvalidPlan("Invalid rank cutoff")
        keys = ", ".join(projections[i - 1] for i in self.partition)
        spec = f"PARTITION BY {keys} " if keys else ""
        # A deterministic tie break belongs only to an exact row count.
        order = dict(self.order if self.method == "row_number" else self.order[:1])
        if self.method == "row_number":
            for i in groups:
                if i not in self.partition:
                    order.setdefault(i, False)
        if any(not 1 <= i <= len(projections) or i in self.partition for i in order):
            raise InvalidPlan("Invalid ordering position")
        keys = ", ".join(
            f"{projections[i - 1]} {'DESC' if desc else 'ASC'}" for i, desc in order.items()
        )
        score = projections[self.order[0][0] - 1]
        return (
            f"{score} IS NOT NULL AND {self.method}() OVER ({spec}ORDER BY {keys}) <= {self.places}"
        )


@dataclass(frozen=True)
class Streams:
    relations: tuple[Stream, ...]
    columns: tuple[Column, ...]
    mode: str
    order: tuple[tuple[int, bool], ...] = ()
    limit: int | None = None
    zero: bool = False
    having: tuple[tuple[int, str, Literal], ...] = ()
    ranking: Ranking | None = None

    @property
    def root(self):
        return self.relations[0].root

    @property
    def tree(self):
        # The binder registers each independent branch through relation.tables.
        return ()

    def _check(self):
        owners = {stream.root for stream in self.relations}
        if not 2 <= len(owners) <= 4 or len(owners) != len(self.relations):
            raise InvalidPlan("Expected two to four different event sources")
        if self.mode not in _MODES or self.mode == "other" or not self.columns:
            raise InvalidPlan("Invalid stream layout")
        if any(len(s.values) != len(self.columns) for s in self.relations):
            raise InvalidPlan("Unaligned stream")
        for i, col in enumerate(self.columns):
            if col.source and (col.group or col.source not in owners):
                raise InvalidPlan("Only measures may be restricted to a source")
            if col.op not in OPS and col.op != "source":
                raise InvalidPlan("Invalid aggregate")
            if col.op in {"source", "count"}:
                continue
            types = {
                _family(s.values[i].kind)
                for s in self.relations
                if s.values[i] and col.source in (None, s.root)
            }
            if len(types) != 1:
                raise InvalidPlan("Incompatible event columns")
            if col.op in {"sum", "avg", "median", "stddev_samp", "stddev_pop"} and types != {
                "number"
            }:
                raise InvalidPlan("Numeric measure required")

    def sql(self):
        self._check()
        groups = [i for i, col in enumerate(self.columns, 1) if col.group]
        aggregate = len(groups) < len(self.columns)
        if self.mode != "events" and not groups:
            raise InvalidPlan("Missing membership key")
        if aggregate and self.mode not in {"events", "common"}:
            raise InvalidPlan("Set membership requires key projections")
        if (self.having or self.ranking) and not (aggregate and groups):
            raise InvalidPlan("Post-aggregation operations require keys and measures")
        if self.mode != "events" and any(c.op == "source" for c in self.columns):
            raise InvalidPlan("A source label cannot be shared")
        # For a membership list or count, use true set operations on the
        # entire key. For totals, keep every event, even identical events.
        membership = self.mode != "events" and not aggregate
        common = self.mode in {"common", "count_common"}
        tag = common and aggregate
        operator = ("INTERSECT" if common else "UNION") if membership else "UNION ALL"
        union = f"\n{operator}\n".join(
            s.sql(self.columns, i if tag else None) for i, s in enumerate(self.relations)
        )
        names = [f"v{i}" for i in range(len(self.columns))]
        projections = []
        for name, column in zip(names, self.columns, strict=True):
            if column.group:
                expr = name
            else:
                expr = Output(Field("events", name, ""), column.op).expr()
                if self.zero and column.op in {"sum", "avg"}:
                    expr = f"coalesce({expr}, 0)"
            projections.append(expr)
        if self.mode.startswith("count_"):
            projections = ["count(*)"]
        if tag:
            names.append("source_key")
        sql = f"SELECT {', '.join(projections)}\nFROM (\n{union}\n) AS events({', '.join(names)})"
        if groups and aggregate:
            sql += "\nGROUP BY " + ", ".join(map(str, groups))
        having = [f"count(DISTINCT source_key) = {len(self.relations)}"] if tag else []
        for i, cmp, value in self.having:
            if (
                not 1 <= i <= len(projections)
                or i in groups
                or cmp not in COMPARISONS
                or value.kind != "number"
            ):
                raise InvalidPlan("Expected a numeric measure threshold")
            having.append(f"{projections[i - 1]} {COMPARISONS[cmp]} {literal_sql(value)}")
        if having:
            sql += "\nHAVING " + " AND ".join(having)
        if self.ranking:
            sql += "\nQUALIFY " + self.ranking.sql(groups, projections)
        if self.order and not self.mode.startswith("count_"):
            sql += "\nORDER BY " + ", ".join(
                f"{int(i)} {'DESC' if desc else 'ASC'}" for i, desc in self.order
            )
        if self.limit is not None:
            sql += f"\nLIMIT {int(self.limit)}"
        return sql


def _paths(schema, owner, owners, allowed, tree):
    # Never follow a lookup backwards into a sibling fact. Prefer a chosen
    # role when the original catalog has multiple possible foreign keys.
    preferred = {*tree, *(e.reverse() for e in tree)}
    links = defaultdict(list)
    for e in schema.edges:
        if e.left in allowed and e.right in allowed and e.right not in owners:
            links[e.left, e.right].append(e)
    graph = defaultdict(list)
    for edges in links.values():
        chosen = [e for e in edges if e in preferred] or edges
        if len(chosen) == 1:
            graph[chosen[0].left].append(chosen[0])
    paths = {owner: ()}
    queue = [owner]
    for node in queue:
        for edge in graph[node]:
            if edge.right not in paths:
                paths[edge.right] = (*paths[node], edge)
                queue.append(edge.right)
    return paths


def _outline(owners, width):
    tasks = {"mode": ("What combination of independent event sources is requested?", _MODES)}
    for i, owner in enumerate(owners):
        tasks[f"use{i}"] = (
            f"Is {owner} a requested input supplying its OWN events or membership keys? Ignore lookup-only tables.",
            {"yes": "Contributes its own records", "no": "Not an independent input"},
        )
    if width == 1:
        tasks["keys"] = (
            "For a count of distinct shared keys, how many fields form one key?",
            {str(i): str(i) for i in range(1, 6)},
        )
    return tasks


def _layout(width, mode, owners, paths, fields, items, text, sorts, ns):
    tasks = {}
    sets = mode in {"unique", "count_unique", "count_common"}
    for j in range(width):
        if not sets:
            tasks[f"op{j}"] = (
                f"After combining events, which final operation is requested for column {j + 1} of {width}?",
                OPS | {"source": "Show the event source name as a label"},
            )
            tasks[f"scope{j}"] = (
                f"Does column {j + 1} summarize a specific source separately? Group keys and pooled totals use all.",
                {"all": "All sources together"} | {f"t{i}": t for i, t in enumerate(owners)},
            )
    for i, owner in enumerate(owners):
        available = {k: f for k, f in fields.items() if f.table in paths[owner]}
        labels = {k: f.label for k, f in available.items()}
        for j in range(width):
            tasks[f"field{i}_{j}"] = (
                (
                    f"Which field gives the requested output at position {j + 1} of {width}, "
                    f"when reading {owner}? Use the exact requested label from a lookup table "
                    "when available. Use a foreign key only if the ID itself was requested. "
                    "For a count of records choose rows."
                ),
                labels if sets else {"rows": "Count events or unused in this source"} | labels,
            )
        for key, f in available.items():
            tests = list(dict.fromkeys(constraints(f, items, text)))[:60]
            if tests:
                tasks[f"where{i}_{key}"] = (
                    f"For events from {owner}, is {f.label} filtered across ALL output metrics? Ignore per-measure conditions and thresholds on aggregates. Respect the same time period on each input when applicable.",
                    {"no": "No restriction"} | {f"c{k}": test for k, test in enumerate(tests)},
                )
    if not mode.startswith("count_"):
        for i in range(1, min(width, max(sorts, 2)) + 1):
            tasks[f"s{i}"] = (
                f"Final sort key #{i} including tie breaks?",
                {"stop": "No further key"} | _order_options(width),
            )
        tasks["limit"] = (
            "Maximum result rows, ignoring filter values?",
            {"no": "Unlimited", "one": "One winner"} | {k: str(v) for k, v in ns.items() if v != 1},
        )
    return tasks


def _details(width, owners, fields, chosen, tasks, question):
    details = {}
    predicates = {}
    measures = sum(chosen.get(f"op{i}", "raw") not in {"raw", "source"} for i in range(width))
    for j in range(width):
        op = chosen.get(f"op{j}", "raw")
        aligned = [fields.get(chosen[f"field{i}_{j}"]) for i in range(len(owners))]
        if op == "raw" and any(f and temporal(f.kind) for f in aligned):
            details[f"time{j}"] = (f"Time grain for grouping key {j + 1}?", TIME)
        if op in {"source", "raw"} or chosen.get(f"scope{j}") != "all":
            continue
        if measures < 2 and not re.search(
            r"\b(?:only|when|conditional|pivot|zero)\b", question, re.IGNORECASE
        ):
            continue
        for i, owner in enumerate(owners):
            prefix = f"where{i}_"
            options = {}
            for name, (_, choices) in tasks.items():
                if name.startswith(prefix):
                    for code, test in choices.items():
                        if code != "no" and code != chosen[name] and len(options) < 100:
                            options[f"p{len(options)}"] = (fields[name[len(prefix) :]], test)
            if options:
                key = f"when{i}_{j}"
                predicates[key] = options
                details[key] = (
                    f"Any explicit condition specific ONLY to measure {j + 1} ({op}) on {owner}? Ignore global filters.",
                    {"no": "Use all qualifying rows"}
                    | {k: test for k, (_, test) in options.items()},
                )
    return details, predicates


def _group_tasks(width, owners, chosen, tasks, bounds, places, rank):
    groups, metrics = {}, {}
    for j in range(width):
        op = chosen.get(f"op{j}", "raw")
        scope = chosen.get(f"scope{j}", "all")
        values = []
        for i, owner in enumerate(owners):
            if scope in {"all", f"t{i}"}:
                key = f"field{i}_{j}"
                values.append(owner if chosen[key] == "rows" else tasks[key][1][chosen[key]])
        names = ", ".join(dict.fromkeys(values)) if op != "source" else "source"
        target = groups if op in {"raw", "source"} else metrics
        target[str(j + 1)] = f"Column {j + 1}: {op}({names})"
    if not groups or not metrics:
        return {}
    details = {
        f"having{i}": (
            f"Which grouped measure must satisfy {COMPARISONS[cmp]} {value.value} AFTER combining the sources? Ignore individual event filters and limits.",
            {"no": "No such group threshold"} | metrics,
        )
        for i, (cmp, value) in enumerate(bounds)
    }
    if not rank:
        return details
    details["rank"] = (
        "How are winning groups selected after aggregation? Ignore final display limits.",
        {
            "no": "No ranking or ordinary global limit",
            "row_number": "Exact number per partition",
            "rank": "Include tied groups at cutoff",
            "dense_rank": "Top distinct score levels",
        },
    )
    for key, label in groups.items():
        details["part" + key] = (
            f"Does the ranking restart for each value of {label}? Exclude the competing groups themselves.",
            {"no": "No", "yes": "Partition by this column"},
        )
    details["places"] = (
        "Number of winning places per competition, excluding the final display limit?",
        {"one": "Single winner"} | {k: str(n) for k, n in places.items() if n > 1},
    )
    directions = _order_options(width)
    details["score"] = (
        "Which grouped measure determines winners, and in what direction?",
        {k + d: label + " " + d.upper() for k, label in metrics.items() for d in ("desc", "asc")},
    )
    details["tie"] = (
        "Explicit tie breaker within the competition? Ignore final sorting.",
        {"stop": "None"} | directions,
    )
    return details


def _branch(i, owner, columns, paths, fields, tasks, predicates, chosen):
    required = set()
    values = []
    conditions = []
    for j, column in enumerate(columns):
        f = fields.get(chosen[f"field{i}_{j}"])
        if column.op == "source" or column.source not in (None, owner):
            f = None
        if f:
            required.add(f.table)
        values.append(f)
        key = f"when{i}_{j}"
        condition = ""
        if chosen.get(key, "no") != "no":
            restriction, condition = predicates[key][chosen[key]]
            required.add(restriction.table)
        conditions.append(condition)
    where = []
    prefix = f"where{i}_"
    for key, choice in chosen.items():
        if key.startswith(prefix) and choice != "no":
            required.add(fields[key[len(prefix) :]].table)
            where.append(tasks[key][1][choice])
    tree = tuple(dict.fromkeys(e for name in sorted(required) for e in paths[name]))
    return Stream(owner, tree, tuple(values), tuple(where), tuple(conditions))


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Align 2–4 separate sets of events, even if no join links the sources."""
    if not _SIGNAL.search(question) and shape.get("set", "none") == "none":
        return
    tables = {f.table for f in fields.values()}
    if len(tables) < 2 or len(fields) > 65:
        return
    allowed = tables | {e.right for tree in trees for e in tree} | {root}
    lookup = {e.right for e in schema.edges if e.left in allowed}
    possible = sorted(tables - lookup)
    if not 2 <= len(possible) <= 12:
        return
    width = int(shape["width"])
    if width > 12:
        return
    state = request + "\n" + schema.describe(allowed)
    outline = best(ask(client, state, _outline(possible, width)))
    owners = [name for i, name in enumerate(possible) if outline[f"use{i}"] == "yes"]
    mode = outline["mode"]
    if mode == "other" or not 2 <= len(owners) <= 4:
        return
    if mode.startswith("count_"):
        if width != 1:
            return
        width = int(outline["keys"])
    paths = {
        owner: _paths(schema, owner, owners, allowed, trees[0] if trees else ()) for owner in owners
    }
    state += "\nIndependent inputs: " + ", ".join(owners) + ". Operation: " + _MODES[mode]
    ns = limits(question)
    tasks = _layout(
        width,
        mode,
        owners,
        paths,
        fields,
        periods(question, today),
        question.casefold(),
        int(shape.get("sorts", 0)),
        ns,
    )
    votes = ask(client, state, tasks)
    initial = best(votes)
    details, predicates = _details(width, owners, fields, initial, tasks, question)
    bounds = list(thresholds(question))[:4]
    cap = shape.get("row_limit") or final_limit(question)
    places = ranking_limits(question, cap)
    rank = shape.get("window") == "top" or _RANK.search(question)
    if bounds or rank:
        details.update(_group_tasks(width, owners, initial, tasks, bounds, places, rank))
    votes.update(ask(client, state, details))
    mapping = {f"t{i}": name for i, name in enumerate(owners)}
    for chosen, changes in alternatives(votes, limit=40):
        columns = tuple(
            Column(
                chosen.get(f"op{j}", "raw"),
                mapping.get(chosen.get(f"scope{j}")),
                chosen.get(f"time{j}", "plain"),
            )
            for j in range(width)
        )
        streams = tuple(
            _branch(i, owner, columns, paths[owner], fields, tasks, predicates, chosen)
            for i, owner in enumerate(owners)
        )
        limit = ns.get(chosen.get("limit"), 1 if chosen.get("limit") == "one" else None)
        having = tuple(
            (int(chosen[f"having{i}"]), cmp, value)
            for i, (cmp, value) in enumerate(bounds)
            if chosen.get(f"having{i}", "no") != "no"
        )
        ranking = None
        if chosen.get("rank", "no") != "no":
            parts = tuple(i for i in range(1, width + 1) if chosen.get(f"part{i}") == "yes")
            order = _sort({"s1": chosen["score"], "s2": chosen["tie"]}, width)
            ranking = Ranking(chosen["rank"], parts, order, places.get(chosen["places"], 1))
            limit = cap
        yield (
            Streams(
                streams,
                columns,
                mode,
                _sort(chosen, width),
                limit,
                shape.get("zero", False),
                having,
                ranking,
            ),
            {"streams": owners, "alignment": changes},
        )
