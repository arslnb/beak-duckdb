"""Bounded relational expressions. No model-supplied SQL fragments."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import date
from itertools import chain

import duckdb

from beak.query import validate_sql

from .literals import Literal
from .schema import Edge, Schema


class InvalidPlan(ValueError):
    pass


def ident(name):
    return '"' + name.replace('"', '""') + '"'


def string(value):
    return "'" + value.replace("'", "''") + "'"


_NUMERIC = re.compile(
    r"U?(?:(?:TINY|SMALL|BIG|HUGE)INT|INTEGER)|INT|FLOAT|REAL|DOUBLE(?: PRECISION)?|BIGNUM"
    r"|(?:DECIMAL|NUMERIC)(?:\([0-9]{1,2}(?:, ?[0-9]{1,2})?\))?"
)
_TEMPORAL = {
    "DATE",
    "TIMESTAMP",
    "TIMESTAMP_S",
    "TIMESTAMP_MS",
    "TIMESTAMP_US",
    "TIMESTAMP_NS",
    "TIMESTAMP WITH TIME ZONE",
    "TIMESTAMP WITHOUT TIME ZONE",
    "TIMESTAMPTZ",
}
_OTHER_SCALARS = {
    "BOOLEAN",
    "TIME",
    "TIME_NS",
    "TIME WITH TIME ZONE",
    "INTERVAL",
    "UUID",
    "VARCHAR",
}


def numeric(kind):
    return _NUMERIC.fullmatch(kind) is not None


def temporal(kind):
    return kind in _TEMPORAL


def literal_sql(lit: Literal):
    if lit.kind == "number" and re.fullmatch(r"-?\d{1,38}(?:\.\d{1,38})?", lit.value):
        return lit.value
    if lit.kind == "bool" and lit.value in {"true", "false"}:
        return lit.value.upper()
    if lit.kind == "date":
        return "DATE " + string(date.fromisoformat(lit.value).isoformat())
    if lit.kind == "text":
        return string(lit.value)
    raise InvalidPlan("Invalid literal")


@dataclass(frozen=True)
class Field:
    table: str
    column: str
    kind: str
    terms: tuple[str, ...] = field(default=(), compare=False, repr=False)

    @property
    def initials(self):
        return (
            self.kind == "VARCHAR"
            and len(self.terms) > 1
            and all(len(t) == 1 and t.isalpha() for t in self.terms)
        )

    def admits_initial(self, value):
        return (
            self.initials
            and isinstance(value, Literal)
            and value.kind == "text"
            and not value.quoted
            and len(value.value) > 1
            and value.value.isalpha()
            and any(t.lower() == value.value[0].lower() for t in self.terms)
        )

    def canonical(self, value):
        """Resolve simple noun inflections only if a stored category confirms them."""
        if not self.terms or any(t.casefold() == value.casefold() for t in self.terms):
            return value

        def variants(term):
            stem = term.casefold()
            return {
                stem + "s",
                stem + "es",
                stem.removesuffix("y") + "ies" if stem.endswith("y") else stem,
            }

        # Resolve an unambiguous label in an ordinal-coded vocabulary,
        # without guessing meanings of opaque IDs or abbreviations.
        numbered = [re.fullmatch(r"\s*\d{1,4}\s*(?:[-.:)]|–|—)\s*(\D.*)", t) for t in self.terms]
        if len(numbered) >= 2 and all(numbered):
            unique = [
                term
                for term, match in zip(self.terms, numbered, strict=True)
                if match[1].strip().casefold() == value.casefold()
            ]
            if len(unique) == 1:
                return unique[0]
        matched = [
            t
            for t in self.terms
            if value.casefold() in variants(t) or t.casefold() in variants(value)
        ]
        if not matched and re.fullmatch(r"[^\W\d_]+[-‐‑][^\W\d_]+", value):
            # A compound adjective can name a category. Do not choose
            # between multiple stored labels or expand opaque short codes.
            pieces = {p for p in re.split("[-‐‑]", value.casefold()) if len(p) >= 3}
            matched = [t for t in self.terms if t.casefold() in pieces]
        return matched[0] if len(matched) == 1 else value

    @property
    def sql(self):
        return ident(self.table) + "." + ident(self.column)

    @property
    def label(self):
        return self.table + "." + self.column


COMPARISONS = {"eq": "=", "ne": "<>", "gt": ">", "ge": ">=", "lt": "<", "le": "<="}
AGGREGATES = {"sum", "avg", "min", "max", "count", "unique", "median", "stddev_samp", "stddev_pop"}
GRAINS = {"year", "quarter", "month", "week", "day"}


@dataclass(frozen=True)
class Test:
    field: Field
    op: str
    value: Literal | Field
    scope: str = "where"

    def sql(self, lhs=None):
        lhs = lhs or self.field.sql
        val = self.value
        if isinstance(val, Field):
            if val == self.field or self.op not in COMPARISONS:
                raise InvalidPlan("Invalid comparison")
            # DuckDB can bind a comparison that implicitly casts arbitrary text
            # to a date or number. The conversion then fails on the first bad row.
            left, right = self.field.kind, val.kind
            if not (
                left == right
                or (numeric(left) and numeric(right))
                or (temporal(left) and temporal(right))
            ):
                raise InvalidPlan("Incompatible comparison fields")
            return f"{lhs} {COMPARISONS[self.op]} {val.sql}"
        if val.kind == "null":
            if self.op not in ("eq", "ne"):
                raise InvalidPlan("Invalid null check")
            return f"{lhs} IS {'NOT ' if self.op == 'ne' else ''}NULL"
        if val.kind == "initial":
            if self.op not in ("eq", "ne") or not self.field.admits_initial(
                replace(val, kind="text")
            ):
                raise InvalidPlan("Expected a locally supported initial")
            return f"lower({lhs}) {COMPARISONS[self.op]} left(lower({string(val.value)}), 1)"
        if val.kind == "period":
            if not temporal(self.field.kind) or not (val.start or val.end):
                raise InvalidPlan("Invalid calendar column")
            terms = []
            if val.start:
                terms.append(f"{lhs} >= DATE '{val.start.isoformat()}'")
            if val.end:
                terms.append(f"{lhs} < DATE '{val.end.isoformat()}'")
            return "(" + " AND ".join(terms) + ")"
        if val.kind == "bool" and (self.field.kind != "BOOLEAN" or self.op not in ("eq", "ne")):
            raise InvalidPlan("Boolean comparison requires a boolean field")
        if val.kind == "number" and temporal(self.field.kind) and self.scope != "having":
            raise InvalidPlan("Numeric date comparison")
        rhs = literal_sql(val)
        if self.field.kind == "VARCHAR" and self.scope != "having":
            value = val.value
            if self.op in {"eq", "ne"} and not val.quoted:
                value = self.field.canonical(value)
            rhs = f"lower({string(value)})"
            lhs = f"lower({lhs})"
            if self.op in {"contains", "starts_with", "ends_with", "excludes"}:
                fun = "NOT contains" if self.op == "excludes" else self.op
                return f"{fun}({lhs}, {rhs})"
        elif val.kind == "text":
            raise InvalidPlan("Non-text comparison")
        if self.op not in COMPARISONS:
            raise InvalidPlan("Invalid comparison")
        return f"{lhs} {COMPARISONS[self.op]} {rhs}"


@dataclass(frozen=True)
class Output:
    field: Field | None
    op: str = "raw"
    calc: str = "plain"
    other: Field | None = None
    digits: int | None = None

    def expr(self, condition=""):
        a = self.field.sql if self.field else "*"
        if a == "*" and (self.op != "count" or self.calc != "plain"):
            raise InvalidPlan("Missing argument")
        if self.op in {"span", "spread", "coefficient"}:
            # The same row condition must constrain both halves of a statistic.
            def reduce(op):
                return Output(self.field, op).expr(condition)

            if self.op == "span":
                if not temporal(self.field.kind) or self.calc not in GRAINS:
                    raise InvalidPlan("Expected a calendar span")
                result = f"date_diff('{self.calc}', {reduce('min')}, {reduce('max')})"
            elif self.calc != "plain" or not numeric(self.field.kind):
                raise InvalidPlan("Expected an untransformed numeric field")
            elif self.op == "spread":
                result = f"({reduce('max')} - {reduce('min')})"
            else:
                result = f"({reduce('stddev_samp')} / nullif({reduce('avg')}, 0))"
            return result if self.digits is None else f"round({result}, {int(self.digits)})"
        if self.calc in GRAINS:
            a = f"CAST(date_trunc('{self.calc}', {a}) AS DATE)"
        elif self.calc in {"year_num", "month_num", "quarter_num", "day_num"}:
            a = f"{self.calc[:-4]}({a})"
        elif self.calc != "plain":
            if not self.other or self.other == self.field:
                raise InvalidPlan("Missing second operand")
            b = self.other.sql
            a = {
                "add": f"({a} + {b})",
                "sub": f"({a} - {b})",
                "mul": f"({a} * {b})",
                "div": f"({a} / nullif({b}, 0))",
                "discount": f"({a} * (1 - {b}))",
                "markup": f"({a} * (1 + {b}))",
                "days": f"date_diff('day', {b}, {a})",
                "ratio": f"sum({a}) / nullif(sum({b}), 0)",
            }.get(self.calc)
            if not a:
                raise InvalidPlan("Unknown expression")
        if self.calc != "ratio":
            if self.op == "unique":
                a = f"count(DISTINCT {a})"
            elif self.op in AGGREGATES:
                a = f"{self.op}({a})"
            elif self.op != "raw":
                raise InvalidPlan("Unknown aggregation")
        if condition:
            if self.op not in AGGREGATES or self.calc == "ratio":
                raise InvalidPlan("Unbound aggregate filter")
            a += f" FILTER (WHERE {condition})"
        if self.digits is not None:
            a = f"round({a}, {int(self.digits)})"
        return a

    @property
    def aggregate(self):
        return self.op in AGGREGATES | {"span", "spread", "coefficient"} or self.calc == "ratio"


def tie_breakers(projections, order, used):
    """Resolve ROW_NUMBER ties by display order, then remaining visible values."""
    seen = set(used)
    for i, descending in chain(order, ((j, False) for j in range(1, len(projections) + 1))):
        if not 1 <= i <= len(projections):
            raise InvalidPlan("Unknown sort column")
        expr = projections[i - 1]
        if expr not in seen:
            seen.add(expr)
            yield f"{expr} {'DESC' if descending else 'ASC'}"


@dataclass(frozen=True)
class Window:
    kind: str
    partition: Field | None
    field: Field
    order: Field | None = None
    desc: bool = False
    aggregate: str = "raw"
    n: int = 1
    include_ties: bool = False

    def sql(self, projections=(), order=(), *, keys=()):
        arg = Output(self.field, self.aggregate).expr()

        # A window runs after grouping. Reuse the grouped expression rather
        # than ordering by an ungrouped timestamp or by its aggregate.
        def key(field):
            matches = [out.expr() for out in keys if out.field == field]
            if len(matches) == 1:
                return matches[0]
            if matches and field.sql not in matches:
                raise InvalidPlan("Ambiguous window key")
            return field.sql

        partition = key(self.partition) if self.partition else ""
        part = "PARTITION BY " + partition if partition else ""
        if self.kind in {"above", "below"}:
            return f"{arg} {'>' if self.kind == 'above' else '<'} avg({arg}) OVER ({part})"
        if self.kind in {"share", "percent"}:
            return f"{'100.0 * ' if self.kind == 'percent' else ''}{arg} / nullif(sum({arg}) OVER ({part}), 0)"
        sort = arg
        if self.order and (self.order != self.field or any(o.field == self.order for o in keys)):
            sort = key(self.order)
        spec = f"{part} ORDER BY {sort} {'DESC' if self.desc else 'ASC'}".strip()
        if self.kind == "top":
            if not self.include_ties:
                used = [sort, partition]
                for key in tie_breakers(projections, order, used):
                    spec += ", " + key
            rank = "rank" if self.include_ties else "row_number"
            return f"{rank}() OVER ({spec}) <= {int(self.n)}"
        if self.kind in {"rank", "row_number", "dense_rank"}:
            return f"{self.kind}() OVER ({spec})"
        if self.kind in {"lag", "lead", "running", "delta"}:
            if self.kind == "running":
                return f"sum({arg}) OVER ({spec} ROWS UNBOUNDED PRECEDING)"
            if self.kind == "delta":
                return f"{arg} - lag({arg}) OVER ({spec})"
            return f"{self.kind}({arg}) OVER ({spec})"
        raise InvalidPlan("Unknown window")


@dataclass(frozen=True)
class Plan:
    root: str
    tree: tuple[Edge, ...]
    outputs: tuple[Output, ...]
    tests: tuple[Test, ...] = ()
    order: tuple[tuple[int, bool], ...] = ()
    limit: int | None = None
    distinct: bool = False
    join: str = "inner"
    combine: str = "and"
    having: tuple[Output, Test] | None = None
    window: Window | None = None
    window_slot: int | None = None
    set_op: str | None = None
    # Reduce a per-entity measure again (for example, average counts by region).
    reduce_by: Field | None = None
    reduce_op: str | None = None
    rollup: bool = False
    relations: tuple = ()
    zero: bool = False
    reverse_rollup: bool = False

    def window_sql(self, projections=()):
        if not self.window:
            raise InvalidPlan("Missing window")
        if (
            self.window.aggregate == "raw"
            and not self.having
            and not any(o.aggregate for i, o in enumerate(self.outputs, 1) if i != self.window_slot)
        ):
            return self.window.sql(projections, self.order)
        keys = [
            out
            for i, out in enumerate(self.outputs, 1)
            if i != self.window_slot
            and not out.aggregate
            and out.field
            and out.calc in (GRAINS | {"plain", "year_num", "quarter_num", "month_num", "day_num"})
        ]
        return self.window.sql(projections, self.order, keys=keys)

    def _select(self, branch):
        source = ident(self.root)
        if not self.tree and self.join != "inner":
            raise InvalidPlan("Missing relationship")
        joins = self.tree[:-1] if self.join == "anti" else self.tree
        for e in joins:
            keys = " AND ".join(
                f"{ident(e.left)}.{ident(a)} = {ident(e.right)}.{ident(b)}" for a, b in e.pairs
            )
            source += f"\n{'LEFT ' if self.join == 'left' else ''}JOIN {ident(e.right)} ON {keys}"
        conditions = {}
        for test in self.tests:
            if test.scope in ("where", branch):
                conditions.setdefault(test.field, []).append(test)
        where = []
        excluded = []
        for column, tests in conditions.items():
            union = self.combine == "or" or (
                self.combine == "values" and all(t.op == "eq" for t in tests)
            )
            target = (
                excluded if self.join == "anti" and column.table == self.tree[-1].right else where
            )
            target.append("(" + (" OR " if union else " AND ").join(t.sql() for t in tests) + ")")
        if self.combine == "or" and where:
            where = ["(" + " OR ".join(where) + ")"]
        if self.join == "anti":
            edge = self.tree[-1]
            keys = [
                f"{ident(edge.left)}.{ident(a)} = {ident(edge.right)}.{ident(b)}"
                for a, b in edge.pairs
            ]
            if excluded:
                keys.append(
                    "(" + (" OR " if self.combine == "or" else " AND ").join(excluded) + ")"
                )
            where.append(
                f"NOT EXISTS (SELECT 1 FROM {ident(edge.right)} WHERE " + " AND ".join(keys) + ")"
            )
        where.extend(r.sql() for r in self.relations)
        projections = []
        groups = []
        aggregate = bool(
            self.having
            or (self.window and self.window.aggregate != "raw")
            or any(o.aggregate for i, o in enumerate(self.outputs, 1) if i != self.window_slot)
        )
        for i, out in enumerate(self.outputs, 1):
            condition = " AND ".join(t.sql() for t in self.tests if t.scope == f"metric{i}")
            if self.window_slot == i and self.window:
                select = self.window_sql()
            else:
                select = out.expr(condition)
                if self.zero and out.op in {"sum", "avg"} and out.calc != "ratio":
                    select = f"coalesce({select}, 0)"
                if aggregate and not out.aggregate:
                    groups.append(str(i))
            if select in projections:
                raise InvalidPlan("Duplicate output")
            projections.append(select)
        if not projections:
            raise InvalidPlan("Empty projection")
        sql = (
            "SELECT "
            + ("DISTINCT " if self.distinct else "")
            + ", ".join(projections)
            + "\nFROM "
            + source
        )
        if where:
            sql += "\nWHERE " + " AND ".join(where)
        if groups:
            keys = ", ".join(reversed(groups) if self.rollup and self.reverse_rollup else groups)
            sql += "\nGROUP BY " + (f"ROLLUP ({keys})" if self.rollup else keys)
        if self.having:
            target, check = self.having
            sql += "\nHAVING " + check.sql(target.expr())
        if self.window and not self.window_slot:
            sql += "\nQUALIFY " + self.window_sql(projections)
        return sql

    def _reduce(self):
        if self.reduce_op not in AGGREGATES or self.window or self.set_op or self.rollup:
            raise InvalidPlan("Incompatible outer aggregation")
        if (
            not self.outputs
            or not self.outputs[-1].aggregate
            or any(o.aggregate for o in self.outputs[:-1])
        ):
            raise InvalidPlan("Expected grouping keys and one inner measure")
        inner = replace(
            self,
            outputs=(*self.outputs, Output(self.reduce_by)),
            reduce_by=None,
            reduce_op=None,
            order=(),
            limit=None,
            distinct=False,
        )
        keys = [f"k{i}" for i in range(1, len(self.outputs))]
        cols = ", ".join([*keys, "measure", "entity"])
        outer = Output(Field("g", "measure", "DOUBLE"), self.reduce_op).expr()
        sql = "SELECT " + ", ".join([*keys, outer]) + f"\nFROM ({inner.sql()}) AS g({cols})"
        return sql + ("\nGROUP BY " + ", ".join(keys) if keys else "")

    def sql(self):
        sql = self._reduce() if self.reduce_by else self._select("first")
        if self.set_op:
            if self.set_op not in {"union", "union_all", "intersect", "except"} or not {
                "first",
                "second",
            } <= {t.scope for t in self.tests}:
                raise InvalidPlan("Missing set operands")
            sql += "\n" + self.set_op.upper().replace("_", " ") + "\n" + self._select("second")
        if self.order:
            sql += "\nORDER BY " + ", ".join(
                f"{int(i)} {'DESC' if desc else 'ASC'}" for i, desc in self.order
            )
        if self.limit is not None:
            sql += "\nLIMIT " + str(int(self.limit))
        return sql


def _check_sql(con, schema, sql, tables, made, names):
    for name in tables:
        if name in made:
            continue
        if name not in schema.tables:
            raise InvalidPlan("Missing table")
        fields = []
        for col, kind in schema.tables[name].items():
            # Only primitive types may become part of a DDL statement.
            if not (numeric(kind) or temporal(kind) or kind in _OTHER_SCALARS):
                kind = "VARCHAR"
            fields.append(f"{ident(col)} {kind}")
        con.execute(f"CREATE TABLE {ident(name)} (" + ", ".join(fields) + ")")
        made.add(name)
    validate_sql(con, sql, names)
    con.execute("EXPLAIN " + sql)


def bind_physical(schema, sql):
    """Validate rewritten plans, including intermediate lookups, against physical names."""
    names = {name.lower() for name in schema.tables}
    try:
        with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as con:
            _check_sql(con, schema, sql, schema.tables, set(), names)
    except (ValueError, duckdb.Error):
        return False
    return True


_DISPLAY_ORDER = re.compile(
    r"\nORDER BY (\d+ (?:ASC|DESC)(?:, \d+ (?:ASC|DESC))*)(?=(?:\nLIMIT \d+)?\s*\Z)"
)


def _place_nulls(sql, placement):
    """Only rewrite terminal positional sort keys emitted by the compiler."""
    if placement not in ("first", "last"):
        return sql
    match = _DISPLAY_ORDER.search(sql)
    if not match:
        return sql
    keys = ", ".join(f"{key} NULLS {placement.upper()}" for key in match[1].split(", "))
    return sql[: match.start(1)] + keys + sql[match.end(1) :]


def bind(schema: Schema, candidates, max_plans=5, *, row_limit=None, exclude=(), nulls=None):
    """Only bind on empty tables. Never inspect query results or sample data."""
    if max_plans <= 0:
        return {}
    iterator = iter(candidates)
    first = next(iterator, None)
    if first is None:
        return {}
    found = {}
    names = {name.lower() for name in schema.tables}
    with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as con:
        made = set()
        for plan, detail in chain((first,), iterator):
            try:
                sql = plan.sql()
                if row_limit is not None:
                    # The grammar emits only a terminal integer LIMIT. A cap in a
                    # nested SELECT ends before its closing parenthesis.
                    sql = re.sub(r"(?i)\s+LIMIT\s+\d+\s*\Z", "", sql)
                    sql += f"\nLIMIT {int(row_limit)}"
                sql = _place_nulls(sql, nulls)
                if sql in found or sql in exclude:
                    continue
                tables = [
                    plan.root,
                    *(e.right for e in plan.tree),
                    *getattr(plan, "input_tables", ()),
                    *(name for r in getattr(plan, "relations", ()) for name in r.tables),
                ]
                _check_sql(con, schema, sql, tables, made, names)
                found[sql] = detail
                if len(found) >= max_plans:
                    break
            except (InvalidPlan, duckdb.Error, ValueError):
                continue
    return found
