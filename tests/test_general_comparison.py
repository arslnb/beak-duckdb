"""Execute the two-period compiler against independent DuckDB tables."""

import unittest
from datetime import date

import duckdb

from beak.general import Schema, comparison
from beak.general.algebra import Field, bind


class Votes:
    def __init__(self, choices):
        self.choices = choices
        self.calls = 0

    def decide(self, state, tasks):
        self.calls += 1
        result = {}
        for key, (_, options) in tasks.items():
            pick = self.choices.get(key, next(iter(options)))
            if pick not in options:
                pick = next(k for k, label in options.items() if pick in label)
            result[key] = {"choice": pick, "probabilities": {k: float(k == pick) for k in options}}
        return result


class ComparisonTest(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE readings (observed DATE, site VARCHAR, magnitude INT, approved BOOLEAN);
            INSERT INTO readings VALUES ('2021-01-06','N',4,true),('2021-02-15','N',2,true),
                ('2021-05-31','N',9,true),('2021-02-15','N',21,false),('2021-06-01','N',23,true),
                ('2021-02-25','S',0,true),('2021-04-18','S',2,true),
                ('2021-05-01','W',6,true),('2021-01-20','E',7,true),
                ('2021-03-25','X',7,true);
        """)

    def execute(self, question, root="readings", branches=(), **votes):
        schema = Schema.from_connection(self.db)
        fields = {
            c: Field(t, c, kind)
            for t, cols in schema.tables.items()
            if t in (root, *branches)
            for c, kind in cols.items()
        }
        client = Votes(votes)
        plans = comparison.candidates(
            client,
            schema,
            root,
            schema.trees(root, set(branches)),
            fields,
            question,
            question,
            {},
            date(2026, 4, 1),
        )
        queries = bind(schema, plans)
        self.assertEqual(client.calls, 1)
        self.assertEqual(len(queries), 1)
        return self.db.execute(next(iter(queries))).fetchall()

    def test_month_ranges_and_guarded_percent(self):
        rows = self.execute(
            "Compare January through February 2021 versus April through May 2021 for approved readings by site, showing both sums, change and percent change, only sites active in both.",
            key="site",
            metric="magnitude",
            op="sum",
            layout="pair_both",
            membership="both",
            filter_approved="= TRUE",
        )
        self.assertEqual(rows, [("N", 6, 9, 3, 50.0), ("S", 0, 2, 2, None)])

    def test_one_only_and_counts(self):
        question = "Which sites are present in only one of January to February 2021 versus April to May 2021?"
        self.assertEqual(
            self.execute(question, key="site", layout="keys", membership="one"), [("E",), ("W",)]
        )
        self.assertEqual(
            self.execute(
                "How many sites in January to February 2021 but not April to May 2021?",
                key="site",
                layout="count",
                membership="first",
            ),
            [(1,)],
        )

    def test_calendar_years_and_grouped_join(self):
        self.db.execute("""
            CREATE TABLE parks (park_id INT PRIMARY KEY, district VARCHAR);
            CREATE TABLE totals (park INT REFERENCES parks(park_id), calendar_year INT, visitors INT);
            INSERT INTO parks VALUES (1,'B'),(2,'A'),(3,'C');
            INSERT INTO totals VALUES (1,2017,5),(2,2017,3),(3,2017,4),
                (1,2018,9),(2,2018,7),(3,2018,1);
        """)
        rows = self.execute(
            "List districts with increases in total visitors from 2017 to 2018, showing both totals and change sorted by change descending.",
            "totals",
            ("parks",),
            key="district",
            metric="visitors",
            op="sum",
            layout="pair_delta",
            trend="up",
            sort="d",
            direction="desc",
        )
        self.assertEqual(rows, [("A", 3, 7, 4), ("B", 5, 9, 4)])

    def test_no_extra_calls_for_other_questions(self):
        client = Votes({})
        for question in [
            "Count records from 2021 to 2022",
            "Top sites in May 2021",
            "Compare sites last month",
            "Compare 2020, 2021 and 2022",
        ]:
            plans = comparison.candidates(
                client, None, "readings", [[]], {}, question, question, {}, date(2026, 1, 1)
            )
            self.assertEqual(list(plans), [])
        self.assertEqual(client.calls, 0)

    def test_comparison_of_two_endpoints(self):
        for text in ["difference between 2021 and 2022", "compare 2021 to 2022"]:
            rows = self.execute(text, metric="rows", op="count", layout="delta")
            self.assertEqual(rows, [(-10,)])

    def test_shared_slice_repeated_years_and_filters(self):
        self.db.execute("""
            CREATE TABLE rentals (town VARCHAR, active BOOLEAN, kind VARCHAR, amount INTEGER, rented DATE);
            INSERT INTO rentals VALUES
                ('Red', true, 'May', 3, '2017-01-01'),
                ('Red', true, 'May', 8, '2018-06-30'),
                ('Red', true, 'May', 6, '2018-07-01'),
                ('Red', false, 'May', 7, '2017-04-01'),
                ('Red', true, 'July', 8, '2018-06-30'),
                ('Green', true, 'May', 6, '2018-03-01'),
                ('Green', false, 'May', 3, '2017-03-01');
        """)
        for slice_ in ("January through June", "first half", "January–June"):
            rows = self.execute(
                f'Compare 2017 and 2018, {slice_} of each year. Active rentals of kind "May" only. '
                "Show town, 2017 total, 2018 total, and change for towns with rentals in both years.",
                "rentals",
                key="town",
                metric="amount",
                op="sum",
                layout="pair_delta",
                membership="both",
                filter_active="= TRUE",
                filter_kind="lower('May')",
            )
            self.assertEqual(rows, [("Red", 3, 8, 5)])

    def test_monthly_columns_and_leap_year_boundaries(self):
        self.db.execute("""
            CREATE TABLE deliveries (delivery_year INT, delivery_month INT, boxes INT);
            INSERT INTO deliveries VALUES (2019,2,1),(2020,2,2),(2019,1,4),(2020,3,5);
        """)
        rows = self.execute(
            "Compare boxes delivered in February 2019 versus 2020",
            "deliveries",
            metric="boxes",
            op="sum",
            layout="pair",
        )
        self.assertEqual(rows, [(1, 2)])

    def test_explicit_distinct_ranges_override_repeated_year_labels(self):
        spans, _ = comparison._pair(
            "Compare May 2019 vs August 2020. Show 2019 total and 2020 total.", date(2027, 1, 1)
        )
        self.assertEqual(
            [(s.start, s.end) for s in spans],
            [(date(2019, 5, 1), date(2019, 6, 1)), (date(2020, 8, 1), date(2020, 9, 1))],
        )

    def test_comparison_repeated_endpoints_and_restricted_months(self):
        for scope in ("first two months", "months 1 through 2", "January and February"):
            with self.subTest(scope=scope):
                rows = self.execute(
                    f"Compare {scope} between 2020 and 2021. Show sums in 2020, 2021 and change (2021 minus 2020).",
                    metric="magnitude",
                    op="sum",
                    layout="pair_delta",
                    zero="yes",
                )
                self.assertEqual(rows, [(0, 34, 34)])

    def test_excludes_literal_month_names_from_recurring_calendar(self):
        question = 'Compare "March and May" item sales for 2021 vs 2022'
        self.assertEqual(comparison._recurring_months(question), (question, ()))
