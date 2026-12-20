"""Exercises independent aggregation with in-memory, unrelated catalogs."""

import unittest
from dataclasses import replace

import duckdb

from beak.general.algebra import Field, Output, Plan, bind
from beak.general.algebra import Test as Predicate
from beak.general.branches import branch_candidates
from beak.general.literals import Literal
from beak.general.schema import Schema
from beak.query import validate_sql


def number(n):
    return Literal(str(n), "number", str(n))


class IndependentAggregates(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect(":memory:")
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE clinics (code INTEGER PRIMARY KEY, zone VARCHAR);
            INSERT INTO clinics VALUES (1,'west'),(2,'east'),(3,'north'),(4,'south');
            CREATE TABLE shifts (
                centre INTEGER REFERENCES clinics(code), hours INTEGER, kind VARCHAR
            );
            INSERT INTO shifts VALUES (1, 2,'late'),(1,3,'late'),(1,4,'early'),
                                      (2,9,'late'),(3,5,'early'),(NULL,6,'early');
            CREATE TABLE visits (site INTEGER REFERENCES clinics(code), duration INTEGER);
            INSERT INTO visits VALUES (1,30),(1,40),(2,0),(NULL,3);
        """)
        self.schema = Schema.from_connection(self.con)
        self.zone = Field("clinics", "zone", "VARCHAR")
        self.hours = Field("shifts", "hours", "INTEGER")
        self.duration = Field("visits", "duration", "INTEGER")
        self.plan = Plan(
            "clinics",
            tuple(self.schema.trees("clinics", set(self.schema.tables))[0]),
            (Output(self.zone), Output(self.hours, "sum"), Output(self.duration, "sum")),
            order=((2, True),),
        )

    def execute(self, plan, *, zero=False):
        candidates = bind(self.schema, branch_candidates(self.schema, plan, {}, zero=zero))
        self.assertEqual(len(candidates), 1)
        sql = next(iter(candidates))
        validate_sql(self.con, sql, {t.lower() for t in self.schema.tables})
        return self.con.execute(sql).fetchall()

    def test_mixed_grains_ratio_zero_and_ties(self):
        # Each source contributes once. Same total hours, broken by zone.
        outputs = self.plan.outputs + (
            Output(self.hours, "raw", "ratio", self.duration, digits=2),
            Output(self.duration, "sum", "sub", self.hours),
        )
        self.assertEqual(
            self.execute(replace(self.plan, outputs=outputs)),
            [("east", 9, 0, None, -9), ("west", 9, 70, 0.13, 61)],
        )

    def test_preserve_domain_even_when_both_missing(self):
        plan = replace(
            self.plan,
            join="left",
            outputs=(
                Output(self.zone),
                Output(self.hours, "count"),
                Output(self.duration, "unique"),
            ),
        )
        self.assertEqual(
            self.execute(plan),
            [("west", 3, 2), ("east", 1, 1), ("north", 1, 0), ("south", 0, 0)],
        )

    def test_outer_join_independent_where_conditions_and_missing_totals(self):
        plan = replace(
            self.plan,
            join="left",
            order=((1, False),),
            tests=(
                Predicate(self.hours, "lt", number(6)),
                Predicate(self.duration, "gt", number(30)),
                Predicate(self.zone, "ne", Literal("east", "text", "east")),
            ),
        )
        self.assertEqual(
            self.execute(plan),
            [
                ("north", 5, None),
                ("south", None, None),
                ("west", 9, 40),
            ],
        )
        self.assertEqual(
            self.execute(plan, zero=True),
            [
                ("north", 5, 0),
                ("south", 0, 0),
                ("west", 9, 40),
            ],
        )

    def test_single_child_threshold_uses_zero_when_requested(self):
        plan = replace(
            self.plan,
            join="left",
            outputs=self.plan.outputs[:2],
            tests=(Predicate(self.hours, "lt", number(6)),),
            having=(Output(self.hours, "sum"), Predicate(self.hours, "eq", number(0), "having")),
        )
        self.assertEqual(self.execute(plan), [])
        self.assertEqual(self.execute(plan, zero=True), [("east", 0), ("south", 0)])

    def test_independent_conditional_operands_before_subtraction_and_division(self):
        plan = replace(
            self.plan,
            join="left",
            order=((1, False),),
            outputs=(
                *self.plan.outputs,
                Output(self.duration, "sum", "sub", self.hours),
                Output(self.hours, "raw", "ratio", self.duration, digits=2),
            ),
            tests=tuple(
                test
                for scope in ("metric4", "metric5")
                for test in (
                    Predicate(self.hours, "lt", number(4), scope),
                    Predicate(self.duration, "gt", number(30), scope),
                )
            ),
        )
        self.assertEqual(
            self.execute(plan, zero=True),
            [
                ("east", 9, 0, 0, None),
                ("north", 5, 0, 0, None),
                ("south", 0, 0, 0, None),
                ("west", 9, 70, 35, 0.13),
            ],
        )

    def test_shared_local_conditional_and_post_aggregate_filters(self):
        plan = replace(
            self.plan,
            tests=(
                Predicate(self.zone, "ne", Literal("north", "text", "north")),
                Predicate(self.duration, "ge", number(30)),
                Predicate(self.hours, "lt", number(4), "metric2"),
            ),
            having=(
                Output(self.duration, "avg"),
                Predicate(self.duration, "gt", number(32), "having"),
            ),
        )
        self.assertEqual(self.execute(plan), [("west", 5, 70)])
        self.assertEqual(
            self.execute(
                replace(
                    plan,
                    limit=1,
                    having=(
                        Output(self.hours, "max"),
                        Predicate(self.hours, "lt", number(4), "having"),
                    ),
                )
            ),
            [],
        )

    def test_scalar_aggregates_do_not_drop_unmatched_facts(self):
        plan = replace(self.plan, outputs=self.plan.outputs[1:], order=())
        self.assertEqual(self.execute(plan), [(29, 73)])

    def test_equivalent_grouping_reference(self):
        plan = replace(
            self.plan,
            outputs=(Output(Field("shifts", "centre", "INTEGER")), *self.plan.outputs[1:]),
        )
        self.assertEqual(self.execute(plan), [(1, 9, 70), (2, 9, 0)])

    def test_no_scope_or_grain_guessing(self):
        cases = (
            replace(self.plan, outputs=self.plan.outputs[:2]),
            replace(self.plan, outputs=(Output(self.hours), *self.plan.outputs[1:])),
            replace(self.plan, tests=(Predicate(self.hours, "gt", self.duration),)),
            replace(self.plan, tests=(Predicate(self.hours, "gt", number(1), "metric3"),)),
            replace(self.plan, tests=(Predicate(self.hours, "gt", number(1)),), combine="or"),
            replace(self.plan, join="anti"),
            replace(self.plan, rollup=True),
        )
        for plan in cases:
            with self.subTest(plan=plan):
                self.assertFalse(list(branch_candidates(self.schema, plan, {})))

    def test_different_schema_multicolumn_relationships_and_identifiers(self):
        self.con.execute("""
            CREATE TABLE "_Grouped0" ("group" VARCHAR, seq INTEGER, PRIMARY KEY ("group", seq));
            INSERT INTO "_Grouped0" VALUES ('a',1),('b',1);
            CREATE TABLE "wind samples" (g VARCHAR, n INTEGER, gust DOUBLE,
                FOREIGN KEY (g,n) REFERENCES "_Grouped0"("group",seq));
            INSERT INTO "wind samples" VALUES ('a',1,12), ('a',1,4), ('b',1,15);
            CREATE TABLE precipitation (project VARCHAR, run INTEGER, mm INTEGER,
                FOREIGN KEY (project,run) REFERENCES "_Grouped0"("group",seq));
            INSERT INTO precipitation VALUES ('a',1,1), ('a',1,1), ('b',1,8);
        """)
        self.schema = Schema.from_connection(self.con)
        tables = {"wind samples", "precipitation", "_Grouped0"}
        plan = Plan(
            "wind samples",
            tuple(self.schema.trees("wind samples", tables)[0]),
            (
                Output(Field("wind samples", "gust", "DOUBLE"), "avg"),
                Output(Field("_Grouped0", "group", "VARCHAR")),
                Output(Field("precipitation", "mm", "INTEGER"), "sum"),
            ),
            order=((2, False),),
        )
        self.assertEqual(self.execute(plan), [(8, "a", 2), (15, "b", 8)])

    def test_align_shared_labels_without_multiplying_sibling_rows(self):
        self.con.execute("""
            ALTER TABLE visits ADD COLUMN kind VARCHAR DEFAULT 'late';
        """)
        self.schema = Schema.from_connection(self.con)
        label = Output(Field("shifts", "kind", "VARCHAR"))
        plan = replace(
            self.plan,
            root="shifts",
            tree=tuple(self.schema.trees("shifts", set(self.schema.tables))[0]),
            outputs=(label, *self.plan.outputs[1:]),
            join="left",
            order=((1, False),),
        )
        self.assertEqual(self.execute(plan, zero=True), [("early", 15, 0), ("late", 14, 73)])
