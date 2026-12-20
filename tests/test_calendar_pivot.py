"""Calendar pivot order, missing values and population scope on synthetic records."""

import unittest
from datetime import date

import duckdb

from beak.general import Schema, calendar_pivot
from beak.general.algebra import Field, InvalidPlan, Output, Plan, Test, bind
from beak.general.literals import Literal

_YEAR = """("runs"."started" >= DATE '2031-01-01' AND "runs"."started" < DATE '2032-01-01')"""


class Picks:
    def __init__(self, choices):
        self.choices = choices

    def decide(self, state, tasks):
        result = {}
        for key, (_, options) in tasks.items():
            choice = self.choices.get(key, next(iter(options)))
            if choice not in options:
                choice = next(k for k, v in options.items() if v == choice)
            result[key] = {"choice": choice, "probabilities": {choice: 1.0}}
        return result


class CalendarColumns(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE studios (id INT PRIMARY KEY, name VARCHAR);
            INSERT INTO studios VALUES (1,'Sky'),(2,'Lake'),(3,'Field');
            CREATE TABLE runs (studio INT REFERENCES studios(id), started TIMESTAMP, minutes INT, accepted BOOLEAN);
            INSERT INTO runs VALUES
              (1,'2031-01-06 19:00',20,true),(1,'2031-01-13 10:00',40,true),
              (1,'2031-01-07 13:00',NULL,true),(1,'2031-01-12 10:00',70,true),
              (1,'2031-03-01 12:00',50,false),(2,'2031-05-18',10,true),
              (2,'2031-07-09',90,true),(1,'2030-01-07',200,true),(3,'2032-02-04',5,true)
        """)

    def run_pivot(self, q, root="runs", others=(), **choices):
        schema = Schema.from_connection(self.db)
        tables = {root, *others}
        fields = {c: Field(t, c, k) for t in tables for c, k in schema.tables[t].items()}
        plans = calendar_pivot.candidates(
            Picks({"scope": "selected", "arg": "minutes", "op": "sum"} | choices),
            schema,
            root,
            schema.trees(root, tables),
            fields,
            q,
            q,
            {"width": "2"},
            date(2041, 2, 1),
        )
        [sql] = bind(schema, plans)
        cursor = self.db.execute(sql)
        return [d[0] for d in cursor.description], cursor.fetchall()

    def test_repeated_native_metric_keeps_axis_order_dates_and_nulls(self):
        schema = Schema.from_connection(self.db)
        fields = {k: Field("runs", k, t) for k, t in schema.tables["runs"].items()}
        year = Literal("Year", "period", "", date(2031, 1, 1), date(2032, 1, 1))
        plan = Plan(
            "runs",
            (),
            (Output(fields["studio"]),) + (Output(None, "count"),) * 7,
            tests=(Test(fields["started"], "eq", year),),
            order=((1, True),),
        )
        q = "Give studio and seven counts for Sunday through Saturday. Leave missing days null."
        plans = calendar_pivot.repeated(fields, [(plan, {})], q)
        [sql] = bind(schema, plans)
        self.assertEqual(
            self.db.execute(sql).fetchall(),
            [(2, 1, None, None, 1, None, None, None), (1, 1, 2, 1, None, None, None, 1)],
        )

    def test_full_calendar_requires_a_single_consistent_measure(self):
        f = Field("runs", "started", "TIMESTAMP")
        count = Output(None, "count")
        q = "Four counts for Q1 through Q4."
        for text, outputs in [
            (q, (count,) * 3 + (Output(f, "min"),)),
            (q, (count,) * 5),
            ("Two counts for Q1 through Q2.", (count, count)),
        ]:
            raw = [(Plan("runs", (), outputs), {})]
            self.assertFalse(list(calendar_pivot.repeated({"f": f}, raw, text)))

    def test_weekdays_preserve_unmatched_groups_and_display_order(self):
        labels, rows = self.run_pivot(
            "Every studio's name and average minutes of accepted runs in 2031 as columns Monday through Sunday. Keep studios with no accepted runs.",
            root="studios",
            others=("runs",),
            scope="left",
            op="avg",
            keys="1",
            g0="name",
            where_started=_YEAR,
            where_accepted="w0",
            s1="1asc",
        )
        self.assertEqual(
            labels[1:],
            ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
        )
        self.assertEqual(
            rows,
            [
                ("Field", None, None, None, None, None, None, None),
                ("Lake", None, None, 90, None, None, None, 10),
                ("Sky", 30, None, None, None, None, None, 70),
            ],
        )

    def test_month_subset_order_and_zero_fill(self):
        labels, rows = self.run_pivot(
            "For each studio ID put May, January and March totals in separate columns for 2031. Zero for missing.",
            keys="1",
            g0="studio",
            where_started=_YEAR,
            missing="zero",
            s1="1asc",
        )
        self.assertEqual(labels[1:], ["May", "January", "March"])
        self.assertEqual(rows, [(1, 0, 130, 50), (2, 10, 0, 0)])

    def test_named_range_uses_the_entire_year_constraint(self):
        labels, rows = self.run_pivot(
            "Put totals from January through March 2031 side by side.",
            where_started=_YEAR,
        )
        self.assertEqual(labels, ["January", "February", "March"])
        self.assertEqual(rows, [(130, None, 50)])

    def test_named_axis_size_must_match_the_number_of_statistics(self):
        q = "Return three totals for January to March in 2031. Sort by all fields in order."
        labels, rows = self.run_pivot(q, where_started=_YEAR)
        self.assertEqual(labels, ["January", "February", "March"])
        self.assertEqual(rows, [(130, None, 50)])
        self.assertIsNone(calendar_pivot._axis(q.replace("three", "four")))

    def test_requested_null_counts_differ_from_observed_null_values(self):
        q = "For 2031 put counts of non-null minutes into columns Monday-Wednesday."
        for missing, last in [("null", None), ("natural", 0)]:
            labels, rows = self.run_pivot(
                q,
                where_started=_YEAR,
                where_studio="no",
                op="count",
                missing=missing,
                keys="1",
                g0="studio",
                s1="1asc",
            )
            self.assertEqual(labels[1:], ["Monday", "Tuesday", "Wednesday"])
            self.assertEqual(rows[0], (1, 2, 0, last))

    def test_quarter_columns_from_integral_month_and_year(self):
        self.db.execute("""
            CREATE TABLE shifts(log_year INT,log_month INT,staff VARCHAR);
            INSERT INTO shifts VALUES (2030,1,'R'),(2031,3,'A'),(2031,4,'X'),(2031,5,'X'),(2031,11,'Y')
        """)
        labels, rows = self.run_pivot(
            "Distinct staff as columns Q1 through Q4 for 2031.",
            root="shifts",
            event="log_month",
            where_log_year='"shifts"."log_year" = 2031',
            op="unique",
            arg="staff",
        )
        self.assertEqual(labels, ["Q1", "Q2", "Q3", "Q4"])
        self.assertEqual(rows, [(1, 1, 0, 1)])

    def test_textual_weekdays_across_a_week_boundary(self):
        self.db.execute("""
            CREATE TABLE rosters(day_of_week VARCHAR);
            INSERT INTO rosters VALUES ('Sat'),(' MONDAY '),('Sunday'),('satURDAY')
        """)
        labels, rows = self.run_pivot(
            "Pivot record counts Friday to Monday.", root="rosters", op="count", arg="rows"
        )
        self.assertEqual(labels, ["Friday", "Saturday", "Sunday", "Monday"])
        self.assertEqual(rows, [(0, 2, 1, 1)])

    def test_contiguous_and_explicit_calendar_order(self):
        for q, unit, ids in [
            (
                "Put each day of the week in a column, Sunday first.",
                "weekday",
                (7, 1, 2, 3, 4, 5, 6),
            ),
            ("Give first quarter to fourth quarter columns.", "quarter", (1, 2, 3, 4)),
            ("Show the last three months of 2031 as columns.", "month", (10, 11, 12)),
            ("Put Nov-Feb in columns.", "month", (11, 12, 1, 2)),
            ("Put Mon, Fri and Wed side by side.", "weekday", (1, 5, 3)),
            (
                "Give Monday - Sunday as columns for January through June 2030.",
                "weekday",
                (1, 2, 3, 4, 5, 6, 7),
            ),
        ]:
            self.assertEqual(calendar_pivot._axis(q)[:2], (unit, ids))

    def test_skip_other_layouts_and_reject_invalid_buckets(self):
        event = Field("runs", "started", "TIMESTAMP")
        for q in (
            "Total minutes by weekday.",
            "List January through May.",
            "Show two columns called 'June' and 'March'.",
            "Show counts by month.",
            "Show one row per month with columns for mean and sum.",
            "Show the last three months as columns.",
        ):
            self.assertFalse(
                list(
                    calendar_pivot.candidates(
                        None, None, "runs", [()], {"f": event}, q, q, {}, date.today()
                    )
                )
            )
        for axis, n in (("weekday", 8), ("month", 0), ("unknown", 1)):
            with self.assertRaises(InvalidPlan):
                calendar_pivot.Bucket(event, axis, n, Output(None, "count"), "zero").expr()
