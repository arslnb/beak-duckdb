"""Exercise compiled plans against a small, independent observing log."""

import unittest
from dataclasses import replace
from datetime import date

import duckdb

from beak.general.algebra import (
    Field,
    InvalidPlan,
    Output,
    Plan,
    Window,
    bind,
)
from beak.general.algebra import Test as Predicate
from beak.general.literals import Literal
from beak.general.schema import Edge, Schema

ROW = Field("sessions", "id", "INTEGER")
SCOPE = Field("sessions", "scope_id", "INTEGER")
BAND = Field("sessions", "band", "VARCHAR")
OBSERVED = Field("sessions", "observed", "DATE")
SIGNAL = Field("sessions", "signal", "INTEGER")
EXPOSURE = Field("sessions", "exposure", "INTEGER")
VERIFIED = Field("sessions", "verified", "BOOLEAN")
NOTE = Field("sessions", 'observer"s note', "VARCHAR")
TRUE = Literal("yes", "bool", "true")
NULL = Literal("missing", "null", "")


def number(n):
    return Literal(str(n), "number", str(n))


def text(s):
    return Literal(s, "text", s)


class AlgebraTest(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE scopes(id INTEGER PRIMARY KEY, label VARCHAR);
            INSERT INTO scopes VALUES (1,'Quartz'), (2,'Onyx'), (3,'Coral');
            CREATE TABLE sessions(
                id INTEGER, scope_id INTEGER REFERENCES scopes(id), band VARCHAR, observed DATE,
                signal INTEGER, exposure INTEGER, verified BOOLEAN, "observer""s note" VARCHAR
            );
            INSERT INTO sessions VALUES
                (1,1,'red',   '2024-01-31', 8,2,true, 'O''Brien 100%_A'),
                (2,1,'red',   '2024-02-01', 4,6,false,NULL),
                (3,1,'blue',  '2024-02-06', 3,0,true, '100xyzA'),
                (4,2,'blue',  '2024-02-15', 6,0,true, 'review'),
                (5,2,'green', '2024-03-01',12,0,false,'review');
        """)
        self.schema = Schema.from_connection(self.con)
        self.ids = Plan("sessions", (), (Output(ROW),), order=((1, False),))

    def check_rows(self, plan, expected):
        # Exercise the same SQL validator and empty-schema binder as the planner.
        sql = plan.sql()
        self.assertEqual(bind(self.schema, [(plan, "candidate")]), {sql: "candidate"}, sql)
        self.assertEqual(self.con.execute(sql).fetchall(), expected, sql)

    def test_quoted_identifiers_and_case_insensitive_literal_matching(self):
        for op, value, ids in (
            ("eq", "o'brien 100%_a", [1]),
            ("starts_with", "O'BR", [1]),
            ("contains", "100%_", [1]),
            ("ends_with", "_a", [1]),
            ("excludes", "review", [1, 3]),
            ("eq", "x' OR '1'='1", []),
        ):
            with self.subTest(op=op, value=value):
                plan = replace(self.ids, tests=(Predicate(NOTE, op, text(value)),))
                self.check_rows(plan, [(i,) for i in ids])

    def test_period_is_half_open_and_null_checks_are_explicit(self):
        feb = Literal("February", "period", "", date(2024, 2, 1), date(2024, 3, 1))
        tests = (Predicate(OBSERVED, "eq", feb),)
        self.check_rows(replace(self.ids, tests=tests), [(2,), (3,), (4,)])
        for op, expected in (("eq", [(2,)]), ("ne", [(3,), (4,)])):
            self.check_rows(replace(self.ids, tests=(*tests, Predicate(NOTE, op, NULL))), expected)

    def test_value_lists_and_column_comparisons(self):
        tests = (
            Predicate(BAND, "eq", text("red")),
            Predicate(BAND, "eq", text("green")),
            Predicate(SIGNAL, "gt", EXPOSURE),
        )
        self.check_rows(replace(self.ids, tests=tests, combine="values"), [(1,), (5,)])
        self.check_rows(replace(self.ids, tests=tests, combine="or"), [(i,) for i in range(1, 6)])
        self.check_rows(replace(self.ids, tests=tests, combine="and"), [])

    def test_incompatible_field_comparisons_do_not_reach_execution(self):
        for left, right in ((OBSERVED, BAND), (NOTE, OBSERVED), (SIGNAL, BAND), (VERIFIED, ROW)):
            with self.subTest(left=left, right=right):
                condition = Predicate(left, "ne", right, "metric1")
                invalid = Plan("sessions", (), (Output(None, "count"),), (condition,))
                with self.assertRaises(InvalidPlan):
                    invalid.sql()
                self.assertEqual(
                    bind(self.schema, [(invalid, "unsafe cast"), (self.ids, "valid")]),
                    {self.ids.sql(): "valid"},
                )

    def test_compatible_comparisons_preserve_numeric_calendar_and_text_keys(self):
        self.con.execute("""
            CREATE TABLE readings(code VARCHAR, alias VARCHAR, day DATE, at_time TIMESTAMP,
                                  amount DECIMAL(7,2), target BIGINT);
            INSERT INTO readings VALUES
                ('42','42','2024-06-01','2024-06-01 12:00:00',4.25,4),
                ('42','0042','2024-06-01','2024-06-02 12:00:00',5,4)
        """)
        self.schema = Schema.from_connection(self.con)
        columns = {k: Field("readings", k, v) for k, v in self.schema.tables["readings"].items()}
        tests = (
            Predicate(columns["day"], "lt", columns["at_time"]),
            Predicate(columns["amount"], "gt", columns["target"]),
            Predicate(columns["code"], "eq", columns["alias"]),
            Predicate(columns["code"], "eq", number(42)),
        )
        self.check_rows(Plan("readings", (), (Output(columns["code"]),), tests), [("42",)])

    def test_grouped_conditional_aggregate_and_having(self):
        total = Output(SIGNAL, "sum")
        plan = Plan(
            "sessions",
            (),
            (Output(SCOPE), total, Output(SIGNAL, "sum"), Output(BAND, "unique")),
            tests=(Predicate(VERIFIED, "eq", TRUE, "metric3"),),
            having=(total, Predicate(SIGNAL, "lt", number(18), "having")),
        )
        self.check_rows(plan, [(1, 15, 11, 2)])

    def test_grouping_by_truncated_dates(self):
        plan = Plan(
            "sessions",
            (),
            (Output(OBSERVED, calc="month"), Output(None, "count")),
            order=((2, True), (1, False)),
            limit=2,
        )
        self.check_rows(plan, [(date(2024, 2, 1), 3), (date(2024, 1, 1), 1)])

    def test_compound_statistics_share_a_filter_and_handle_zero_mean(self):
        plan = Plan(
            "sessions",
            (),
            (
                Output(SCOPE),
                Output(SIGNAL, "spread"),
                Output(EXPOSURE, "coefficient", digits=2),
                Output(OBSERVED, "span", "day"),
            ),
            tests=(Predicate(VERIFIED, "eq", TRUE, "metric2"),),
            order=((1, False),),
        )
        self.check_rows(plan, [(1, 5, 1.15, 6), (2, 0, None, 15)])
        for bad in [
            Output(SIGNAL, "span", "day"),
            Output(BAND, "spread"),
            Output(OBSERVED, "span", "unknown"),
        ]:
            with self.assertRaises(InvalidPlan):
                bad.expr()

    def test_anti_join_returns_only_unmatched_scopes(self):
        label = Field("scopes", "label", "VARCHAR")
        edge = Edge("scopes", "sessions", (("id", "scope_id"),), 1.0)
        plan = Plan("scopes", (edge,), (Output(label),), join="anti")
        self.check_rows(plan, [("Coral",)])

    def test_ratio_of_sums_handles_zero_denominators(self):
        ratio = Output(SIGNAL, calc="ratio", other=EXPOSURE, digits=2)
        plan = Plan("sessions", (), (Output(SCOPE), ratio), order=((1, False),))
        self.check_rows(plan, [(1, 1.88), (2, None)])

    def test_running_total_after_grouping_restarts_per_partition(self):
        plan = Plan(
            "sessions",
            (),
            (Output(SCOPE), Output(BAND), Output(SIGNAL, "sum"), Output(SIGNAL)),
            order=((1, False), (2, False)),
            window_slot=4,
            window=Window("running", SCOPE, SIGNAL, order=BAND, aggregate="sum"),
        )
        self.check_rows(
            plan, [(1, "blue", 3, 3), (1, "red", 12, 15), (2, "blue", 6, 6), (2, "green", 12, 18)]
        )

    def test_partition_share_handles_a_zero_total(self):
        plan = Plan(
            "sessions",
            (),
            (Output(ROW), Output(EXPOSURE)),
            order=((1, False),),
            window=Window("percent", SCOPE, EXPOSURE),
            window_slot=2,
        )
        self.check_rows(plan, [(1, 25.0), (2, 75.0), (3, 0.0), (4, None), (5, None)])

    def test_running_count_orders_by_grouped_key_even_when_counting_that_field(self):
        plan = Plan(
            "sessions",
            (),
            (Output(OBSERVED, calc="month_num"), Output(None, "count"), Output(OBSERVED)),
            order=((1, False),),
            window_slot=3,
            window=Window("running", None, OBSERVED, order=OBSERVED, aggregate="count"),
        )
        self.check_rows(plan, [(1, 1, 1), (2, 3, 4), (3, 1, 5)])
        # Choosing the metric explicitly is still a different operation.
        by_count = replace(plan.window, order=None, desc=True, kind="rank")
        self.check_rows(replace(plan, window=by_count), [(1, 1, 2), (2, 3, 1), (3, 1, 2)])

    def test_partition_and_order_use_transformed_group_keys(self):
        plan = Plan(
            "sessions",
            (),
            (Output(OBSERVED, calc="month_num"), Output(BAND), Output(SIGNAL)),
            order=((1, False), (2, False)),
            window_slot=3,
            window=Window("running", OBSERVED, SIGNAL, order=BAND, aggregate="sum"),
        )
        self.check_rows(plan, [(1, "red", 8), (2, "blue", 9), (2, "red", 13), (3, "green", 12)])
        lag = Window("lag", None, SIGNAL, order=OBSERVED, aggregate="sum")
        self.check_rows(
            replace(
                plan,
                outputs=(plan.outputs[0], Output(SIGNAL)),
                window=lag,
                window_slot=2,
                order=((1, False),),
            ),
            [(1, None), (2, 8), (3, 13)],
        )

    def test_qualify_filters_raw_and_grouped_rows(self):
        above = Window("above", SCOPE, SIGNAL)
        self.check_rows(replace(self.ids, window=above), [(1,), (5,)])
        plan = Plan(
            "sessions",
            (),
            (Output(SCOPE), Output(BAND), Output(SIGNAL, "sum")),
            order=((1, False),),
            window=Window("top", SCOPE, SIGNAL, aggregate="sum", desc=True, n=1),
        )
        self.check_rows(plan, [(1, "red", 12), (2, "green", 12)])

    def test_set_branches_share_where_and_apply_final_order(self):
        tests = (
            Predicate(VERIFIED, "eq", TRUE),
            Predicate(SCOPE, "eq", number(1), "first"),
            Predicate(SCOPE, "eq", number(2), "second"),
        )
        for op, expected in (
            ("union", ["blue", "red"]),
            ("union_all", ["blue", "blue", "red"]),
            ("intersect", ["blue"]),
            ("except", ["red"]),
        ):
            with self.subTest(op=op):
                plan = Plan("sessions", (), (Output(BAND),), tests, order=((1, False),), set_op=op)
                self.check_rows(plan, [(v,) for v in expected])

    def test_invalid_expressions_fail_before_binding(self):
        invalid = [
            replace(self.ids, outputs=()),
            replace(self.ids, outputs=(Output(ROW), Output(ROW))),
            replace(self.ids, outputs=(Output(None, "sum"),)),
            replace(self.ids, outputs=(Output(SIGNAL, calc="mul"),)),
            replace(self.ids, tests=(Predicate(ROW, "eq", ROW),)),
            replace(self.ids, tests=(Predicate(ROW, "lt", NULL),)),
            replace(self.ids, tests=(Predicate(ROW, "eq", Literal("bad", "number", "1+1")),)),
            replace(self.ids, tests=(Predicate(ROW, "eq", number(1), "metric1"),)),
            replace(self.ids, join="anti"),
            replace(self.ids, set_op="union"),
        ]
        for plan in invalid:
            with self.subTest(plan=plan), self.assertRaises(InvalidPlan):
                plan.sql()

    def test_bind_skips_invalid_candidates_and_deduplicates_valid_sql(self):
        missing = Field("sessions", "unrecorded", "INTEGER")
        other = replace(self.ids, outputs=(Output(BAND),))
        candidates = [
            (replace(self.ids, outputs=(Output(missing),)), "unknown field"),
            (replace(self.ids, outputs=(Output(BAND, "sum"),)), "wrong type"),
            (replace(self.ids, order=((2, False),)), "invalid order"),
            (replace(self.ids, outputs=()), "empty"),
            (self.ids, "first"),
            (self.ids, "duplicate"),
            (other, "second"),
            (replace(self.ids, limit=1), "beyond limit"),
        ]
        self.assertEqual(
            bind(self.schema, candidates, max_plans=2),
            {self.ids.sql(): "first", other.sql(): "second"},
        )

    def test_bind_unknown_relations_do_not_abort_remaining_plans(self):
        edge = Edge("sessions", "unlisted", (("scope_id", "id"),), 1.0)
        candidates = [
            (replace(self.ids, root="unlisted"), "unknown root"),
            (replace(self.ids, tree=(edge,)), "unknown join"),
            (self.ids, "valid"),
        ]
        self.assertEqual(bind(self.schema, candidates), {self.ids.sql(): "valid"})

    def test_bind_zero_limit_returns_no_candidates(self):
        self.assertEqual(bind(self.schema, [(self.ids, "valid")], max_plans=0), {})

    def test_entity_counts_averaged_within_each_band(self):
        plan = Plan(
            "sessions",
            (),
            (Output(BAND), Output(None, "count")),
            reduce_by=SCOPE,
            reduce_op="avg",
            order=((1, False),),
        )
        self.check_rows(plan, [("blue", 1), ("green", 1), ("red", 2)])
        self.check_rows(replace(plan, outputs=(Output(None, "count"),), order=()), [(2.5,)])

    def test_rollup(self):
        plan = Plan(
            "sessions", (), (Output(SCOPE), Output(None, "count")), rollup=True, order=((1, False),)
        )
        self.check_rows(plan, [(1, 3), (2, 2), (None, 5)])

    def test_no_matching_row_in_subset(self):
        label = Field("scopes", "label", "VARCHAR")
        edge = Edge("scopes", "sessions", (("id", "scope_id"),), 1.0)
        plan = Plan(
            "scopes",
            (edge,),
            (Output(label),),
            (Predicate(BAND, "eq", text("red")),),
            join="anti",
            order=((1, False),),
        )
        self.check_rows(plan, [("Coral",), ("Onyx",)])
