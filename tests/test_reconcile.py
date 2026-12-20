"""A second typed vote can repair a filter without executing the rejected SQL."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, Output, Plan, Test, bind
from beak.general.literals import Literal
from beak.general.reconcile import candidates
from beak.general.schema import Schema


class Votes:
    def __init__(self, **picks):
        self.picks = picks
        self.calls = []

    def decide(self, state, tasks):
        self.calls.append((state, tasks))
        response = {}
        for key, (_, options) in tasks.items():
            pick = self.picks[key]
            scores = pick if isinstance(pick, dict) else {pick: 1}
            assert set(scores) <= options.keys()
            response[key] = {
                "choice": max(scores, key=scores.get),
                "probabilities": {k: scores.get(k, 0) for k in options},
            }
        return response


class ReconcileTest(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE races(lane VARCHAR, start_day DATE, finish_day DATE, official BOOLEAN);
            INSERT INTO races VALUES
            ('North', '2028-12-31', '2029-01-01', TRUE),
            ('South', '2028-12-30', '2028-12-30', FALSE),
            ('East', '2029-01-01', '2029-01-03', FALSE)
        """)
        self.schema = Schema.from_connection(self.con).index_categories(self.con)
        self.fields = {
            k: Field("races", k, t, self.schema.terms.get(("races", k), ()))
            for k, t in self.schema.tables["races"].items()
        }
        self.group = Output(self.fields["lane"])
        self.count = Output(None, "count")

    def run_vote(self, plan, question, votes):
        results = bind(self.schema, candidates(votes, self.fields, question, question, plan))
        self.assertTrue(results)
        sql = next(iter(results))
        return sql, self.con.execute(sql).fetchall()

    def test_joint_vote_keeps_date_filter_and_repairs_comparison(self):
        period = Literal("2028", "period", "", date(2028, 1, 1), date(2029, 1, 1))
        test = Test(self.fields["start_day"], "eq", period)
        plan = Plan("races", (), (self.group, self.count), (test, test), order=((1, True),))
        votes = Votes(
            condition0="keep",
            date_left={"skip": 0.85, "finish_day": 0.15},
            date_right="start_day",
            date="gt1",
            s1="1asc",
        )
        sql, rows = self.run_vote(
            plan, "By lane, races starting in 2028 and finishing after the start day.", votes
        )
        self.assertEqual(rows, [("North", 1)])
        self.assertEqual(sql.count("2028-01-01"), 1)
        self.assertTrue(sql.endswith("1 ASC"))

    def test_only_named_terms_available_to_vote(self):
        plan = Plan("races", (), (self.count,))
        votes = Votes(condition0="keep")
        _, rows = self.run_vote(plan, "Number of events in North", votes)
        self.assertEqual(rows, [(1,)])
        self.assertNotIn("East", str(votes.calls))
        self.assertNotIn("South", str(votes.calls))

    def test_only_global_predicates_are_replaced(self):
        flag = Test(self.fields["official"], "eq", Literal("true", "bool", "true"), "metric2")
        plan = Plan("races", (), (self.count, self.count), (flag,))
        _, rows = self.run_vote(plan, "Count all and official East races", Votes(condition0="keep"))
        self.assertEqual(rows, [(1, 0)])

    def test_measure_only_numeric_condition(self):
        self.con.execute("ALTER TABLE races ADD COLUMN laps INTEGER DEFAULT 1900")
        self.con.execute("UPDATE races SET laps = 2100 WHERE lane = 'North'")
        fields = {"laps": Field("races", "laps", "INTEGER")}
        schema = Schema.from_connection(self.con)
        plan = Plan("races", (), (Output(fields["laps"], "avg"), self.count))
        votes = Votes(bound0="laps", bound0_scope="metric2")
        q = "Average laps and number of races exceeding 2024 laps"
        sql = next(iter(bind(schema, candidates(votes, fields, q, q, plan))))
        self.assertEqual(self.con.execute(sql).fetchone(), (5900 / 3, 1))
        self.assertIn('count(*) FILTER (WHERE "races"."laps" > 2024)', sql)

    def test_no_changes_yields_no_retry(self):
        plan = Plan("races", (), (self.count,))
        votes = Votes()
        self.assertFalse(list(candidates(votes, self.fields, "", "Total races", plan)))
        self.assertFalse(votes.calls)
