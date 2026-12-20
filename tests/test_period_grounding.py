"""Compile resolved date windows on integer calendar parts and direct lookup keys."""

import unittest
from dataclasses import replace
from datetime import date

import duckdb

from beak.general.algebra import Field, Output, Plan, Test, bind
from beak.general.calendar_keys import ground
from beak.general.literals import Literal
from beak.general.schema import Edge, Schema


class PeriodGroundingTests(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"enable_external_access": False, "threads": 1})
        self.addCleanup(self.db.close)
        self.db.execute("""
           CREATE TABLE calendar(id INTEGER PRIMARY KEY, booked_date DATE, booked_year INTEGER,
                                check_year INTEGER);
           CREATE TABLE history(slot INTEGER REFERENCES calendar(id), amount DOUBLE, note VARCHAR);
           INSERT INTO calendar VALUES (9,'2020-04-09',2020,2019), (1,'2021-04-09',2021,2020),
                                       (8,'2021-05-01',2021,2020), (5,'2022-05-01',2022,2021);
           INSERT INTO history VALUES (9,100,'first'),(1,7,'second'),(8,8,'third'),(5,11,'last');
        """)
        self.schema = Schema.from_connection(self.db)
        self.tree = (Edge("history", "calendar", (("slot", "id"),), 1.0),)
        self.year = Field("calendar", "booked_year", "INTEGER")
        self.key = Field("history", "slot", "INTEGER")
        self.april = Literal("April", "period", "", date(2021, 4, 1), date(2021, 5, 1))

    def plan(self, field, period=None, scope="where", combine="and"):
        return Plan(
            "history",
            self.tree,
            (Output(None, "count"),),
            (Test(field, "eq", period or self.april, scope),),
            combine=combine,
        )

    def check(self, plan, expected):
        resolved = ground(self.schema, plan)
        (sql,) = bind(self.schema, [(resolved, {})])
        self.assertEqual(self.db.execute(sql).fetchall(), [(expected,)], sql)
        return sql

    def test_annual_bounds_only_at_year_boundaries(self):
        def year(n):
            return date(n, 1, 1)

        for start, end, expected in [
            (2021, 2022, 2),
            (2020, 2022, 3),
            (2022, None, 1),
            (None, 2021, 1),
        ]:
            span = Literal("Years", "period", "", start and year(start), end and year(end))
            sql = self.check(self.plan(self.year, span), expected)
            self.assertIn('"booked_year"', sql)
            self.assertNotIn("DATE ", sql)
        # A range cannot become a disjunction of two half-open bounds.
        years = Literal("Years", "period", "", year(2020), year(2022))
        plan = self.plan(self.year, years, combine="or")
        self.assertIs(ground(self.schema, plan), plan)

    def test_partial_year_uses_date_of_same_role(self):
        sql = self.check(self.plan(self.year, scope="metric1"), 1)
        self.assertIn("FILTER (WHERE", sql)
        self.assertIn('"calendar"."booked_date"', sql)
        self.assertIn(" < DATE '2021-05-01'", sql)
        self.assertNotIn('"booked_year"', sql)

    def test_confirmed_key_follows_selected_calendar_in_either_direction(self):
        plan = self.plan(self.key)
        self.check(plan, 1)
        self.check(replace(plan, root="calendar", tree=(self.tree[0].reverse(),)), 1)
        self.assertEqual(plan.tests[0].field, self.key)

    def test_unrelated_or_unverified_roles_do_not_ground(self):
        for f in (
            Field("calendar", "check_year", "INTEGER"),
            Field("history", "note", "VARCHAR"),
            Field("history", "amount", "DOUBLE"),
        ):
            plan = self.plan(f)
            self.assertIs(ground(self.schema, plan), plan)
        plan = self.plan(self.key)
        for s, p in (
            (self.schema, replace(plan, tree=())),
            (replace(self.schema, unique_keys={}), plan),
        ):
            self.assertIs(ground(s, p), p)
        self.schema.tables["calendar"]["another"] = "DATE"
        self.assertIs(ground(self.schema, plan), plan)

    def test_no_guess_for_non_period_or_negated_filter(self):
        plan = self.plan(self.year)
        for t in (
            replace(plan.tests[0], op="ne"),
            replace(plan.tests[0], value=Literal("Year", "number", "2021")),
        ):
            other = replace(plan, tests=(t,))
            self.assertIs(ground(self.schema, other), other)
