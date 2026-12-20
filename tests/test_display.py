"""Executable checks for explicit subtotal and final sorting instructions."""

import unittest

import duckdb

from beak.general import Planner, Schema
from beak.general.algebra import Field, Output, Plan, Window, bind
from beak.general.planner import _display
from tests.test_general_planner import Recorded


class Display(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE samples(region VARCHAR, station VARCHAR, water INTEGER);
            INSERT INTO samples VALUES ('R','A',7),('R','B',2),('T','B',3);
        """)
        self.schema = Schema.from_connection(self.con)

    def test_rollup_removes_rightmost_key_first_and_keeps_visible_order(self):
        client = Recorded(
            width="3",
            rollup="yes",
            out1="f0",
            op1="raw",
            out2="f1",
            op2="raw",
            out3="f2",
            op3="sum",
            confirm3="sum",
            calc3="plain",
            sorts="1",
            sort1="o3",
            dir1="asc",
        )
        q = "Sum water by region and station with subtotals from right to left. Order by sum then all grouping fields with nulls first."
        answer = Planner(self.schema, client=client).decide(q)
        self.assertIn("GROUP BY ROLLUP (1, 2)", answer["sql"])
        self.assertEqual(
            self.con.execute(answer["sql"]).fetchall(),
            [
                ("R", "B", 2),
                ("T", None, 3),
                ("T", "B", 3),
                ("R", "A", 7),
                ("R", None, 9),
                (None, None, 12),
            ],
        )
        reverse = Planner(self.schema, client=client).decide(
            q.replace("right to left", "left to right")
        )
        self.assertIn("GROUP BY ROLLUP (2, 1)", reverse["sql"])
        self.assertIn((None, "B", 5), self.con.execute(reverse["sql"]).fetchall())

    def test_display_null_rules_do_not_change_window_order(self):
        score = Field("samples", "water", "INTEGER")
        plan = Plan(
            "samples",
            (),
            (Output(score),),
            order=((1, True),),
            limit=2,
            window=Window("top", None, score),
        )
        (sql,) = bind(self.schema, [(plan, {})], nulls="first", row_limit=1)
        self.assertEqual(sql.count("NULLS FIRST"), 1)
        self.assertTrue(sql.endswith("ORDER BY 1 DESC NULLS FIRST\nLIMIT 1"))
        self.assertEqual(self.con.execute(sql).fetchall(), [(2,)])
        self.assertIsNone(_display("Filter labels containing 'nulls last'")["nulls"])
        self.assertIsNone(_display("Nulls first for cost, nulls last for names")["nulls"])

    def test_percentage_menu_includes_underlying_statistic_before_any_veto(self):
        client = Recorded(
            width="2",
            out1="f0",
            op1="raw",
            out2="f2",
            op2="sum",
            confirm2="sum",
            window="percent",
            warg="f2",
            wop="sum",
            wpart="all",
            wslot="2",
            verify="q2",
        )
        planner = Planner(self.schema, client=client, record_offers=True)
        answer = planner.decide(
            "Show region, total water and the total as percentage of all water."
        )
        self.assertEqual(len(planner.offers), 1)
        self.assertEqual(len(self.con.execute(answer["sql"]).description), 3)
