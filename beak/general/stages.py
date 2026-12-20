"""Compile a bounded DAG of key sets and measures, then a final report.

A derived relation has an explicit grain, a lineage for each key and real
DuckDB types. A child can be consumed as a set (semi/anti), a lookup, a
scalar, or the input of another aggregation. No query rows are read.
"""

import re
from dataclasses import dataclass
from itertools import chain

import duckdb

from . import display_terms, stage_filters
from .algebra import (
    COMPARISONS,
    Field,
    InvalidPlan,
    Output,
    _check_sql,
    ident,
    literal_sql,
    numeric,
    temporal,
)
from .choices import alternatives, ask, count, distinct_slots
from .literals import limits, thresholds
from .ranges import composite_constraints
from .report import _order_options, _sort, constraints, periods
from .schema import Edge, Schema
from .stage_search import select
from .stages_operands import comparisons

_JOIN = {
    "inner": "Match and use columns from both sides",
    "left": "Keep all main rows and attach matching measures, even if missing",
    "semi": "Require a matching key without repeating the main row",
    "anti": "Exclude the main row if the key occurs in this set",
}
_ROLE = {
    "set": "Distinct qualifying keys. Can filter the next query with presence or absence.",
    "group": "Aggregate per key or combination of keys. May also test HAVING.",
    "scalar": "One aggregate across an entire population with no grouping.",
}
_SCOPE = re.compile(
    r"\b(?:per|each|both|any|every|without|no|none|never|only|another|also|"
    r"distinct|at least|more|less|exceed\w*|below|above|different|same|"
    r"compare\w*|ratio|median|average|mean|first|last|earliest|latest|"
    r"total\w*|matching|matched|having|groups?|across|by)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Program:
    root: str
    input_tables: tuple[str, ...]
    statement: str
    tree: tuple = ()

    def sql(self):
        return self.statement


@dataclass(frozen=True)
class Relation:
    name: str
    statement: str
    keys: tuple[Output, ...]
    columns: tuple[Field, ...]
    dependencies: frozenset[str]

    @property
    def definition(self):
        return f"{ident(self.name)} AS (\n{self.statement}\n)"

    def link(self, outer):
        """The full grain must match before exposing measures to another stage."""
        if len(outer) != len(self.keys) or len(set(outer)) < len(outer):
            raise InvalidPlan("Incomplete or repeated join key")
        tests = []
        for field, key, spec in zip(outer, self.columns, self.keys):
            if spec.calc != "plain" and not temporal(field.kind):
                raise InvalidPlan("A transformed date key requires a matching temporal field")
            expr = Output(field, calc=spec.calc).expr()
            tests.append(f"{expr} = {key.sql}")
        return " AND ".join(tests)


def _cte(inputs, sql):
    if not inputs:
        return sql
    return "WITH " + ",\n".join(x.definition for x in inputs) + "\n" + sql


def _relation(con, schema, made, previous, name, sql, keys, aliases, dependencies):
    statement = _cte(previous, sql)
    tables = {x.lower() for x in schema.tables}
    _check_sql(con, schema, statement, schema.tables, made, tables)
    described = con.execute("DESCRIBE " + statement).fetchall()
    if tuple(r[0] for r in described) != aliases:
        raise InvalidPlan("Unexpected column aliases")
    cols = tuple(Field(name, r[0], r[1]) for r in described)
    return Relation(name, sql, keys, cols, frozenset(dependencies))


def _fields(schema, tables, previous):
    fields = [
        Field(t, c, kind, schema.terms.get((t, c), ()))
        for t, cols in schema.tables.items()
        if t in tables
        for c, kind in cols.items()
    ]
    fields.extend(f for r in previous if r.name in tables for f in r.columns)
    return {f"c{i}": f for i, f in enumerate(fields)}


def _menu(items):
    return {f"v{i}": s for i, s in enumerate(dict.fromkeys(items))}


def _outline(client, state, tables):
    menu = {f"t{i}": t for i, t in enumerate(tables)}
    tasks = {
        "depth": (
            (
                "Break the request into SQL SELECT blocks. How many intermediate blocks BEFORE "
                "the final SELECT? Use one per independent key set, per-key summary, or scalar "
                "baseline. A filtered lookup or a date dimension alone needs none."
            ),
            {"0": "No intermediate results", "1": "One", "2": "Two", "3": "Three"},
        )
    }
    for i in range(3):
        tasks[f"role{i}"] = (f"Purpose of intermediate result #{i + 1} in dependency order?", _ROLE)
        tasks[f"source{i}"] = (
            (
                f"Which table supplies the input rows to intermediate result #{i + 1}? "
                "Choose an earlier result only for a genuine second aggregation of its measures."
            ),
            menu | {f"prior{j}": f"Intermediate result #{j + 1}" for j in range(i)},
        )
    plan = select(client, ask(client, state, tasks), tasks, 0, "outline")
    return [
        (
            plan[f"role{i}"],
            menu[plan[f"source{i}"]] if plan[f"source{i}"] in menu else int(plan[f"source{i}"][5:]),
        )
        for i in range(int(plan["depth"]))
    ]


def _expressions(field, fields, text):
    if not field:
        yield Output(None, "count")
        return
    yield Output(field)
    for op in ("unique", "count", "min", "max"):
        yield Output(field, op)
    if temporal(field.kind):
        for unit in ("year", "quarter", "month", "week", "day"):
            yield Output(field, calc=unit)
            if unit != "week":
                yield Output(field, calc=unit + "_num")
    if numeric(field.kind):
        for op in ("sum", "avg", "median", "stddev_samp"):
            yield Output(field, op)
        if re.search(
            r"\b(?:coefficients? of variation|cv|standard deviations?.{0,80}(?:divided by|over) "
            r"(?:the |a |nonzero )*(?:mean|average))\b",
            text,
        ):
            yield Output(field, "coefficient")
        if re.search(r"\b(?:spread|difference between (?:highest|lowest|maximum|minimum))\b", text):
            yield Output(field, "spread")
        if re.search(
            r"\b(?:ratio|divide\w*|per|times|difference|minus|less|product|multiply\w*|"
            r"multiplied|discount\w*|fraction|percent\w*|share)\b",
            text,
        ):
            for g in fields:
                if not numeric(g.kind) or field == g:
                    continue
                for calc in ("sub", "div", "mul", "add", "discount"):
                    yield Output(field, "raw", calc, g)
                    yield Output(field, "sum", calc, g)
                yield Output(field, "sum", "ratio", g)


def _numbers(text, items):
    values = dict.fromkeys(literal_sql(x) for x in items if x.kind == "number")
    for pattern, value in (
        (r"\bhalf\b", "0.5"),
        (r"\b(?:twice|double)\b", "2"),
        (r"\b(?:positive|negative|zero)\b", "0"),
    ):
        if re.search(pattern, text):
            values[value] = None
    return list(values)[:20]


def _compatible(a, b):
    return (
        a.kind == b.kind
        or (numeric(a.kind) and numeric(b.kind))
        or (temporal(a.kind) and temporal(b.kind))
    )


def _join_keys(client, state, fields, sources, previous):
    # Each grouped input may attach on keys from different relations.
    tasks, options = {}, {}
    pending = set(sources) & {r.name for r in previous}
    for r in previous:
        if r.name not in sources:
            continue
        for i, key in enumerate(r.columns[: len(r.keys)]):
            slot = f"join{r.name}_{i}"
            options[slot] = {
                k: f
                for k, f in fields.items()
                if f.table not in pending
                and (temporal(f.kind) if r.keys[i].calc != "plain" else _compatible(f, key))
            }
            if not options[slot]:
                raise InvalidPlan("No matching key in outer scope")
            tasks[slot] = (
                (
                    f"Which column joins to {key.label} (grouped by {r.keys[i].expr()})? "
                    "Choose the matching ID for this relationship role."
                ),
                {k: f.label for k, f in options[slot].items()},
            )
        pending.remove(r.name)
    votes = ask(client, state, tasks)
    joins = {}
    for r in previous:
        if r.name not in sources:
            continue
        slots = [f"join{r.name}_{i}" for i in range(len(r.keys))]
        if slots:
            ordered = distinct_slots({s: votes[s] for s in slots}, slots)
            chosen = select(client, ordered, tasks, len(previous) + 1, "links")
        else:
            chosen = {}
        joins[r.name] = tuple(options[s][chosen[s]] for s in slots)
    return joins


def _star(schema, r, physical, outer):
    """Use grouped keys as a bridge between dimensions without rejoining detail."""
    if len(outer) != len(r.keys) or len(set(outer)) < len(outer):
        return
    if any(key.calc != "plain" for key in r.keys):
        return
    pairs = {}
    for f, key in zip(outer, r.columns):
        if f.table not in physical:
            return
        pairs.setdefault(f.table, []).append((key.column, f.column))
    edges = [Edge(r.name, t, tuple(p), 1) for t, p in pairs.items()]
    if not edges or not all(schema.is_lookup(e) for e in edges):
        return
    # Preserve the role of every composite key. Grow only along unique
    # dimension paths once all directly linked dimensions are attached.
    graph = Schema(
        {**{t: schema.tables[t] for t in sorted(physical)}, r.name: {}},
        [
            *edges,
            *(
                e
                for e in schema.edges
                if e.left in physical
                and e.right in physical
                and e.right not in pairs
                and schema.is_lookup(e)
            ),
        ],
    )
    for tree in graph.trees(r.name, physical, limit=6):
        if set(edges).issubset(tree) and all(schema.is_lookup(e) for e in tree):
            yield tree


def _origins(relation, previous):
    """Trace only untransformed keys, including keys projected by earlier blocks."""
    prior = {r.name: r for r in previous}
    for column, key in zip(relation.columns, relation.keys):
        seen = set()
        while key.calc == "plain" and key.field and not key.aggregate:
            source = prior.get(key.field.table)
            if source is None:
                yield column.column, key.field
                break
            if source.name in seen:
                break
            seen.add(source.name)
            keys = dict(zip(source.columns, source.keys))
            if key.field not in keys:
                break
            key = keys[key.field]


def _lookups(schema, relation, previous, physical):
    """A report grouped by (entity, bucket) can attach an entity label on ID alone.

    Each lookup must still match its full unique key. Preserve every row of the
    finer grouping without inventing an equality for the remaining group keys.
    """
    origins = {(f.table, f.column): name for name, f in _origins(relation, previous)}
    if not origins or not physical:
        return []
    edges = []
    for e in schema.edges:
        for link in (e, e.reverse()):
            if link.right not in physical or not schema.is_lookup(link):
                continue
            if link.left in physical:
                edges.append(link)
            if all((link.left, a) in origins for a, _ in link.pairs):
                pairs = tuple((origins[link.left, a], b) for a, b in link.pairs)
                edges.append(Edge(relation.name, link.right, pairs, link.score))
    for table in sorted(physical):
        for catalog in (schema.unique_keys, schema.indexed_keys):
            for key in catalog.get(table, ()):
                if key and all((table, col) in origins for col in key):
                    pairs = tuple((origins[table, col], col) for col in key)
                    edges.append(Edge(relation.name, table, pairs, 1))
    if not any(e.left == relation.name for e in edges):
        return []
    graph = Schema(
        {relation.name: {}, **{t: schema.tables[t] for t in sorted(physical)}},
        list(dict.fromkeys(edges)),
    )
    return [
        tree
        for tree in graph.trees(relation.name, physical, limit=8)
        if all(schema.is_lookup(e) for e in tree)
    ]


def _from(schema, root, physical, previous, links, modes, *, preserve=None, lookups=()):
    starts = []
    if physical:
        if preserve:
            starts.extend((preserve, tree) for tree in lookups)
        for r in previous:
            if r.name in links and modes.get(r.name) == "inner" and r.keys:
                starts.extend((r.name, tree) for tree in _star(schema, r, physical, links[r.name]))
        trees = schema.trees(root, physical, limit=12) if not starts and not preserve else []
        # A second fact on a detour to a lookup can duplicate whole groups.
        # Prefer the explicit aggregate-to-dimension graph when available.
        starts.extend((root, tree) for tree in trees)
    else:
        starts.append((root, []))
    for anchor, tree in starts:
        if preserve and preserve != anchor:
            continue
        sql = ident(anchor)
        for e in tree:
            conditions = " AND ".join(
                f"{ident(e.left)}.{ident(a)} = {ident(e.right)}.{ident(b)}" for a, b in e.pairs
            )
            sql += f"\nJOIN {ident(e.right)} ON {conditions}"
        for r in previous:
            if r.name == anchor or r.name not in links:
                continue
            if not r.keys:
                sql += "\nCROSS JOIN " + ident(r.name)
                continue
            mode = modes[r.name]
            if mode not in _JOIN:
                raise InvalidPlan("Unknown join")
            sql += f"\n{mode.upper()} JOIN {ident(r.name)} ON {r.link(links[r.name])}"
        yield sql


def _tests(field, items, text, joint, values, operands, *, refine=False):
    extra = stage_filters.rows(field, items, text) if refine else ()
    ordinary = chain(extra, joint, constraints(field, items, text))
    compatible = (g for g in operands if g != field and _compatible(g, field))
    return comparisons(field, ordinary, text, values, compatible)


def _scopes(client, state, tables, previous, main, role):
    derived = {r.name: r for r in previous}
    choices = {f"t{i}": t for i, t in enumerate([*sorted(tables), *derived])}
    tasks = {}
    for key, name in choices.items():
        if name == main:
            continue
        if name in derived:
            tasks[key] = (
                f"How does this SELECT consume {name}? Match on all of its grouping keys.",
                {"skip": "Not needed here"}
                | (_JOIN if derived[name].keys else {"scalar": "Use scalar"}),
            )
        else:
            tasks[key] = (
                (
                    f"Is physical table {name} needed in this block? Ignore references inside "
                    "earlier results or later queries. Do not join another event table for "
                    "measures already present in a computed result."
                ),
                {"skip": "No", "use": "Yes, join in this block"},
            )
    if role == "final":
        tasks["main"] = (
            "Main FROM table for the final report after the above computations?",
            choices,
        )
        tasks["width"] = ("Exact number of requested columns in the final display?", count(32, 1))
        tasks["distinct"] = (
            "Does SELECT need DISTINCT to avoid repeated output rows?",
            {"yes": "Yes", "no": "No, including grouped output"},
        )
    else:
        if role != "scalar":
            tasks["keys"] = (
                (
                    "How many columns identify one intermediate row? Include all parts of the "
                    "group key, excluding metrics and attributes that can be looked up later."
                ),
                count(6, 1),
            )
        if role != "set":
            tasks["metrics"] = (
                (
                    "How many aggregate measures to compute in this block, including any used "
                    "only for comparison or HAVING?"
                ),
                count(6, 1),
            )
    if role == "group" and main in derived:
        # The entire previous key uniquely identifies one row. Including it
        # in a second GROUP BY produces a tautological peer comparison.
        prior = derived[main]
        if len(prior.keys) > 1:
            tasks["keys"] = (
                (
                    "Choose the number of shared partition keys. Keep only the columns "
                    "defining the comparison population. Drop the identity being averaged."
                ),
                count(len(prior.keys) - 1, 1),
            )
    votes = select(client, ask(client, state, tasks), tasks, len(previous) + 1, "sources")
    if role == "final":
        main = choices[votes["main"]]
    modes = {name: votes[k] for k, name in choices.items() if name != main and votes[k] != "skip"}
    return main, modes, votes


def _block(client, state, schema, tables, previous, main, role, items, text, shape, *, refine=None):
    main, modes, layout = _scopes(client, state, tables, previous, main, role)
    sources = {*modes, main}
    derived = {r.name for r in previous}
    physical = sources - derived
    main_physical = main if main in physical else min(physical, default=main)
    if main in derived and physical:
        # A grouped relation used as the main source can still join a lookup.
        modes[main] = "inner"
    state += f"\nThis block starts from {main}. Other sources: {modes}."
    visible = {n for n in sources if modes.get(n) not in ("semi", "anti")}
    fields = _fields(schema, visible, previous)
    if not fields or len(fields) > 230:
        return
    preserve = main if main in derived and physical else None
    lookups = []
    if preserve:
        anchor = next(r for r in previous if r.name == preserve)
        lookups = _lookups(schema, anchor, previous, physical)
    # Avoid asking for a separate equality for every grouping column when a
    # complete unique lookup can already be proven from column lineage.
    links = _join_keys(
        client, state, fields, sources - {main if lookups else main_physical}, previous
    )
    paths = list(
        _from(
            schema,
            main_physical,
            physical,
            previous,
            links,
            modes,
            preserve=preserve,
            lookups=lookups,
        )
    )
    if not paths:
        return
    tasks = {
        "path": ("Choose the joins for this block, including the right lookup roles.", _menu(paths))
    }
    nkeys = int(layout.get("keys", 0))
    width = int(layout.get("width", nkeys + int(layout.get("metrics", 0))))
    terms = ()
    if refine and role == "final":
        terms = display_terms.extract(refine, width) or display_terms.extract(refine)
        if terms:
            width = len(terms)
    menu = {k: f.label for k, f in fields.items()}
    grain = menu
    if role == "group" and main in derived:
        prior = next(r for r in previous if r.name == main)
        if prior.keys:
            grain = {k: f.label for k, f in fields.items() if f in prior.columns[: len(prior.keys)]}
    for i in range(width):
        if role == "final":
            label = f"displayed output #{i + 1} of {width}. Follow requested order, otherwise labels first"
            if terms:
                label = f'displayed output #{i + 1} of {width}, "{terms[i]}"'
        elif i < nkeys:
            label = f"grouping key #{i + 1} of {nkeys} of this intermediate result"
        else:
            label = f"aggregate #{i + 1 - nkeys} of {width - nkeys} computed at this step"
        tasks[f"out{i}"] = (
            f"Which main column for {label}? For a formula choose the first operand.",
            grain if i < nkeys else menu | {"rows": "COUNT(*) rows"},
        )
    for k, f in fields.items():
        tasks["test" + k] = (
            (
                f"Does this SELECT need to filter on {f.label}? Exclude joins, grouping, the "
                "inside of other blocks and HAVING. Include a comparison against a prior summary."
            ),
            {
                "no": "Not filtered",
                "yes": "Filter left operand",
                "rhs": "Right hand operand of filter or formula",
            },
        )
    slots = distinct_slots(ask(client, state, tasks), [f"out{i}" for i in range(nkeys)])
    chosen = select(client, slots, tasks, len(previous) + 1, "columns")
    state += "\nFROM " + tasks["path"][1][chosen["path"]]
    selected = [fields.get(chosen[f"out{i}"]) for i in range(width)]
    operands = [f for k, f in fields.items() if chosen["test" + k] == "rhs" or f.table in derived]
    operands = list(dict.fromkeys([*operands, *(f for f in selected if f)]))[:12]
    if refine:
        # A denominator can also carry its own lower bound. It must be available
        # on both sides of comparisons without consuming a visible output slot.
        operands.extend(
            f
            for k, f in fields.items()
            if numeric(f.kind) and chosen["test" + k] == "yes" and f not in operands
        )
        operands = operands[:12]
    details, exprs = {}, {}
    for i, f in enumerate(selected):
        opts = {
            o.expr(): o
            for o in _expressions(f, operands, text)
            if role == "final" or (o.aggregate == (i >= nkeys) and (i >= nkeys or not o.other))
        }
        if not opts:
            return
        slot = f"e{i}"
        exprs[slot] = opts
        details[slot] = (
            (
                f"Expression #{i + 1} of {width} for this {role} SELECT? Previous results are "
                "already aggregated, re-aggregate only if requested."
                + (f' Requested output: "{terms[i]}".' if terms else "")
            ),
            _menu(opts),
        )
    joint = composite_constraints(fields, items, text)
    values = _numbers(text, items)
    for k, f in fields.items():
        if chosen["test" + k] != "yes":
            continue
        candidates = _tests(f, items, text, joint.get(k, ()), values, operands, refine=bool(refine))
        if candidates:
            details["p" + k] = (
                (
                    f"Which row restriction on {f.label} belongs to this block? Exclude "
                    "conditions handled by another stage. Interpret dates on the correct event."
                ),
                {"skip": "Not needed here"} | _menu(candidates),
            )
    votes = ask(client, state, details)
    picked = select(client, votes, details, len(previous) + 1, "expressions")
    edits = {k: v for k, v in picked.items() if votes[k]["choice"] != v and k not in exprs}
    projection = [opts[details[k][1][picked[k]]] for k, opts in exprs.items()]
    if role != "final":
        if len(set(projection[:nkeys])) != nkeys:
            return
        projection = [*projection[:nkeys], *dict.fromkeys(projection[nkeys:])]
        width = len(projection)
    names = tuple(
        f"{'key' if i < nkeys else o.op}_{i}_{o.field.column if o.field else 'rows'}"
        for i, o in enumerate(projection)
    )
    post = {}
    state += "\nSELECT " + ", ".join(f"{i + 1}. {o.expr()}" for i, o in enumerate(projection))
    if any(o.aggregate for o in projection):
        for i, out in enumerate(projection):
            if not out.aggregate or (
                out.op not in ("count", "unique") and not numeric(out.field.kind)
            ):
                continue
            tests = [
                f"{out.expr()} {COMPARISONS[op]} {literal_sql(lit)}" for op, lit in thresholds(text)
            ]
            if refine:
                tests = [*stage_filters.having(out, text), *tests]
            tests += [f"{out.expr()} {op} {n}" for n in values for op in COMPARISONS.values()]
            if tests:
                post[f"h{i}"] = (
                    (
                        f"Does this SELECT itself test the completed aggregate {out.expr()} "
                        "against a numeric threshold? Exclude other calculations and caps."
                    ),
                    {"skip": "No HAVING on this measure"} | _menu(tests),
                )
    if role == "final":
        for i in range(1, min(width, max(3, int(shape["sorts"]))) + 1):
            post[f"s{i}"] = (
                f"Sort key #{i} of the final result? Allow ties in the requested order.",
                {"stop": "No more ordering"} | _order_options(width),
            )
        if not shape["row_limit"]:
            post["cap"] = (
                "Limit the final output to how many rows? Ignore group sizes.",
                {"skip": "No limit", "one": "Single winner"}
                | {k: str(n) for k, n in limits(text).items() if n != 1},
            )
    post_votes = ask(client, state, post)
    votes = {k: v for k, v in votes.items() if k not in exprs} | post_votes
    groups = [str(i + 1) for i, o in enumerate(projection) if not o.aggregate]
    columns = [
        o.expr() + (" AS " + ident(names[i]) if role != "final" else "")
        for i, o in enumerate(projection)
    ]
    distinct = role == "set" or layout.get("distinct") == "yes"
    for picks, changes in alternatives(votes, limit=5):
        picks.update(edits)
        statement = "SELECT " + ("DISTINCT " if distinct else "") + ", ".join(columns)
        statement += "\nFROM " + tasks["path"][1][chosen["path"]]
        tests = [details[k][1][v] for k, v in picks.items() if k.startswith("p") and v != "skip"]
        if tests:
            statement += "\nWHERE " + " AND ".join(f"({t})" for t in tests)
        if groups and len(groups) < width:
            statement += "\nGROUP BY " + ", ".join(groups)
        having = [post[k][1][v] for k, v in picks.items() if k.startswith("h") and v != "skip"]
        if having:
            statement += "\nHAVING " + " AND ".join(having)
        if role == "final":
            order = _sort(picks, width)
            if order:
                statement += "\nORDER BY " + ", ".join(
                    f"{i} {'DESC' if desc else 'ASC'}" for i, desc in order
                )
            if picks.get("cap", "skip") != "skip":
                cap = 1 if picks["cap"] == "one" else limits(text)[picks["cap"]]
                statement += f"\nLIMIT {cap}"
        yield statement, tuple(projection[:nkeys]), names, sources & derived, changes


def candidates(client, schema, selected, request, question, shape, today, *, refine=False):
    if not _SCOPE.search(question) or len(question) > 2000 or len(selected) > 18:
        return

    state = request + "\nSchema:\n" + schema.describe(selected)
    layout = _outline(client, state, [t for t in schema.tables if t in selected])
    if not layout:
        return
    items = periods(question, today)
    state += "\nPlanned intermediate results before final display: " + str(layout)
    results = []
    names = {t.casefold() for t in schema.tables}
    with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as con:
        made = set()
        for i, (role, source) in enumerate(layout):
            if isinstance(source, int):
                source = results[source].name
            name = f"stage_{i + 1}_{source}"
            while name.casefold() in names:
                name += "_"
            names.add(name.casefold())
            part = state + f"\nCompute ONLY intermediate #{i + 1}: {_ROLE[role]} From {source}."
            try:
                block = _block(
                    client,
                    part,
                    schema,
                    selected,
                    results,
                    source,
                    role,
                    items,
                    question.casefold(),
                    shape,
                    refine=question if refine else None,
                )
                for sql, keys, aliases, dependencies, _ in block:
                    try:
                        result = _relation(
                            con, schema, made, results, name, sql, keys, aliases, dependencies
                        )
                        break
                    except (ValueError, duckdb.Error):
                        continue
                else:
                    return
            except (InvalidPlan, duckdb.Error):
                return
            results.append(result)
            state += "\nComputed:\n" + result.definition
    state += "\nBuild the final display now. Use completed results instead of repeating their work."
    # bind() needs all original input names, including tables used only inside a CTE.
    root = min(selected)
    inputs = tuple(t for t in schema.tables if t != root)
    try:
        for sql, _, _, depends, changes in _block(
            client,
            state,
            schema,
            selected,
            results,
            None,
            "final",
            items,
            question.casefold(),
            shape,
            refine=question if refine else None,
        ):
            needed = set(depends)
            for r in reversed(results):
                if r.name in needed:
                    needed.update(r.dependencies)
            if len(needed) != len(results):
                continue
            yield (
                Program(root, inputs, _cte(results, sql)),
                {"stages": [r.name for r in results], "alternatives": changes},
            )
    except InvalidPlan:
        return
