"""Global result caps and within-partition cutoffs have independent scopes."""

from datetime import date
from unittest import TestCase

import duckdb

from beak.general.algebra import Field, Output, Plan, Window, bind
from beak.general.literals import filter_text, final_limit, ranking_limits
from beak.general.report import Report, periods
from beak.general.schema import Schema


class DisplayLimits(TestCase):
    def test_display_cues(self):
        self.assertEqual(final_limit("Show the first 2,500 results, breaking ties by ID."), 2500)
        self.assertEqual(final_limit("First 16 records."), 16)
        self.assertEqual(final_limit("Sort by X, up to 5 rows"), 5)
        self.assertEqual(final_limit("Sort by area, first 14."), 14)
        self.assertEqual(final_limit("List incidents. Limit to 5"), 5)
        for question in [
            "Allow at most 10.",
            "Find the first 3 months",
            "For each group, first 8",
            "List zones, at most 7",
            "Find the first 2 records per zone",
            "At most 4 rows in each hall",
            "For every key, show the first 7 rows",
            "First 5 rows including ties",
            'Count labels equal to "first 20 rows"',
            "Filter the first 5 months",
            "Require at most 2 records",
            "Limit results to 9999999 rows",
            "First 4 records, then show the first 2 results",
        ]:
            self.assertIsNone(final_limit(question), question)

    def test_display_instructions_are_not_filter_values(self):
        for suffix in ("Take 32", "Take 32 groups.", "Return the first 32 records"):
            question = "List 'first 5 records' with over 6 units. " + suffix
            self.assertEqual(final_limit(question), 32)
            items = periods(question, date(2026, 1, 1))
            self.assertEqual([x.value for x in items if x.kind == "number"], ["6"])
            self.assertIn("first 5 records", filter_text(question))
        repeated = "Return flights with 20 seats. Take 20."
        self.assertIn("20 seats", filter_text(repeated))
        for ordinary in ("Take 7 days", "At most 10 units", "Take 6 per student"):
            self.assertEqual(filter_text(ordinary), ordinary)

    def test_distinct_cardinalities(self):
        q = "Top 3 per class including ties. Return the first 20 results."
        self.assertEqual(final_limit(q), 20)
        self.assertEqual(ranking_limits(q, 20), {"n0": 3})
        q = "Highest grade per class with size 15. Keep ties. Show the first 20 rows."
        self.assertEqual(ranking_limits(q, final_limit(q)), {})

    def test_equal_aggregate_scores_use_the_declared_display_tie_breaker(self):
        with duckdb.connect(config={"threads": 4}) as con:
            con.execute("""
                CREATE TABLE runs AS FROM (VALUES
                    ('West', 'Z', 2), ('West','A', 1),('West','A', 1),
                    ('North','Y', 3), ('North','C', 3)
                ) AS t(region, team, points)
            """)
            region = Field("runs", "region", "VARCHAR")
            team = Field("runs", "team", "VARCHAR")
            points = Field("runs", "points", "INTEGER")
            for desc, expected in ((False, ["C", "A"]), (True, ["Y", "Z"])):
                plan = Plan(
                    "runs",
                    (),
                    (Output(region), Output(team), Output(points, "sum")),
                    order=((1, False), (3, True), (2, desc)),
                    window=Window("top", region, points, desc=True, aggregate="sum"),
                )
                sql = plan.sql()
                self.assertEqual(sql.count('sum("runs"."points")'), 2)
                self.assertEqual([r[1] for r in con.execute(sql).fetchall()], expected)
            keep = Window("top", region, points, desc=True, aggregate="sum", include_ties=True)
            self.assertNotIn("team", keep.sql([team.sql], ((1, False),)))

    def test_detail_ranking_retains_explicit_inner_order(self):
        name = Field("t", "label", "VARCHAR")
        site = Field("t", "site", "VARCHAR")
        value = Field("t", "x", "INTEGER")
        plan = Plan("t", (), (Output(name), Output(site)), order=((1, True),))
        report = Report(plan, (), False, (site, ((value, True), (name, False)), 1), False)
        line = next(x for x in report.sql().splitlines() if x.startswith("QUALIFY"))
        self.assertIn('"t"."x" DESC, "t"."label" ASC', line)
        self.assertEqual(line.count('"label"'), 1)

    def test_partition_ties_precede_terminal_limit(self):
        with duckdb.connect() as con:
            con.execute("""
                CREATE TABLE tries AS FROM (VALUES
                    ('a', 20),('a', 20),('a', 4),('b', 7),('b', 6),('c', 5)
                ) AS entries(lab, score)
            """)
            schema = Schema.from_connection(con)
            lab = Field("tries", "lab", "VARCHAR")
            score = Field("tries", "score", "INTEGER")
            plan = Plan(
                "tries",
                (),
                (Output(lab), Output(score)),
                order=((1, False),),
                limit=99,
                window=Window("top", lab, score, desc=True, n=1, include_ties=True),
            )
            sql = next(iter(bind(schema, [(plan, {})], row_limit=3)))
            self.assertEqual(sql.count("LIMIT"), 1)
            self.assertEqual(con.execute(sql).fetchall(), [("a", 20), ("a", 20), ("b", 7)])
