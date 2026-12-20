"""Synthetic checks for typed row arithmetic and coordinated projections."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, InvalidPlan, bind
from beak.general.arithmetic import Statistic, candidates
from beak.general.formulas import Measure
from beak.general.schema import Schema


class Votes:
    def __init__(self, choices):
        self.choices = choices
        self.calls = 0

    def decide(self, state, tasks):
        self.calls += 1
        result = {}
        for key, (_, options) in tasks.items():
            choice = self.choices.get(key, next(iter(options)))
            if callable(choice):
                choice = next(k for k, v in options.items() if choice(v))
            if choice not in options:
                raise AssertionError((key, choice, options))
            result[key] = {
                "choice": choice,
                "probabilities": {k: float(k == choice) for k in options},
            }
        return result


class ArithmeticTests(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1, "enable_external_access": False})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE sites(sid INTEGER PRIMARY KEY, zone VARCHAR, gain DOUBLE);
            CREATE TABLE cycles(site INTEGER REFERENCES sites(sid), started DATE,
                amount DOUBLE, loss DOUBLE, active BOOLEAN,
                length_a DOUBLE, width_a DOUBLE, length_b DOUBLE, width_b DOUBLE);
            CREATE TABLE visits(location INTEGER REFERENCES sites(sid), hours_spent DOUBLE);
            INSERT INTO sites VALUES (1,'north',0.5),(2,'south',0),(3,'empty',0.25);
            INSERT INTO cycles VALUES
                (1,'2025-01-01',100,0.2,TRUE,  5,3,4,2),
                (1,'2025-02-01',40,0.5,TRUE,   2,2,3,2),
                (1,'2024-11-01',1000,0,FALSE, 20,2,1,NULL),
                (2,'2025-01-12',200,0.5,TRUE,  8,1,2,3);
        """)
        self.schema = Schema.from_connection(self.db)

    def propose(self, question, choices, *, root="cycles", tables=("cycles", "sites"), **shape):
        self.client = Votes(choices)
        fields = {c: Field(t, c, kind) for t in tables for c, kind in self.schema.tables[t].items()}
        trees = self.schema.trees(root, set(tables))
        return bind(
            self.schema,
            candidates(
                self.client,
                self.schema,
                root,
                trees,
                fields,
                question,
                question,
                {"width": "2", **shape},
                date(2026, 1, 1),
            ),
        )

    def run_report(self, *args, **kwargs):
        bound = self.propose(*args, **kwargs)
        self.assertEqual(len(bound), 1)
        self.sql, self.info = next(iter(bound.items()))
        return self.db.execute(self.sql).fetchall()

    def test_underestimated_width_shared_adjustments_and_order(self):
        rows = self.run_report(
            "For each zone report totals and averages of both original amount and amount "
            "reduced by loss then increased by gain for active cycles. "
            "Sort by adjusted total descending, breaking ties by zone.",
            {
                "groups": "1",
                "values": "2",
                "g1": "zone",
                "v1_stats": "sum_avg",
                "v1_formula": "plain",
                "v1_X": "amount",
                "v2_stats": "sum_avg",
                "v2_formula": "net",
                "v2_X": "amount",
                "v2_Y": "loss",
                "v2_Z": "gain",
                "where_active": lambda s: s.endswith("= TRUE"),
                "layout": "layout2",
                "s1": "4desc",
                "s2": "1asc",
            },
        )
        self.assertEqual(rows, [("north", 140, 150, 70, 75), ("south", 200, 100, 200, 100)])
        self.assertEqual(self.info["statistics"], 4)
        self.assertIn("ORDER BY 3 DESC, 1 ASC", self.sql)

    def test_spread_is_evaluated_before_reduction(self):
        rows = self.run_report(
            "Total and average of the spread between two products, length A times width A "
            "minus length B times width B.",
            {
                "values": "1",
                "v1_stats": "sum_avg",
                "v1_formula": "mul_minus_mul",
                "v1_X": "length_a",
                "v1_Y": "width_a",
                "v1_Z": "length_b",
                "v1_W": "width_b",
            },
            tables=("cycles",),
            width="1",
        )
        # The incomplete pair contributes to neither side.
        self.assertEqual(rows, [(7, 7 / 3)])

    def test_single_compound_statistic(self):
        rows = self.run_report(
            "Sum of length_a * width_a + length_b * width_b.",
            {
                "values": "1",
                "v1_stats": "sum",
                "v1_formula": "mul_plus_mul",
                "v1_X": "length_a",
                "v1_Y": "width_a",
                "v1_Z": "length_b",
                "v1_W": "width_b",
            },
            tables=("cycles",),
            width="1",
        )
        self.assertEqual(rows, [(47,)])

    def test_repeated_statistic_expands_an_underestimated_list(self):
        rows = self.run_report(
            "Total length A, total length B and total width B.",
            {
                "values": "3",
                "v1_stats": "sum",
                "v1_X": "length_a",
                "v2_stats": "sum",
                "v2_X": "length_b",
                "v3_stats": "sum",
                "v3_X": "width_b",
            },
            tables=("cycles",),
            width="1",
        )
        self.assertEqual(rows, [(35, 10, 7)])

    def test_single_numeric_column_can_have_several_statistics(self):
        self.db.execute("CREATE VIEW samples AS SELECT amount FROM cycles")
        self.schema = Schema.from_connection(self.db)
        rows = self.run_report(
            "Average, median and total amount.",
            {"values": "1", "v1_stats": "avg_median_sum"},
            root="samples",
            tables=("samples",),
            width="1",
        )
        self.assertEqual(rows, [(335, 150, 1340)])

    def test_shared_statistics_multiple_fields_and_limit(self):
        rows = self.run_report(
            "By zone, show the minimum, average and maximum of both amount and loss. "
            "Return only the zone with the highest average amount.",
            {
                "groups": "1",
                "values": "2",
                "g1": "zone",
                "v1_stats": "min_avg_max",
                "v1_X": "amount",
                "v2_stats": "min_avg_max",
                "v2_X": "loss",
                "layout": "layout1",
                "s1": "3desc",
                "limit": "one",
            },
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][:4], (40, 380, 1000, 0))
        self.assertEqual(rows[0][-2:], (0.5, "north"))
        self.assertIn("ORDER BY 2 DESC\nLIMIT 1", self.sql)

    def test_group_by_month_with_date_filter(self):
        rows = self.run_report(
            "In 2025, return total and average amount by month in chronological order.",
            {
                "groups": "1",
                "values": "1",
                "g1": "started",
                "time_g1": "month",
                "v1_stats": "sum_avg",
                "v1_X": "amount",
                "where_started": lambda s: "2025-01-01" in s and "2026-01-01" in s,
                "s1": "1asc",
            },
            tables=("cycles",),
        )
        self.assertEqual(rows, [(date(2025, 1, 1), 300, 150), (date(2025, 2, 1), 40, 40)])

    def test_empty_groups_and_child_filter(self):
        rows = self.run_report(
            "All zones, including empty zones, with the count of active cycles and total "
            "amount of active cycles, zero if none. Sort by zone.",
            {
                "groups": "1",
                "values": "2",
                "g1": "zone",
                "v1_stats": "rows",
                "v2_stats": "sum",
                "v2_X": "amount",
                "where_active": lambda s: s.endswith("= TRUE"),
                "s1": "1asc",
            },
            root="sites",
            join="left",
            zero=True,
        )
        self.assertEqual(rows, [("empty", 0, 0), ("north", 2, 140), ("south", 1, 200)])

    def test_independent_children_do_not_multiply(self):
        choices = {
            "groups": "1",
            "values": "1",
            "g1": "zone",
            "v1_stats": "sum_avg",
            "v1_formula": "mul",
            "v1_X": "amount",
            "v1_Y": "hours_spent",
        }
        self.assertFalse(
            self.propose(
                "Total and average of amount times hours spent by zone.",
                choices,
                root="sites",
                tables=("sites", "cycles", "visits"),
            )
        )

    def test_relevance_gate_precedes_decisions(self):
        for question, shape in [
            ("Summary of minutes and hours.", {}),
            ("Average amount by zone.", {}),
            ("Filter for the label 'total and average'.", {}),
            ("Sum and average by zone.", {"window": "top"}),
            ("Total and mean by zone.", {"having": "yes"}),
            ("Average of totals by zone.", {"reduce": "avg"}),
        ]:
            with self.subTest(question=question):
                self.assertFalse(self.propose(question, {}, **shape))
                self.assertEqual(self.client.calls, 0)

    def test_invalid_operators_and_types_rejected(self):
        numeric = Measure(Field("x", "x", "DOUBLE"), "raw")
        text = Measure(Field("x", "s", "VARCHAR"), "raw")
        for stat in (
            Statistic("sum); other", numeric),
            Statistic("sum", numeric, "*", numeric),
            Statistic("avg", numeric, "+"),
            Statistic("sum", text),
            Statistic("avg", numeric, "-", text),
        ):
            with self.assertRaises(InvalidPlan):
                stat.expr()
