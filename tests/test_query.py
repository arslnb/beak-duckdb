"""Check generated SQL against small, isolated in-memory DuckDB databases."""

import unittest
from decimal import Decimal
from unittest.mock import patch

import duckdb

from beak.query import bounded_execute, mismatch, restrict, validate_sql


class QueryTests(unittest.TestCase):
    def setUp(self):
        self.con = self.enterContext(duckdb.connect())
        self.con.execute("""
            CREATE TABLE events (logged_on DATE, amount DECIMAL(10,2), sensor_id INTEGER);
            INSERT INTO events VALUES
                ('2026-01-01', 3.25, 1), ('2026-01-15', 2.50, 1), ('2026-02-01', 7.00, 2);
            CREATE TABLE sensors (sensor_id INTEGER, sensor VARCHAR);
            INSERT INTO sensors VALUES (1, 'A'), (2, 'B');
            CREATE TABLE other (x INTEGER)
        """)
        restrict(self.con)
        self.tables = {"events", "sensors"}

    def test_restricted_database_configuration(self):
        for key, value in (
            ("lock_configuration", True),
            ("enable_external_access", False),
            ("autoload_known_extensions", False),
            ("autoinstall_known_extensions", False),
        ):
            self.assertEqual(
                self.con.execute("SELECT current_setting(?)", [key]).fetchone(), (value,)
            )

    def test_valid_joins_with_ctes_windows_and_aggregates(self):
        # get_table_names in DuckDB 2.0.1 cannot bind USING on a valid SELECT.
        # Validation should accept both standard ways of writing the join.
        for join in ("USING (sensor_id)", "ON s.sensor_id = v.sensor_id"):
            sql = f"""
                WITH totals AS (
                    SELECT lower(v.sensor) AS sensor, sum(s.amount) AS total
                    FROM EVENTS s JOIN sensors v {join}
                    WHERE s.logged_on >= DATE '2026-01-01'
                    GROUP BY 1
                ), ranked AS (
                    SELECT *, rank() OVER (ORDER BY total DESC) AS priority FROM totals
                )
                SELECT sensor, total FROM RANKED ORDER BY priority;
            """
            with self.subTest(join=join):
                validate_sql(self.con, sql, self.tables)
                rows, columns = bounded_execute(self.con, sql)
                self.assertEqual(columns, ["sensor", "total"])
                self.assertEqual(rows, [("b", Decimal("7.00")), ("a", Decimal("5.75"))])

    def test_rejects_empty_multiple_and_non_report_statements(self):
        for sql in (
            None,
            "",
            "   ",
            "SELECT * FROM events" + " " * 60000,
            "SELECT 1",
            "SELECT * FROM events; SELECT * FROM sensors",
            "DELETE FROM events",
            "CREATE TABLE tmp AS SELECT * FROM events",
            "EXPLAIN SELECT * FROM events",
        ):
            with self.subTest(sql=str(sql)[:40]), self.assertRaises(ValueError):
                validate_sql(self.con, sql, self.tables)
        self.assertEqual(self.con.execute("SELECT count(*) FROM events").fetchone(), (3,))

    def test_rejects_unlisted_tables_and_out_of_scope_aliases(self):
        for sql in (
            "SELECT * FROM other",
            "SELECT * FROM main.events",
            "SELECT * FROM events WHERE sensor_id IN (SELECT x FROM other)",
            "WITH other AS (SELECT * FROM other) SELECT * FROM other, events",
            "SELECT * FROM (WITH other AS (SELECT * FROM events) SELECT * FROM other) s, other",
        ):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                validate_sql(self.con, sql, self.tables)

    def test_rejects_non_report_functions_and_table_operations(self):
        for sql in (
            "SELECT current_setting('threads') FROM events",
            "SELECT * FROM events, range(2)",
            "SELECT * FROM events PIVOT(sum(amount) FOR sensor_id IN (1, 2))",
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<3) SELECT * FROM n, events",
        ):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                validate_sql(self.con, sql, self.tables)

    def test_result_shape_limits_and_empty_rows(self):
        self.assertEqual(
            bounded_execute(self.con, "SELECT sensor FROM sensors WHERE false"), ([], ["sensor"])
        )
        sql = "SELECT sensor FROM sensors ORDER BY sensor"
        self.assertEqual(bounded_execute(self.con, sql, limit=2), ([("A",), ("B",)], ["sensor"]))
        with self.assertRaisesRegex(ValueError, "row"):
            bounded_execute(self.con, sql, limit=1)
        with self.assertRaisesRegex(ValueError, "column limit"):
            bounded_execute(self.con, "SELECT " + ",".join(["amount"] * 101) + " FROM events")

    def test_deadline_is_cleaned_up_even_when_execution_fails(self):
        with patch("beak.query.Timer") as timer:
            with self.assertRaises(duckdb.Error):
                bounded_execute(self.con, "SELECT missing_column FROM events", timeout=1.75)
            timer.assert_called_once()
            delay, callback = timer.call_args.args
            self.assertEqual(delay, 1.75)
            self.assertIs(callback.__self__, self.con)
            self.assertEqual(callback.__name__, "interrupt")
            timer.return_value.start.assert_called_once()
            timer.return_value.cancel.assert_called_once()
            timer.return_value.join.assert_called_once()
        self.assertEqual(
            bounded_execute(self.con, "SELECT count(*) AS n FROM events"), ([(3,)], ["n"])
        )


class MismatchTests(unittest.TestCase):
    def test_preserves_precision_order_and_duplicates(self):
        target = [(Decimal("1.00"), None), (Decimal("2.00"), None)]
        self.assertEqual(mismatch(target, target), "")
        self.assertIn("rows", mismatch(target + target, target))
        self.assertIn("columns", mismatch([(1,), (2,)], target))
        self.assertIn("Row 1, column 1", mismatch(target[::-1], target))
        self.assertIn("Row 2, column 1", mismatch(target[:1] * 2, target))
        self.assertTrue(mismatch([(Decimal("1.00000000001"),)], [(Decimal(1),)]))
        self.assertTrue(mismatch([(1,)], [(True,)]))
        self.assertEqual(mismatch([(0.1 + 0.2,)], [(Decimal("0.30"),)]), "")
        self.assertTrue(mismatch([(0.301,)], [(Decimal("0.30"),)]))
