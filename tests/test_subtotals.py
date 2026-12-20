"""Offline hierarchy tests with real nulls, incomplete ratios, and ties."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, InvalidPlan, Output, bind
from beak.general.schema import Schema
from beak.general.subtotals import Measure, Subtotals, candidates


class Votes:
    def __init__(self, picks):
        self.calls = 0
        self.picks = picks

    def decide(self, state, tasks):
        self.calls += 1
        result = {}
        for name, (_, options) in tasks.items():
            choice = self.picks.get(name, next(iter(options)))
            if callable(choice):
                choice = next(k for k, label in options.items() if choice(label))
            if choice not in options:
                raise AssertionError((name, choice, options))
            result[name] = {
                "choice": choice,
                "probabilities": {k: float(k == choice) for k in options},
            }
        return result


class SubtotalReports(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1, "enable_external_access": False})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE sites(sid INTEGER PRIMARY KEY, district VARCHAR);
            CREATE TABLE readings(site INTEGER REFERENCES sites(sid), unit VARCHAR,
                phase INTEGER, recorded DATE, stored INTEGER, generated INTEGER, accepted BOOLEAN);
            INSERT INTO sites VALUES (1,'N'),(2,'S');
            INSERT INTO readings VALUES
                (1,'A',1,'2025-01-01',5,10,true),
                (1,'A',1,'2025-01-02',15,90,true),
                (1,'A',2,'2025-01-01',6,10,true),
                (1,'B',1,'2025-02-01',6,10,true),
                (1,NULL,1,'2025-02-02',0,0,true),
                (2,'A',1,'2025-01-02',7,10,true),
                (2,'C',1,'2025-02-02',1,1,true),
                (2,'A',2,'2024-12-31',9,10,false);
        """)
        self.schema = Schema.from_connection(self.db)
        self.fields = {
            c: Field(t, c, kind)
            for t, cols in self.schema.tables.items()
            for c, kind in cols.items()
        }

    def propose(self, question, choices, **shape):
        self.client = Votes(choices)
        trees = self.schema.trees("readings", set(self.schema.tables))
        plans = candidates(
            self.client,
            self.schema,
            "readings",
            trees,
            self.fields,
            question,
            question,
            shape,
            date(2026, 1, 1),
        )
        return bind(self.schema, plans, nulls=shape.get("nulls"), row_limit=shape.get("row_limit"))

    def report(self, question, choices, **shape):
        bound = self.propose(question, choices, **shape)
        self.assertEqual(len(bound), 1)
        self.sql, self.info = next(iter(bound.items()))
        return self.db.execute(self.sql).fetchall()

    def test_actual_null_and_rollup_null_are_distinct(self):
        rows = self.report(
            "District and unit, total stored from accepted readings, flag each grouping key. "
            "Include subtotals and grand total. Sort by district and unit nulls first then unit flag.",
            {
                "groups": "2",
                "g1": "district",
                "g2": "unit",
                "m1": "sum",
                "m1_x": "stored",
                "flags": "each",
                "where_accepted": lambda s: s.endswith("= TRUE"),
                "s1": "1asc",
                "s2": "2asc",
                "s3": "5asc",
            },
            nulls="first",
        )
        self.assertEqual(
            rows[:3], [(None, None, 40, 1, 1), ("N", None, 0, 0, 0), ("N", None, 32, 0, 1)]
        )
        self.assertEqual(len(rows), 8)
        self.assertIn("ORDER BY 1 ASC NULLS FIRST, 2 ASC NULLS FIRST, 5 ASC NULLS FIRST", self.sql)

    def test_rank_within_immediate_parent_at_every_depth(self):
        rows = self.report(
            "Roll up accepted readings by district then unit then phase with grand total. "
            "Show ratio of total stored to total generated, grouping level, rank descending among siblings.",
            {
                "groups": "3",
                "g1": "district",
                "g2": "unit",
                "g3": "phase",
                "flags": "level",
                "m1": "ratio",
                "m1_x": "stored",
                "m1_y": "generated",
                "rank": "rank",
                "scope": "parent",
                "where_accepted": lambda s: s.endswith("= TRUE"),
            },
        )
        ratios = {(a, b, c, level): (ratio, rank) for a, b, c, ratio, level, rank in rows}
        self.assertEqual(ratios[None, None, None, 3], (40 / 131, 1))
        self.assertEqual(ratios["N", None, None, 2], (32 / 120, 2))
        self.assertEqual(ratios["S", None, None, 2], (8 / 11, 1))
        self.assertEqual(ratios["N", "A", None, 1], (26 / 110, 2))
        self.assertEqual(ratios["N", None, None, 1], (None, 3))
        self.assertEqual(ratios["S", "A", None, 1], (7 / 10, 2))
        self.assertEqual(ratios["N", "A", 1, 0], (20 / 100, 2))
        self.assertEqual(ratios["N", "A", 2, 0], (6 / 10, 1))
        self.assertEqual(ratios["S", "A", 1, 0], (7 / 10, 1))

    def test_dense_rank_at_level_and_column_permutation(self):
        rows = self.report(
            "Rollup accepted records with grouping id, district, unit and phase, sum stored, "
            "dense rank by sum across each level. Sort by grouping id descending, rank then district.",
            {
                "groups": "3",
                "g1": "district",
                "g2": "unit",
                "g3": "phase",
                "flags": "mask",
                "m1": "sum",
                "m1_x": "stored",
                "rank": "dense_rank",
                "scope": "level",
                "layout": "fkmr",
                "s1": "5desc",
                "s2": "6asc",
                "s3": "1asc",
                "where_accepted": lambda s: s.endswith("= TRUE"),
            },
            nulls="last",
        )
        self.assertEqual(rows[0], (7, None, None, None, 40, 1))
        self.assertIn((0, "N", "A", 2, 6, 3), rows)
        self.assertIn((0, "N", "B", 1, 6, 3), rows)
        self.assertIn((0, "S", "C", 1, 1, 4), rows)
        self.assertIn("ORDER BY 1 DESC NULLS LAST, 6 ASC NULLS LAST, 2 ASC NULLS LAST", self.sql)
        self.assertEqual(self.sql.count("NULLS LAST"), 3)

    def test_relative_difference_percentage_and_date_filter(self):
        rows = self.report(
            "By calendar month in 2025 show the percentage of generated output left after storage, "
            "include a grand total with a subtotal flag. Sort by month nulls last.",
            {
                "groups": "1",
                "g1": "recorded",
                "time_g1": "month",
                "flags": "subtotal",
                "m1": "pct_margin",
                "m1_x": "generated",
                "m1_y": "stored",
                "where_recorded": lambda s: "2025-01-01" in s and "2026-01-01" in s,
                "s1": "1asc",
            },
            nulls="last",
        )
        self.assertEqual(
            rows,
            [
                (date(2025, 1, 1), 8700 / 120, 0),
                (date(2025, 2, 1), 400 / 11, 0),
                (None, 9100 / 131, 1),
            ],
        )

    def test_reverse_hierarchy_and_omit_grand_total(self):
        rows = self.report(
            "Unit then district totals stored, with left-to-right subtotals only. "
            "Show a grouping flag for unit and omit the grand total.",
            {
                "groups": "2",
                "g1": "unit",
                "g2": "district",
                "m1": "sum",
                "m1_x": "stored",
                "levels": "depths_1",
                "flags": "flag1",
            },
            reverse_rollup=True,
        )
        self.assertIn((None, "S", 17, 1), rows)
        self.assertIn((None, "N", 32, 1), rows)
        self.assertEqual(len(rows), 7)

    def test_partial_hierarchy_hidden_rank_measure_and_final_cap(self):
        rows = self.report(
            "Detail totals stored by district and unit plus a grand total only, with a grand flag. "
            "Rank by stored over generated within each parent, order by district then rank. Limit to 2 rows.",
            {
                "groups": "2",
                "g1": "district",
                "g2": "unit",
                "m1": "sum",
                "m1_x": "stored",
                "levels": "depths_0",
                "flags": "grand",
                "rank": "rank",
                "rank_by": "ratio",
                "rank_x": "stored",
                "rank_y": "generated",
                "s1": "1asc",
                "s2": "5asc",
            },
            nulls="last",
            row_limit=2,
        )
        self.assertEqual(rows, [("N", "B", 6, 0, 1), ("N", "A", 26, 0, 2)])
        self.assertTrue(self.sql.endswith("NULLS LAST\nLIMIT 2"))

    def test_distinct_counts_recomputed_for_grand_total(self):
        rows = self.report(
            "By district and in a grand total show the total stored and count distinct units.",
            {
                "groups": "1",
                "g1": "district",
                "measures": "2",
                "m1": "sum",
                "m1_x": "stored",
                "m2": "unique",
                "m2_x": "unit",
                "flags": "none",
            },
        )
        self.assertCountEqual(rows, [("N", 32, 2), ("S", 17, 2), (None, 49, 3)])

    def test_no_decisions_for_unrelated_reports(self):
        for question in [
            "Sum stored by district.",
            "Rank units by stored.",
            "Show rows labeled 'grand total'.",
            "Each district's share of the grand total.",
        ]:
            self.assertFalse(self.propose(question, {}))
            self.assertEqual(self.client.calls, 0)

    def test_all_grouping_keys_appended_in_display_order(self):
        self.report(
            "Show total stored followed by district and unit with subtotals, sorting by "
            "total descending then by all grouping keys, nulls first.",
            {
                "groups": "2",
                "g1": "district",
                "g2": "unit",
                "flags": "none",
                "m1": "sum",
                "m1_x": "stored",
                "layout": "mk",
                "s1": "3desc",
            },
            nulls="first",
            sort_groups=True,
        )
        self.assertIn("ORDER BY 1 DESC NULLS FIRST, 2 ASC NULLS FIRST, 3 ASC NULLS FIRST", self.sql)

    def test_invalid_rank_and_aggregate_are_rejected(self):
        metric = Measure("sum", self.fields["stored"])
        with self.assertRaises(InvalidPlan):
            Subtotals(
                "readings",
                (),
                (Output(self.fields["unit"]),),
                (metric,),
                ("g1", "m1", "rank"),
                (1, 0),
                rank="unsafe()",
                rank_by=metric,
            ).sql()
        with self.assertRaises(InvalidPlan):
            Measure("arbitrary", self.fields["stored"], self.fields["generated"]).expr()

    def test_conditionally_order_detail_without_reordering_subtotals(self):
        rows = self.report(
            "Roll up accepted readings by district and unit with a grand total. "
            "Total stored, grouping level and rank within parent. Sort by level descending, "
            "district for detail only, rank descending, nulls first.",
            {
                "groups": "2", "g1": "district", "g2": "unit",
                "flags": "level", "m1": "sum", "m1_x": "stored",
                "rank": "rank", "scope": "parent", "scope_g1": "detail",
                "where_accepted": lambda s: s.endswith("= TRUE"),
                "s1": "4desc", "s2": "1asc", "s3": "5desc",
            },
            nulls="first",
        )
        self.assertEqual([r[0] for r in rows[:3]], [None, "S", "N"])
        self.assertEqual([r[0] for r in rows[3:]], ["N", "N", "N", "S", "S"])
        self.assertIn("CASE WHEN grouping_id(", self.sql)
        self.assertIn("END ASC NULLS FIRST", self.sql)
