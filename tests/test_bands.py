"""Explicit disjoint count intervals, with all column identities from the native plan."""

import unittest
from dataclasses import replace

import duckdb

from beak.general.algebra import Field, Output, Plan, Test, bind
from beak.general.bands import candidates, ranges
from beak.general.literals import Literal
from beak.general.schema import Schema


class IntervalCountTests(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1, "enable_external_access": False})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE events(orchard varchar, batch_no int, start_total int, end_total int,
                                 end_code int, load decimal(6,2), arrived date, departed date);
            INSERT INTO events VALUES
            ('xA',7,1,3,6,-0.5,'2025-01-01','2025-01-01'),
            ('xB',8,3,6,8,0.5,'2025-02-28','2025-03-01'),
            ('xA',7,6,10,1,1.5,'2024-02-28','2024-03-01'),
            ('xA',6,6,11,1,2,NULL,NULL),
            ('yA',7,1,8,2,0,'2025-01-01','2025-01-06'),
            ('yA',7,3,NULL,6,NULL,NULL,NULL);
        """)
        self.schema = Schema.from_connection(self.db)
        self.fields = {
            name: Field("events", name, kind) for name, kind in self.schema.tables["events"].items()
        }
        self.rows = Output(None, "count")
        self.plan = Plan("events", (), (self.rows,) * 3)

    def plans(self, question, **kw):
        native = replace(self.plan, **kw)
        return bind(self.schema, candidates(self.fields, [(native, {})], question))

    def check(self, text, expected, **kw):
        plans = self.plans(text, **kw)
        self.assertEqual(len(plans), 1, list(plans))
        sql = next(iter(plans))
        self.assertEqual(self.db.execute(sql).fetchall(), expected, sql)

    def test_prefix_differences_and_independent_interval(self):
        self.check(
            "For batches with batch number 7 through 8, group by the first 1 letter of orchard. "
            "Show counts with end minus start total of at most 2, 3–4 and over 4.",
            [("x", 1, 2, 0), ("y", 0, 0, 1)],
            outputs=(Output(self.fields["orchard"]),) + (self.rows,) * 4,
            order=((1, False),),
            tests=(Test(self.fields["batch_no"], "eq", Literal("Seven", "number", "7")),),
        )

    def test_decimal_cutoffs_and_nulls(self):
        self.check(
            "Counts by load: below 0, 0 to 1.5, and above 1.5.",
            [(1, 3, 1)],
            tests=(Test(self.fields["load"], "lt", Literal("Zero", "number", "0")),),
        )
        self.check("Count load under -0.25, -0.25–0 and over 0", [(1, 1, 3)])

    def test_date_diff_keeps_direction_and_handles_leap_day(self):
        self.check("Count departed minus arrived: < 1, 1-2, > 2 days.", [(1, 2, 1)])
        self.check("Count arrived minus departed: < -2, -2 to -1, >= 0 days.", [(1, 2, 1)])

    def test_filters_are_preserved_even_when_reusing_a_cutoff(self):
        self.check(
            "For batch 7, count end total under 7, 7-9, and above 9.",
            [(1, 1, 1)],
            tests=(Test(self.fields["batch_no"], "eq", Literal("7", "number", "7")),),
        )

    def test_invalid_intervals_are_not_offered(self):
        for text in (
            "at most 1, 1 to 3, over 3",
            "2-1, 4-5",
            "4-5, 2-3",
            "over 3, over 5",
            "1-2, 3-4, under 1",
            "1-2, 3-4 and humidity 5-6, 7-8",
            "under 3%, over 3%",
            "2-4, over 4 percent",
            ", ".join(f"{n} to {n}" for n in range(17)),
        ):
            with self.subTest(text=text):
                self.assertIsNone(ranges(text))

    def test_no_implicit_count_or_unrelated_column_or_unsupported_predicates(self):
        text = "Count load under 1, 1-2, over 2."
        for q in (
            "Group load under 1, 1-2, over 2.",
            "Count entries named 'load under 1, 1-2, over 2'.",
            "Count mystery minus unknown under 1, 1-2, over 2.",
            "Count load minus unknown under 1, 1-2, over 2.",
        ):
            self.assertFalse(self.plans(q))
        for kw in (
            {"outputs": (Output(self.fields["load"], "sum"), self.rows)},
            {"combine": "or"},
            {"distinct": True},
            {"tests": (Test(self.fields["load"], "eq", Literal("a", "text", "bad")),)},
            {"tests": (Test(self.fields["load"], "eq", Literal("a", "number", "2"), "metric1"),)},
        ):
            self.assertFalse(self.plans(text, **kw))
