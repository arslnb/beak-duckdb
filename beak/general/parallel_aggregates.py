"""Apply one additive measure and a shared dimension grain to independent sources."""

import re
from collections import defaultdict
from dataclasses import dataclass
from itertools import islice

from .algebra import Field, InvalidPlan, Output, Test, ident, literal_sql, numeric, temporal
from .align import Alignment, Branch
from .choices import alternatives, ask, best, count, distinct_slots
from .literals import _QUOTED, limits
from .pooled import _compatible, _roles
from .ranges import _calendar
from .report import DIRECTIONS, _order_options, _sort, constraints, periods
from .report_filters import category_lists

_SIGNAL = re.compile(
    r"\b(?:across|combin\w*|together|independent\w*|side.by.side|both|each other|"
    r"all (?:\w+ )?(?:sources|channels|tables)|separate\w*|every (?:source|channel|table))\b"
)


def _outputs(keys, measures):
    """Each source is counted once in the denominator, irrespective of its row count."""
    result = {f"k{i}": v for i, v in enumerate(keys)}
    result.update({f"m{i}": v for i, v in enumerate(measures)})
    total = "(" + " + ".join(measures) + ")"
    mean = f"({total} / {len(measures)})"
    result.update(total=total, mean=mean)
    for i, value in enumerate(measures):
        result[f"share{i}"] = f"(100.0 * {value} / nullif({total}, 0))"
        result[f"relative{i}"] = f"(100.0 * {value} / nullif({mean}, 0))"
    return result


@dataclass(frozen=True)
class Parallel:
    relations: tuple[Branch, ...]
    mode: str
    columns: tuple[str, ...]
    order: tuple
    limit: int | None
    zero: bool

    @property
    def root(self):
        return self.relations[0].root

    @property
    def tree(self):
        return ()

    def sql(self):
        keys = [f"k{i}" for i in range(len(self.relations[0].keys))]
        values = [f"m{i}" for i in range(len(self.relations))]
        if (
            self.mode == "full"
            and not self.zero
            and len(self.columns) == len(keys) + 1
            and set(self.columns) == {*keys, "total"}
            and all(
                r.keys == self.relations[0].keys and len(r.measures) == 1 for r in self.relations
            )
        ):
            # Only the combined total is visible. A second aggregation over
            # UNION ALL merges NULL keys and retains equal contributions.
            streams = "\nUNION ALL\n".join(r.sql() for r in self.relations)
            projection = ", ".join("sum(amount)" if c == "total" else c for c in self.columns)
            sql = (
                f"SELECT {projection}\nFROM (\n{streams}\n) AS combined({', '.join(keys)}, amount)"
            )
            sql += "\nGROUP BY " + ", ".join(keys)
        else:
            sql = self._aligned(keys, values)
        if self.order:
            sql += "\nORDER BY " + ", ".join(
                f"{i} {'DESC' if desc else 'ASC'}" for i, desc in self.order
            )
        if self.limit is not None:
            sql += f"\nLIMIT {int(self.limit)}"
        return sql

    def _aligned(self, keys, values):
        names = (*keys, *values)
        # Aggregate before joining, so a busy source cannot multiply another's totals.
        aligned = Alignment(self.relations, self.mode, names).sql()
        measures = [f"coalesce({m}, 0)" for m in values] if self.zero else values
        options = _outputs(keys, measures)
        if self.mode == "full" and not self.zero:
            # A pooled SUM ignores missing inputs but remains NULL for an all-NULL group.
            total = " + ".join(f"coalesce({m}, 0)" for m in values)
            options["total"] = (
                f"CASE WHEN coalesce({', '.join(values)}) IS NOT NULL THEN {total} END"
            )
        if (
            not set(self.columns) <= options.keys()
            or not set(self.columns) - set(keys)
            or len(self.columns) != len(set(self.columns))
        ):
            raise InvalidPlan("Missing or repeated aligned measure")
        sql = "SELECT " + ", ".join(options[k] for k in self.columns)
        sql += f"\nFROM (\n{aligned}\n) AS matched({', '.join(names)})"
        return sql


def _shared(schema, sources, tables, client, state):
    # A role is selected separately for each source, but the target key is shared.
    roles = _roles(client, schema, sources, set(tables) - set(sources), state)
    by_table = defaultdict(list)
    for (table, _), joins in roles.items():
        by_table[table].append(joins)
    return {t: paths[0] for t, paths in by_table.items() if len(paths) == 1}


def _conditions(field, schema, items, question):
    component = _calendar(field)
    if component and component[1] in {"year", "month", "quarter", "day"}:
        # One slot represents a reporting interval. A month number or day
        # alone cannot express the year when the calendar spans several.
        clocks = [
            Field(field.table, c, kind)
            for c, kind in schema.tables[field.table].items()
            if temporal(kind)
        ]
        if len(clocks) == 1:
            for item in items:
                if item.kind == "period" and item.start and item.end:
                    yield Test(clocks[0], "eq", item).sql()
    if field.kind == "VARCHAR":
        for group in category_lists(question):
            if len(group.names) > 1:
                yield group.predicate(field, "where")[1]
    # Use the dimension's own calendar buckets for "period containing date".
    if re.search(r"\b(?:containing|includes?|covering)\b", question, re.IGNORECASE):
        dates = list(dict.fromkeys(literal_sql(x) for x in items if x.kind == "date"))
        if dates and numeric(field.kind):
            for name, kind in schema.tables[field.table].items():
                if temporal(kind):
                    day = Field(field.table, name, kind)
                    yield (
                        f"{field.sql} IN (SELECT {field.sql} FROM {ident(field.table)} "
                        f"WHERE {day.sql} IN ({', '.join(dates)}))"
                    )
    yield from constraints(field, items, question.casefold())


def _filters(group, choices, slots, menus):
    """Membership on any version of a key is separate from the rows being summed."""
    row, witnesses = [], defaultdict(list)
    for i, f in enumerate(slots):
        test = menus[i][choices[f"predicate{i}"]]
        scope = choices[f"scope{i}"]
        if scope == "where":
            row.append(test)
        else:
            key = group[int(scope[1:])]
            if key.table != f.table:
                raise InvalidPlan("Unrelated membership dimension")
            witnesses[key].append(test)
    for key, tests in witnesses.items():
        predicate = " AND ".join(f"({test})" for test in tests)
        row.append(f"{key.sql} IN (SELECT {key.sql} FROM {ident(key.table)} WHERE {predicate})")
    return tuple(row)


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Recover repeated source plans using one vote per logical field or restriction."""
    text = _QUOTED.sub(" ", question.casefold())
    width = int(shape["width"])
    if not 1 <= width <= 12 or len(question) > 1800 or not _SIGNAL.search(text):
        return
    tables = {root, *(f.table for f in fields.values()), *(e.right for t in trees for e in t)}
    links = defaultdict(set)
    for e in schema.edges:
        if e.left in tables and e.right in tables and schema.is_lookup(e):
            links[e.right].add(e.left)
    owners = sorted({s for group in links.values() if len(group) >= 2 for s in group})
    if not 2 <= len(owners) <= 10:
        return
    state = request + "\nSchema:\n" + schema.describe(tables)
    tasks = {
        "mode": (
            "Does the report sum the same measure independently in multiple event sources by common dimensions?",
            {
                "skip": "No, different measures, raw event matching, or a single source",
                "full": "Include groups present in any requested source, including a pooled total",
                "inner": "Require every source to have records for each group",
            },
        ),
        "keys": ("Number of shared grouping columns?", count(4, 1)),
        "restrictions": (
            "Number of shared dimension filters including periods and eligibility conditions? Count one range or list as one condition.",
            count(5),
        ),
    }
    for i, owner in enumerate(owners):
        tasks[f"use{i}"] = (
            f"Does {owner} supply its own events to this repeated sum?",
            {"no": "No", "yes": "Yes"},
        )
    spec = best(ask(client, state, tasks))
    sources = tuple(t for i, t in enumerate(owners) if spec[f"use{i}"] == "yes")
    if spec["mode"] == "skip" or not 2 <= len(sources) <= 4:
        return
    # Numeric foreign keys often have the same names on every source, even
    # without an ID suffix. They identify a lookup, not an additive measure.
    identifiers = {(e.left, col) for e in schema.edges if schema.is_lookup(e) for col, _ in e.pairs}
    identifiers.update(
        (table, col)
        for table in sources
        for key in schema.unique_keys.get(table, ())
        for col in key
    )
    measures = {
        f"v{i}": tuple(Field(t, c, kind) for t, c in zip(sources, cols, strict=True))
        for i, ((_, kind), cols) in enumerate(_compatible(schema, sources).items())
        if numeric(kind) and identifiers.isdisjoint(zip(sources, cols, strict=True))
    }
    if not measures:
        return
    shared = _shared(schema, sources, tables, client, state)
    dims = [Field(t, c, kind) for t in sorted(shared) for c, kind in schema.tables[t].items()]
    nkeys, nfilters = int(spec["keys"]), int(spec["restrictions"])
    if not nkeys <= len(dims) <= 210:
        return
    dimensions = {f"d{i}": f for i, f in enumerate(dims)}
    labels = {k: f.label for k, f in dimensions.items()}
    state += "\nSum separately for " + ", ".join(sources) + ". Use a common reporting grain."
    binding = {
        "measure": (
            "Which aligned measure should be summed in each event source?",
            {k: " / ".join(f.label for f in group) for k, group in measures.items()},
        )
    }
    for i in range(nkeys):
        binding[f"key{i}"] = (f"Shared grouping column #{i + 1} of {nkeys}?", labels)
    for i in range(nfilters):
        binding[f"filter{i}"] = (
            f"Dimension field restricted by condition #{i + 1} of {nfilters} in mention order? Include eligibility filters and the calendar field used for the reporting period.",
            labels,
        )
    votes = ask(client, state, binding)
    votes = distinct_slots(votes, (f"key{i}" for i in range(nkeys)))
    # A filter slot represents an entire predicate, including both ends of a
    # period or all values in a list. Avoid losing a period or qualification
    # because two positions independently repeated the same attribute.
    picks = best(distinct_slots(votes, (f"filter{i}" for i in range(nfilters))))
    group = tuple(dimensions[picks[f"key{i}"]] for i in range(nkeys))
    slots = tuple(dimensions[picks[f"filter{i}"]] for i in range(nfilters))
    measure = measures[picks["measure"]]
    items = periods(question, today)
    menus, final = [], {}
    for i, field in enumerate(slots):
        choices = {
            str(j): test
            for j, test in enumerate(
                islice(dict.fromkeys(_conditions(field, schema, items, question)), 85)
            )
        }
        if not choices:
            return
        menus.append(choices)
        final[f"predicate{i}"] = (f"Exact restriction #{i + 1} for {field.label}?", choices)
        final[f"scope{i}"] = (
            f"Which rows does restriction #{i + 1} on {field.label} affect?",
            {"where": "Restrict every contributing event to matching rows"}
            | {
                f"k{j}": f"Qualify {f.label} if ANY dimension member matches, then include all members of that key"
                for j, f in enumerate(group)
                if f.table == field.table
            },
        )
    options = _outputs([f.label for f in group], [f"sum({f.label})" for f in measure])
    for i in range(width):
        final[f"out{i}"] = (f"Final column #{i + 1} in requested order?", options)
    explicit = width > 1 and re.search(r"\b(?:order|sort)(?:ed)? by\b", text)
    positions = range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1)
    if not explicit:
        for i in positions:
            final[f"s{i}"] = (
                f"Final sort key #{i}?",
                {"stop": "No more keys"} | _order_options(width),
            )
    ns = limits(question)
    final["limit"] = (
        "Maximum returned rows?",
        {"no": "No limit", "one": "One row"} | {k: str(v) for k, v in ns.items() if v != 1},
    )
    chosen = distinct_slots(ask(client, state, final), (f"out{i}" for i in range(width)))
    if explicit:
        # Bind ordering after projection so the voter can see the measure and
        # source associated with each displayed position.
        projection = [options[chosen[f"out{i}"]["choice"]] for i in range(width)]
        named = {
            f"{i}{d}": f"Column {i}: {label[:160]} {direction}"
            for i, label in enumerate(projection, 1)
            for d, direction in DIRECTIONS.items()
        }
        sort = {
            f"s{i}": (f"Final sort key #{i}?", {"stop": "No more keys"} | named) for i in positions
        }
        chosen.update(ask(client, state, sort))
    needed = sorted({f.table for f in (*group, *slots)})
    for pick, changes in alternatives(chosen, limit=16):
        tests = _filters(group, pick, slots, menus)
        relations = tuple(
            Branch(
                t,
                tuple(shared[dim][i] for dim in needed),
                tuple(Output(f) for f in group),
                (Output(measure[i], "sum"),),
                tests,
            )
            for i, t in enumerate(sources)
        )
        columns = tuple(pick[f"out{i}"] for i in range(width))
        limit = ns.get(pick["limit"], 1 if pick["limit"] == "one" else None)
        yield (
            Parallel(
                relations,
                spec["mode"],
                columns,
                _sort(pick, width),
                limit,
                shape.get("zero", False),
            ),
            {"parallel_aggregates": list(sources), "changes": changes},
        )
