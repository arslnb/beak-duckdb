"""Display rounding proposals use the catalog only, then run against synthetic data."""

import unittest

import duckdb

from beak.general.precision import alternatives
from beak.general.schema import Schema
from beak.query import validate_sql


class PrecisionTest(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect(config={"enable_external_access": False, "threads": 1})
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE observations (
                row_id DOUBLE, bucket DECIMAL(9,4), score DOUBLE,
                mass DOUBLE, passed BOOLEAN, event_time TIMESTAMP
            );
            INSERT INTO observations VALUES
                (1.111, 2.2222, 2.343, 3, true,  '2025-02-02 00:00:00'),
                (2.222, 2.2222, 2.344, 4, false, '2025-02-02 00:01:01'),
                (3.333, 2.2222, 2.330, 8, false, '2025-02-02 00:02:03'),
                (4.444, 3.3333, NULL,  9, true,  '2025-02-02 00:03:07');
        """)
        self.schema = Schema.from_connection(self.con)

    def run_first(self, sql, question):
        batch = {sql: {"strategy": "test"}}
        options = alternatives(self.schema, question, batch)
        self.assertTrue(options)
        self.assertEqual(batch, {sql: {"strategy": "test"}})
        proposal, detail = next(iter(options.items()))
        self.assertEqual(detail["strategy"], "test")
        self.assertEqual(
            len(self.con.execute("DESCRIBE " + sql).fetchall()),
            len(self.con.execute("DESCRIBE " + proposal).fetchall()),
        )
        validate_sql(self.con, proposal, {"observations"})
        self.proposal = proposal
        self.digits = detail["precision"]
        return self.con.execute(proposal).fetchall()

    def test_terminal_sort_uses_unrounded_values_and_retains_limit_and_nulls(self):
        sql = "SELECT row_id, score FROM observations\nORDER BY 2 DESC NULLS LAST, 1 ASC\nLIMIT 1"
        rows = self.run_first(sql, "Round each score to two decimal places.")
        self.assertEqual(rows, [(2.222, 2.34)])
        self.assertIn("ORDER BY result.c2 DESC NULLS LAST, result.c1 ASC", self.proposal)
        self.assertTrue(self.proposal.endswith("LIMIT 1"))
        self.assertEqual(self.digits, {2: 2})

    def test_aggregate_ratio_and_conditional_mean_with_different_precision(self):
        sql = """SELECT sum(score) AS total,
            avg(score) FILTER (WHERE passed) AS mean,
            sum(score) / nullif(sum(mass), 0) AS ratio, count(*)
            FROM observations"""
        rows = self.run_first(sql, "Round the mean to one decimal and ratio to 3 decimals.")
        self.assertEqual(self.digits, {2: 1, 3: 3})
        self.assertAlmostEqual(rows[0][0], 7.017)
        self.assertEqual(rows[0][1:], (2.3, 0.292, 4))

    def test_sequence_computation_does_not_round_input_or_window_sort(self):
        sql = """SELECT event_time,
            date_diff('second', lag(event_time) OVER (ORDER BY event_time), event_time) / 60.0 AS minutes
            FROM observations
            ORDER BY 1 ASC"""
        rows = self.run_first(sql, "Give elapsed minutes rounded to 2dp.")
        self.assertEqual([r[1] for r in rows], [None, 1.02, 1.03, 1.07])
        self.assertEqual(self.proposal.count("round("), 1)
        self.assertEqual(self.proposal.count("ORDER BY"), 2)

    def test_grouping_key_and_explicitly_excluded_total_are_unchanged(self):
        sql = """SELECT bucket, sum(score), avg(score), stddev_pop(score)
            FROM observations GROUP BY 1 ORDER BY 1"""
        rows = self.run_first(sql, "Round all metrics to two decimals except totals.")
        self.assertEqual(self.digits, {3: 2, 4: 2})
        self.assertEqual(str(rows[0][0]), "2.2222")
        self.assertAlmostEqual(rows[0][1], 7.017)
        self.assertEqual(rows[1][1:], (None, None, None))

    def test_named_measure_and_alias_preservation(self):
        sql = 'SELECT avg(score) AS "mean score", avg(mass) AS "mean mass" FROM observations'
        rows = self.run_first(sql, "Round the average score to the nearest integer.")
        self.assertEqual(self.digits, {1: 0})
        self.assertEqual(rows, [(2.0, 6.0)])
        self.assertEqual([col[0] for col in self.con.description], ["mean score", "mean mass"])

    def test_totals_can_be_targeted_explicitly(self):
        rows = self.run_first(
            "SELECT sum(score), avg(score) FROM observations",
            "Round the total to the nearest cent.",
        )
        self.assertEqual(self.digits, {1: 2})
        self.assertEqual(rows[0][0], 7.02)
        self.assertAlmostEqual(rows[0][1], 2.339)

    def test_both_requested_statistics_use_one_precision(self):
        rows = self.run_first(
            "SELECT sum(score), avg(score) FROM observations",
            "Show totals and averages both rounded to 2 decimals.",
        )
        self.assertEqual(rows, [(7.02, 2.34)])
        self.assertEqual(self.digits, {1: 2, 2: 2})

    def test_already_rounded_named_statistic_does_not_retarget_sibling(self):
        sql = "SELECT coalesce(round(avg(score), 2), 0), avg(mass) FROM observations"
        self.assertFalse(
            alternatives(self.schema, "Round the mean score to two decimals", {sql: {}})
        )

    def test_distinctness_is_decided_before_rounding(self):
        rows = self.run_first(
            "SELECT DISTINCT score FROM observations WHERE passed IS NOT NULL ORDER BY 1",
            "Round score to 2 decimals.",
        )
        self.assertEqual(rows, [(2.33,), (2.34,), (2.34,), (None,)])

    def test_preserves_the_inner_limit_and_outer_sort_of_a_nested_query(self):
        sql = """WITH sample_rows AS (
            SELECT row_id, score FROM observations ORDER BY 1 LIMIT 2
        )
        SELECT row_id, score FROM sample_rows ORDER BY 1 DESC LIMIT 1"""
        rows = self.run_first(sql, "Round the score to 2 decimal places.")
        self.assertEqual(rows, [(2.222, 2.34)])
        self.assertIn("ORDER BY 1 LIMIT 2", self.proposal)
        self.assertTrue(self.proposal.endswith("ORDER BY result.c1 DESC LIMIT 1"))

    def test_no_request_or_unusable_projection_produces_no_alternative(self):
        sql = "SELECT avg(score) FROM observations"
        for text in (
            "Show three scores",
            "Do not round to 2 decimals",
            "The label is '2 decimal places'",
            "round to 20 decimal places",
            "round to -2 decimals",
        ):
            with self.subTest(text=text):
                self.assertFalse(alternatives(self.schema, text, {sql: {}}))
        for bad in (
            "SELECT count(*), min(event_time) FROM observations",
            "SELECT round(avg(score), 2) FROM observations",
            "SELECT score FROM observations ORDER BY mass",
            "SELECT score FROM observations; SELECT 1",
            "SELECT score FROM absent",
        ):
            with self.subTest(sql=bad):
                self.assertFalse(alternatives(self.schema, "Round to 2 decimals", {bad: {}}))

    def test_generation_is_bounded(self):
        batch = {f"SELECT avg(score) AS m{i} FROM observations": {} for i in range(20)}
        self.assertEqual(len(alternatives(self.schema, "Round to 2 decimals", batch, limit=3)), 3)
