"""Synthetic checks for peer comparisons over per-member aggregates."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, bind
from beak.general.peers import _ordered_page, candidates
from beak.general.schema import Schema


class Votes:
    def __init__(self, changes):
        self.choices = {
            "mode": "detail",
            "metric": "f3",
            "op": "sum",
            "entity": "d1",
            "parent": "d0",
            "reference": "avg",
            "comparison": "gt",
            # The raw reading is a plausible but invalid grouping dimension.
            "out1": {"d3": 0.55, "d2": 0.35, "value": 0.10},
            "s1": "stop",
        } | changes

    def decide(self, state, tasks):
        result = {}
        for k, (_, opts) in tasks.items():
            pick = self.choices.get(k, next(iter(opts)))
            weights = {pick: 1.0} if isinstance(pick, str) else pick
            if not weights.keys() <= opts.keys():
                raise AssertionError((k, opts, weights))
            result[k] = {
                "choice": max(weights, key=weights.get),
                "probabilities": {o: weights.get(o, 0) for o in opts},
            }
        return result


class PeerGrainTests(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1, "enable_external_access": False})
        self.addCleanup(self.db.close)
        self.db.execute("""
          CREATE TABLE signals(chamber VARCHAR, observer INTEGER, tag VARCHAR, quanta INTEGER);
          INSERT INTO signals VALUES
            ('X',1,'amber',2), ('X',1,'amber',7), ('X',2,'blue',4), ('X',2,'blue',1),
            ('Y',1,'amber',4), ('Y',1,'amber',7), ('Y',2,'blue',1), ('Y',3,'red',4),
            ('Z',2,'blue',5), ('Z',4,'green',1);
        """)
        self.schema = Schema.from_connection(self.db)
        self.fields = {
            f"f{i}": Field("signals", k, t)
            for i, (k, t) in enumerate(self.schema.tables["signals"].items())
        }

    def plans(self, text, *, width=1, **changes):
        plans = candidates(
            Votes(changes),
            self.schema,
            "signals",
            [[]],
            self.fields,
            text,
            text,
            {"width": str(width), "sorts": "1"},
            date(2026, 1, 1),
        )
        return bind(self.schema, plans, max_plans=8)

    def test_high_probability_raw_measure_cannot_split_a_member(self):
        choices = self.plans(
            "Per chamber, find observers with total quanta greater than the average "
            "observer total. Display the first 2 tags in ascending order."
        )
        self.assertTrue(choices)
        for sql in choices:
            self.assertTrue(sql.endswith("ORDER BY 1 ASC\nLIMIT 2"))
            self.assertNotIn('"signals"."quanta",', sql)
        # The hidden chamber is significant. The same observer qualifies twice.
        first = next(iter(choices))
        self.assertEqual(self.db.execute(first).fetchall(), [("amber",), ("amber",)])

    def test_correct_aggregate_value_still_displayable(self):
        choices = self.plans(
            "Show observer labels and totals above the chamber average.",
            width=2,
            out2="value",
            s1="2desc",
        )
        self.assertEqual(len(choices), 1)
        self.assertEqual(
            self.db.execute(next(iter(choices))).fetchall(),
            [("amber", 11), ("amber", 9), ("blue", 5)],
        )

    def test_explicit_parent_can_also_supply_the_measure(self):
        choices = self.plans(
            "For each observer, find totals of their numeric identifier per chamber above "
            "the average per chamber. Show the observer identifier.",
            metric="f1",
            entity="d0",
            parent="d1",
            out1="d1",
        )
        self.assertEqual(len(choices), 1)
        self.assertEqual(self.db.execute(next(iter(choices))).fetchall(), [(2,)])

    def test_raw_comparison_does_not_use_group_by(self):
        choices = self.plans(
            "List individual readings above the chamber mean. Return the first 1 reading in descending order.",
            op="raw",
            entity="none",
            out1="d3",
        )
        self.assertEqual(len(choices), 1)
        sql = next(iter(choices))
        self.assertNotIn("GROUP BY", sql)
        self.assertEqual(self.db.execute(sql).fetchall(), [(7,)])

    def test_page_requires_unambiguous_global_order(self):
        self.assertEqual(
            _ordered_page("show up to 1,000 labels in descending order.", 1), (((1, True),), 1000)
        )
        self.assertIsNone(_ordered_page("show the first 4 labels in ascending order.", 2))
        for text in [
            "show the first 4 labels per group in ascending order.",
            "for each chamber, display the first 4 labels in ascending order.",
            "filter on 'show first 4 labels in ascending order.'",
            "take the first 4 labels in ascending order with ties.",
            "list the first 0 labels in descending order.",
        ]:
            with self.subTest(text=text):
                self.assertIsNone(_ordered_page(text, 1))
