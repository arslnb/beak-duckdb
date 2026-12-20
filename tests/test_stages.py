"""Executable, invented examples for composition and empty-catalog binding."""

import unittest
from datetime import date
from unittest.mock import patch

import duckdb

from beak.general import Schema, stages
from beak.general.algebra import bind


class Ballot:
    """Respond only with labels actually in the current bounded menu."""

    def __init__(self, *steps):
        self.steps = steps
        self.step = -1
        self.calls = 0

    def decide(self, state, tasks):
        self.calls += 1
        if "depth" in tasks:
            self.step = 0
        elif any(k in tasks for k in ("keys", "metrics", "main")):
            self.step += 1
        votes = {}
        for name, (_, labels) in tasks.items():
            pick = self.steps[self.step].get(name)
            if pick is None:
                pick = next((k for k in ("skip", "no", "stop") if k in labels), next(iter(labels)))
            if pick not in labels:
                pick = next((k for k, v in labels.items() if v == pick), None)
            if pick is None:
                raise AssertionError((self.step, name, self.steps[self.step][name], labels))
            votes[name] = {
                "choice": pick,
                "probabilities": {k: float(k == pick) for k in labels},
                "confidence": 1,
            }
        return votes


class GroupProgram(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE flights(pilot INTEGER, route INTEGER, hours INTEGER);
            INSERT INTO flights VALUES (1,1,3),(1,1,2),(1,2,7),(2,1,3),(2,1,1),(2,2,10);
        """)

    def plans(self, client, question):
        catalog = Schema.from_connection(self.con)
        stream = stages.candidates(
            client,
            catalog,
            set(catalog.tables),
            question,
            question,
            {"row_limit": None, "sorts": 1},
            date(2026, 4, 3),
        )
        return bind(catalog, stream)

    def test_aggregate_an_aggregate_then_compare_to_a_peer(self):
        client = Ballot(
            {"depth": "2", "role0": "group", "role1": "group", "source1": "prior0"},
            {
                "keys": "2",
                "metrics": "1",
                "out0": "flights.route",
                "out1": "flights.pilot",
                "out2": "flights.hours",
                "e2": 'sum("flights"."hours")',
            },
            {
                "keys": "1",
                "metrics": "1",
                "out0": "stage_1_flights.key_0_route",
                "out1": "stage_1_flights.sum_2_hours",
                "e1": 'avg("stage_1_flights"."sum_2_hours")',
            },
            {
                "width": "2",
                "main": "stage_1_flights",
                "t2": "inner",
                "joinstage_2_stage_1_flights_0": "stage_1_flights.key_0_route",
                "out0": "stage_1_flights.key_0_route",
                "out1": "stage_1_flights.key_1_pilot",
                "testc2": "yes",
                "pc2": '"stage_1_flights"."sum_2_hours" > "stage_2_stage_1_flights"."avg_1_sum_2_hours"',
                "s1": "1asc",
            },
        )
        batch = self.plans(
            client, "Pilots with total hours above the per-route average pilot total"
        )
        sql = next(iter(batch))
        self.assertEqual(self.con.execute(sql).fetchall(), [(1, 1), (2, 2)])
        self.assertEqual(len(batch[sql]["stages"]), 2)
        self.assertEqual(sql.count('FROM "flights"'), 1)

    def test_scalar_against_raw_events(self):
        client = Ballot(
            {"depth": "1", "role0": "scalar"},
            {"metrics": "1", "out0": "flights.hours", "e0": 'avg("flights"."hours")'},
            {
                "width": "1",
                "main": "flights",
                "t1": "scalar",
                "out0": "flights.hours",
                "testc2": "yes",
                "pc2": '"flights"."hours" > "stage_1_flights"."avg_0_hours"',
                "s1": "1asc",
            },
        )
        sql = next(iter(self.plans(client, "Hours above the average")))
        self.assertEqual(self.con.execute(sql).fetchall(), [(7,), (10,)])
        self.assertIn("CROSS JOIN", sql)

    def test_membership_does_not_multiply_the_outer_measure(self):
        client = Ballot(
            {"depth": "1", "role0": "group"},
            {
                "keys": "1",
                "metrics": "1",
                "out0": "flights.pilot",
                "out1": "flights.hours",
                "e1": 'sum("flights"."hours")',
                "h1": 'sum("flights"."hours") > 12',
            },
            {
                "main": "flights",
                "t1": "semi",
                "width": "1",
                "out0": "rows",
                "joinstage_1_flights_0": "flights.pilot",
            },
        )
        sql = next(
            iter(self.plans(client, "Count flights by pilots with more than 12 total hours"))
        )
        self.assertIn("SEMI JOIN", sql)
        self.assertEqual(self.con.execute(sql).fetchall(), [(3,)])

    def test_fail_closed_for_invalid_subqueries(self):
        ballot = Ballot({"depth": "1", "role0": "scalar"}, {"metrics": "1", "out0": "rows"})
        with patch.object(stages, "_relation", side_effect=ValueError("invalid")):
            self.assertFalse(self.plans(ballot, "Only items above average"))

    def test_abstention(self):
        client = Ballot({"depth": "0"})
        self.assertFalse(self.plans(client, "Total hours"))
        self.assertEqual(client.calls, 1)
