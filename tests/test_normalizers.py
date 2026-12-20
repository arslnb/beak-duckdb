"""Run post-aggregate division proposals on an invented telemetry catalog."""

import unittest

import duckdb

from beak.general.normalizers import alternatives
from beak.general.schema import Schema
from beak.query import validate_sql


class NormalizerTests(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect(config={"threads": 1, "enable_external_access": False})
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE readings (zone VARCHAR, energy INTEGER, ticks INTEGER, valid BOOLEAN);
            INSERT INTO readings VALUES
                ('A', 12, 3, TRUE), ('A', 24, 4, FALSE), ('B', 9, 2, TRUE), ('C', NULL, 7, TRUE);
        """)
        self.schema = Schema.from_connection(self.con)

    def propose(self, sql, question):
        batch = {sql: {"strategy": "trial"}}
        [(proposal, detail)] = alternatives(self.schema, question, batch).items()
        self.assertEqual(batch, {sql: {"strategy": "trial"}})
        self.assertEqual(detail["strategy"], "trial")
        validate_sql(self.con, proposal, {"readings"})
        self.assertFalse(alternatives(self.schema, question, {proposal: detail}))
        self.division = detail["divide"]
        return self.con.execute(proposal).fetchall()

    def test_explicit_division_targets_only_the_requested_measure(self):
        query = """SELECT zone, sum(ticks), sum(energy) FILTER (WHERE valid) AS energy
            FROM readings GROUP BY 1 ORDER BY 3 DESC NULLS LAST LIMIT 2"""
        rows = self.propose(query, "Divide the total energy of valid readings by six days.")
        self.assertEqual(rows, [("A", 7, 2.0), ("B", 2, 1.5)])
        self.assertEqual(self.division, {"column": 3, "by": "6"})
        self.assertEqual(self.con.description[-1][0], "energy")

    def test_scope_is_the_final_statistic_not_the_inner_aggregate(self):
        query = """WITH daily AS (
                SELECT zone, sum(energy) AS value FROM readings GROUP BY zone
            ) SELECT sum(value) FROM daily WHERE value > (SELECT avg(value) FROM daily)"""
        rows = self.propose(query, "Show total energy divided by 2.5.")
        self.assertEqual(rows, [(14.4,)])

    def test_correlated_comparison_and_its_threshold_remain_intact(self):
        query = """SELECT sum(energy) FROM readings r
            WHERE ticks < 0.95 * (SELECT avg(ticks) FROM readings s WHERE r.zone=s.zone)"""
        self.assertEqual(self.propose(query, "Total energy / 8"), [(1.5,)])

    def test_distinct_count_and_null_input(self):
        query = "SELECT count(DISTINCT zone) FROM readings"
        self.assertEqual(self.propose(query, "Count of zones divided by two"), [(1.5,)])
        query = "SELECT sum(energy) FROM readings WHERE zone='C'"
        self.assertEqual(self.propose(query, "Divide the sum by twenty-five"), [(None,)])

    def test_skip_ambiguous_unsupported_and_nonconstant_cases(self):
        query = "SELECT sum(energy) FROM readings"
        for prompt in (
            "Total by zone over 6 days",
            "Group readings by 6 zones",
            "Divide the total by zero",
            "Divide the total by -3",
            "Don't divide the total by 4",
            "Total divided by 20% of ticks",
            "Total divided by 2 / 3",
            "Divide the total by 3 or 5",
            "Divide total energy by 2 and divide total ticks by 3",
            "Zone contains 'divide total by 3'",
            "Divide the total by the number of zones",
            "Average divided by 2",
        ):
            with self.subTest(prompt=prompt):
                self.assertFalse(alternatives(self.schema, prompt, {query: {}}))
        for query in (
            "SELECT sum(ticks), sum(energy) FROM readings",
            "SELECT sum(energy / 6) FROM readings",
            "SELECT energy FROM readings",
            "SELECT sum(energy) OVER () FROM readings",
            "SELECT sum(energy) AS total FROM readings HAVING total > 10",
            "SELECT sum(unavailable) FROM readings",
            "SELECT sum(energy) FROM readings; DROP TABLE readings",
        ):
            with self.subTest(query=query):
                self.assertFalse(alternatives(self.schema, "Divide the total by 6", {query: {}}))
