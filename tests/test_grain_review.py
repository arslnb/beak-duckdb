"""Exercise independent calendar choices and grouped display on synthetic observations."""

import unittest
from dataclasses import replace
from datetime import date

import duckdb

from beak.general.algebra import Field, Output, Plan, Test, bind
from beak.general.grain_review import refine, year_labels
from beak.general.literals import Literal
from beak.general.schema import Edge, Schema


class Clock:
    def __init__(self, owner="own", clock="observations.logged_at", confidence=0.95):
        self.owner, self.clock, self.confidence = owner, clock, confidence
        self.calls = []

    def decide(self, state, tasks):
        self.calls.append((state, tasks))
        key = next(k for k, v in tasks["period_clock"][1].items() if v == self.clock)
        return {
            "period_owner": {"choice": self.owner, "probabilities": {self.owner: 1.0}},
            "period_clock": {"choice": key, "probabilities": {key: self.confidence}},
        }


class GrainReviewTests(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect(config={"threads": 1, "enable_external_access": False})
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE observations (
                sample INTEGER, station INTEGER, logged_at DATE, checked_at DATE, volume INTEGER,
                sky VARCHAR
            );
            CREATE TABLE stations (station INTEGER, installed_at DATE);
            INSERT INTO stations VALUES (1,'2018-01-01'),(2,'2023-01-05');
            INSERT INTO observations VALUES
                (1,1,'2022-01-05','2022-02-02',1,'blue'),
                (2,1,'2023-01-10','2023-01-12',5,'gray'),
                (3,2,'2023-02-12','2023-03-01',7,'gray'),
                (4,1,'2023-02-14','2023-03-02',2,'amber');
        """)
        self.schema = Schema.from_connection(self.con)
        self.link = Edge("observations", "stations", (("station", "station"),), 1.0)
        self.clock = Field("observations", "logged_at", "DATE")
        self.joined = Field("stations", "installed_at", "DATE")
        self.sky = Field("observations", "sky", "VARCHAR")
        self.volume = Field("observations", "volume", "INTEGER")
        self.span = Literal("2023", "period", "", date(2023, 1, 1), date(2024, 1, 1))

    def review(self, question, *plans, client=None, sorts="0"):
        batch = bind(self.schema, [(p, (p, {"seed": 1})) for p in plans])
        self.assertEqual(len(batch), len(plans))
        return refine(client, self.schema, question, question, {"sorts": sorts}, batch)

    def test_months_keep_year_boundaries_and_counts_use_chronology(self):
        plan = Plan(
            "observations",
            (),
            (Output(self.clock, calc="month_num"), Output(None, "count")),
            order=((2, True), (1, False)),
        )
        [(sql, (_, detail))] = self.review("Count observations by month", plan).items()
        self.assertEqual(detail["seed"], 1)
        self.assertEqual(detail["calendar_bucket"], "month")
        self.assertEqual(
            self.con.execute(sql).fetchall(),
            [(date(2022, 1, 1), 1), (date(2023, 1, 1), 1), (date(2023, 2, 1), 2)],
        )
        for request in (
            "Count observations by month of year",
            "Count by month number",
            "Group by fiscal month",
            "Count observations by month across years",
        ):
            with self.subTest(request=request):
                self.assertIn(plan.sql(), self.review(request, plan))

    def test_year_bucket_and_explicit_label_are_distinct(self):
        plan = Plan(
            "observations",
            (),
            (Output(self.clock, calc="year_num"), Output(self.volume, "min")),
            order=((1, False),),
        )
        [sql] = self.review("Smallest volume each year", plan)
        self.assertEqual(
            self.con.execute(sql).fetchall(), [(date(2022, 1, 1), 1), (date(2023, 1, 1), 2)]
        )
        question = "For each year, return the year and smallest volume."
        self.assertIn(plan.sql(), self.review(question, plan))
        batch = {sql: {}}
        year_labels(self.schema, question, batch)
        [numeric] = batch
        self.assertEqual(self.con.execute(numeric).fetchall(), [(2022, 1), (2023, 2)])

    def test_numeric_label_does_not_change_window_stage(self):
        sql = """SELECT CAST(date_trunc('year', logged_at) AS DATE) AS cohort, count(*)
        FROM (
            SELECT *, row_number() OVER (PARTITION BY sky ORDER BY logged_at) AS pos
            FROM observations
        ) AS ranked WHERE pos=1 GROUP BY 1 ORDER BY 1"""
        batch = {sql: {"seed": "derived"}}
        year_labels(self.schema, "Show yearly counts.", batch)
        self.assertIn(sql, batch)
        year_labels(self.schema, "For each initial observation show the year and count.", batch)
        [(query, meta)] = batch.items()
        self.assertEqual(self.con.execute(query).fetchall(), [(2022, 1), (2023, 2)])
        self.assertEqual(self.con.description[0][0], "cohort")
        self.assertEqual(meta, {"seed": "derived", "year_label": "number"})

    def test_unranked_grouped_report_uses_metric_then_key(self):
        plan = Plan(
            "observations", (), (Output(self.sky), Output(self.volume, "min")), order=((1, False),)
        )
        [sql] = self.review("Find the minimum volume for each sky", plan)
        self.assertEqual(self.con.execute(sql).fetchall(), [("gray", 5), ("amber", 2), ("blue", 1)])
        ordered = self.review("Minimum volume by sky alphabetically", plan)
        self.assertIn(plan.sql(), ordered)
        self.assertIn(plan.sql(), self.review("Minimum by sky", plan, sorts="1"))
        ranked = replace(plan, limit=2)
        self.assertIn(ranked.sql(), self.review("Minimum volume by sky", ranked))

    def test_select_one_clock_only_with_independent_support(self):
        def report(group, date):
            return Plan(
                "observations",
                (self.link,),
                (Output(group, calc="month"), Output(self.volume, "avg")),
                (Test(date, "eq", self.span),),
                order=((1, False),),
            )

        plans = [
            report(self.clock, self.clock),
            report(self.joined, self.joined),
            report(self.joined, self.clock),
        ]
        question = "Give monthly average volume per observation in 2023"
        client = Clock()
        [sql] = self.review(question, *plans, client=client)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(
            self.con.execute(sql).fetchall(), [(date(2023, 1, 1), 5.0), (date(2023, 2, 1), 4.5)]
        )
        for reviewer in (
            Clock(owner="other"),
            Clock(owner="unsure"),
            Clock(confidence=0.55),
            Clock(clock="stations.installed_at"),
            Clock(clock="observations.checked_at"),
        ):
            with self.subTest(reviewer=reviewer):
                self.assertEqual(len(self.review(question, *plans, client=reviewer)), 3)
        self.assertEqual(len(self.review(question, plans[1])), 1)

    def test_separate_date_roles_and_conditional_aggregates_are_preserved(self):
        plan = Plan(
            "observations",
            (self.link,),
            (Output(self.sky), Output(self.volume, "sum")),
            (Test(self.clock, "eq", self.span), Test(self.joined, "eq", self.span)),
            order=((2, True), (1, False)),
        )
        self.assertIn(plan.sql(), self.review("Total by sky during two intervals", plan))
        conditional = replace(plan, tests=(Test(self.clock, "eq", self.span, scope="metric2"),))
        self.assertIn(
            conditional.sql(), self.review("Total by sky when logged in 2023", conditional)
        )
