"""Check bounded intermediate results, windows and final expressions in DuckDB."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, bind
from beak.general.layers import candidates
from beak.general.schema import Schema


class Pick:
    def __init__(self, rules):
        self.rules = rules

    def decide(self, state, tasks):
        votes = {}
        for name, (_, options) in tasks.items():
            k = self.rules.get(
                name, next((x for x in ("none", "stop", "no", "inner") if x in options), None)
            )
            if k not in options:
                lookup = [key for key, value in options.items() if value == k]
                if not lookup:
                    raise AssertionError(f"Could not find {name}={k}")
                k = lookup[0]
            votes[name] = {"choice": k, "probabilities": {o: float(o == k) for o in options}}
        return votes


class LayersTest(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect()
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE flights(pilot VARCHAR, base VARCHAR, minutes INT, training BOOLEAN);
            INSERT INTO flights VALUES ('Al','West',34,true), ('Jo','West',82,false),
                ('Kay','East',12,true),('Kay','East',100,false),('Jo','West',13,false),
                ('Jo','West',30,true),('Lee','East',55,false);
        """)
        self.schema = Schema.from_connection(self.db)
        self.fields = {
            c: Field(t, c, k) for t, cols in self.schema.tables.items() for c, k in cols.items()
        }
        self.pilot = '"flights"."pilot"'
        self.base = '"flights"."base"'
        self.minutes = 'sum("flights"."minutes")'

    def query(self, question, outputs, **kwargs):
        rules = {
            "layout": "reduce",
            "keys": "1",
            "metrics": "1",
            "g1": self.pilot,
            "m1": self.minutes,
            "s1": "1asc",
            **{f"out{i}": e for i, e in enumerate(outputs, 1)},
            **kwargs,
        }
        plans = candidates(
            Pick(rules),
            self.schema,
            "flights",
            [[]],
            self.fields,
            question,
            question,
            {"width": str(len(outputs))},
            date.today(),
        )
        queries = bind(self.schema, plans)
        self.assertEqual(len(queries), 1)
        return self.db.execute(next(iter(queries))).fetchall()

    def test_multiple_outer_results_reuse_one_measure(self):
        rows = self.query(
            "Average and maximum pilot totals per base",
            ["g1", "avg(m1)", "max(m1)"],
            keys="2",
            metrics="2",
            g1=self.base,
            g2=self.pilot,
            m2=self.minutes,
        )
        self.assertEqual(rows, [("East", 83.5, 112), ("West", 79.5, 125)])

    def test_qualified_counts_at_the_right_grain(self):
        rows = self.query(
            "How many pilots flew at least 100 minutes?", ["count(*)"], condition1="m1 >= 100"
        )
        self.assertEqual(rows, [(2,)])

    def test_filter_before_grouping(self):
        rows = self.query(
            "Mean of each pilot's non-training totals",
            ["avg(m1)"],
            filter_training='"flights"."training" = FALSE',
        )
        self.assertEqual(rows, [(250 / 3,)])

    def test_fraction_keeps_all_groups_in_denominator(self):
        rows = self.query(
            "Fraction of pilots with over 60 total minutes", ["avg(CAST(m1 > 60 AS INTEGER))"]
        )
        self.assertEqual(rows, [(0.5,)])

    def test_peer_comparison_across_intermediate_groups(self):
        rows = self.query(
            "Pilots whose total exceeds the average total",
            ["g1", "m1"],
            layout="compare",
            peer="m1 > avg(m1) OVER ()",
        )
        self.assertEqual(rows, [("Jo", 125), ("Kay", 112)])

    def test_count_after_peer_comparison_uses_mean_of_group_totals(self):
        # Four pilot totals average 81.5. Using the mean of individual
        # flights instead would incorrectly count Lee's 55 as well.
        rows = self.query(
            "How many pilots flew more than the average pilot total?",
            ["count(*)"],
            peer="m1 > avg(m1) OVER ()",
        )
        self.assertEqual(rows, [(2,)])

    def test_threshold_precedes_peer_comparison_and_reduction(self):
        rows = self.query(
            "Among pilots with at least 100 minutes, count those above their average total",
            ["count(*)"],
            condition1="m1 >= 100",
            peer="m1 > avg(m1) OVER ()",
        )
        self.assertEqual(rows, [(1,)])

    def test_reduce_qualified_groups_by_peer_partition(self):
        self.db.execute("INSERT INTO flights VALUES ('Rae', 'East', 205, true)")
        rows = self.query(
            "For each base, count pilots and sum their totals only for pilots above "
            "their base's average pilot total. Sort by base.",
            ["g1", "count(*)", "sum(m1)"],
            keys="2",
            g1=self.base,
            g2=self.pilot,
            part="g1",
            peer="m1 > avg(m1) OVER (PARTITION BY g1)",
        )
        self.assertEqual(rows, [("East", 1, 205), ("West", 1, 125)])

    def test_small_candidate_budget_preserves_second_inner_proposal(self):
        class Uncertain(Pick):
            def decide(self, state, tasks):
                votes = super().decide(state, tasks)
                for name, label in [("g1", '"flights"."base"'), ("out1", "max(m1)")]:
                    if name in votes:
                        vote = votes[name]
                        other = next(k for k, v in tasks[name][1].items() if v == label)
                        vote["probabilities"].update({vote["choice"]: 0.6, other: 0.4})
                return votes

        question = "Average of pilots' total flight minutes"
        rules = {
            "layout": "reduce",
            "keys": "1",
            "metrics": "1",
            "g1": self.pilot,
            "m1": self.minutes,
            "out1": "avg(m1)",
        }
        plans = candidates(
            Uncertain(rules),
            self.schema,
            "flights",
            [[]],
            self.fields,
            question,
            question,
            {"width": "1"},
            date.today(),
        )
        first = bind(self.schema, plans, max_plans=2)
        self.assertEqual(
            [self.db.execute(sql).fetchone() for sql in first],
            [(81.5,), (163.0,)],
        )
        rest = bind(self.schema, plans)
        self.assertEqual(
            [self.db.execute(sql).fetchone() for sql in rest],
            [(125,), (167,)],
        )

    def test_share_restarts_at_parent(self):
        rows = self.query(
            "Percent share of each pilot's minutes per base",
            ["g1", "g2", "100.0 * m1 / nullif(sum(m1) OVER (PARTITION BY g1), 0)"],
            layout="compare",
            keys="2",
            g1=self.base,
            g2=self.pilot,
            part="g1",
            s2="2asc",
        )
        self.assertEqual(
            rows,
            [
                ("East", "Kay", 11200 / 167),
                ("East", "Lee", 5500 / 167),
                ("West", "Al", 3400 / 159),
                ("West", "Jo", 12500 / 159),
            ],
        )

    def test_single_count_does_not_trigger_nested_work(self):
        self.assertFalse(
            list(
                candidates(
                    None,
                    self.schema,
                    "flights",
                    [[]],
                    self.fields,
                    "",
                    "List flight records",
                    {"width": "4"},
                    date.today(),
                )
            )
        )
