"""Check independent range choices on timestamps and split calendar dimensions."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field
from beak.general.ranges import composite_constraints, extra_constraints
from beak.general.report import periods
from beak.query import validate_sql


class RangesTest(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE samples AS
            SELECT n, stamp, quality, weight, year(stamp)::INT AS sample_year,
                month(stamp)::TINYINT AS sample_month, day(stamp)::INT AS sample_day,
                quarter(stamp)::INT AS sample_quarter,
                strftime(stamp,'%Y%m%d')::INT AS sample_yyyymmdd
            FROM (VALUES
                (1, TIMESTAMP '2019-12-31 23:59:59',0.01,3),
                (2, TIMESTAMP '2020-02-28 00:00:00',0.03,5),
                (3, TIMESTAMP '2020-02-29 23:59:59',0.08,8),
                (4, TIMESTAMP '2020-03-01 00:00:00',0.09,12),
                (5, TIMESTAMP '2020-04-01 15:30:00',0.15,4),
                (6, TIMESTAMP '2021-03-01 12:10:00',0.04,9),
                (7, TIMESTAMP '2022-01-12 10:00:00',0.14,2)
            ) AS inputs(n,stamp,quality,weight)
        """)
        self.fields = {
            name: Field("samples", name, kind)
            for name, kind, *_ in self.db.execute("DESCRIBE samples").fetchall()
        }

    def choices(self, text, column="stamp", *, components=False):
        items = periods(text, date(2025, 7, 1))
        if components:
            return composite_constraints(self.fields, items, text).get("sample_year", [])
        return list(extra_constraints(self.fields[column], items, text))

    def matched(self, expr):
        sql = f"SELECT n FROM samples WHERE {expr} ORDER BY n"
        validate_sql(self.db, sql, {"samples"})
        return [n for (n,) in self.db.execute(sql).fetchall()]

    def test_mixed_inclusive_bounds_do_not_cross_subjects(self):
        text = "quality from 3 to 8 percent and weight above 5 but at most 9"
        self.assertEqual(self.matched(self.choices(text, "quality")[0]), [2, 3, 6])
        self.assertEqual(self.matched(self.choices(text, "weight")[0]), [3, 6])
        self.assertEqual(self.choices("total weight where quality between 3% and 8%", "weight"), [])
        self.assertEqual(self.choices("top 5 samples in 2020 and 2022 by weight", "weight"), [])

    def test_inflected_measures_and_abbreviated_keys_remain_separate(self):
        from dataclasses import replace

        text = "assets weighing 3–8 from distributors 2, 4 or 6"
        fields = [
            replace(self.fields["weight"], column=name)
            for name in ("asset_id", "weigh", "distrib_id")
        ]
        choices = [list(extra_constraints(f, [], text)) for f in fields]
        self.assertEqual(
            choices,
            [
                [],
                ['"samples"."weigh" BETWEEN 3 AND 8'],
                ['"samples"."distrib_id" IN (2, 4, 6)'],
            ],
        )
        priced = replace(self.fields["weight"], column="price")
        self.assertEqual(
            list(extra_constraints(priced, [], "assets priced 3.5–8")),
            ['"samples"."price" BETWEEN 3.5 AND 8'],
        )
        self.assertFalse(list(extra_constraints(priced, [], 'named "priced 3.5–8"')))

    def test_numeric_lists_and_negative_cutoffs(self):
        for text, expected in [
            ("weight in (3, 8, 12)", [1, 3, 4]),
            ("weight not in 2, 5 or 8", [1, 4, 5, 6]),
            ("weight between -1.5 and 4", [1, 5, 7]),
            ("weight 4-5", [2, 5]),
            ("weight >= 5 and < 9", [2, 3]),
        ]:
            self.assertEqual(self.matched(self.choices(text, "weight")[0]), expected)

    def test_explicit_day_windows_are_half_open_and_leap_safe(self):
        for text, expected in [
            ("two days starting on 2020-02-28", [2, 3]),
            ("2-day window after 2020-02-28", [3, 4]),
            ("two days before march 1, 2020", [2, 3]),
            ("2 days ending on 2020-03-01", [3, 4]),
            ("from 2020-02-28 for 3 days", [2, 3, 4]),
        ]:
            for key, components in (
                ("stamp", False),
                ("sample_yyyymmdd", False),
                ("sample_year", True),
            ):
                with self.subTest(text=text, key=key):
                    conditions = self.choices(text, key, components=components)
                    self.assertEqual(self.matched(conditions[0]), expected)

    def test_recurring_months_years_and_quarters(self):
        for text, expected in [
            ("the first two months in 2020 and 2022", [2, 3, 7]),
            ("from march through april of each year between 2020 and 2022", [4, 5, 6]),
            ("first quarter of 2020", [2, 3, 4]),
            ("q1 and q4 of 2020", [2, 3, 4]),
            ("quarter 2 of 2020", [5]),
            ("months 2 through 3 of 2020", [2, 3, 4]),
        ]:
            with self.subTest(text=text):
                self.assertEqual(self.matched(self.choices(text)[0]), expected)
                for choice in self.choices(text, components=True):
                    self.assertEqual(self.matched(choice), expected)

    def test_abbreviated_calendar_components_preserve_reporting_periods(self):
        self.db.execute("""
            CREATE TABLE cycle AS SELECT n, sample_year AS audit_year,
                sample_month AS audit_moy, sample_day AS audit_dom,
                1 + sample_quarter % 4 AS audit_qoy FROM samples
        """)
        fields = {
            c: Field("cycle", c, kind)
            for c, kind, *_ in self.db.execute("DESCRIBE cycle").fetchall()
        }
        for text, expected in [("q2 2020", [2, 3, 4]), ("2020-02-29", [3])]:
            options = composite_constraints(fields, periods(text, date.today()), text)
            [predicate] = options["audit_year"]
            rows = self.db.execute("SELECT n FROM cycle WHERE " + predicate + " ORDER BY n")
            self.assertEqual([r[0] for r in rows.fetchall()], expected)
        text = "2020-02-29"
        for name in ("audit_doy", "audit_day_of_year", "other_dom"):
            wrong = fields | {"audit_dom": Field("cycle", name, "INT")}
            self.assertEqual(composite_constraints(wrong, periods(text, date.today()), text), {})
        aliases = fields | {"alt": Field("cycle", "audit_day_of_month", "INT")}
        self.assertEqual(composite_constraints(aliases, periods(text, date.today()), text), {})

    def test_split_components_respect_date_grain_and_table(self):
        for text, expected in [
            ("2020-02", [2, 3]),
            ("from december 2019 through march 2020", [1, 2, 3, 4]),
            ("2020-02-29", [3]),
        ]:
            self.assertEqual(self.matched(self.choices(text, components=True)[0]), expected)
        text = "may 2020"
        items = periods(text, date.today())
        fields = {
            "y": self.fields["sample_year"],
            "m": Field("samples", "other_month", "INT"),
            "n": Field("orders", "sample_month", "INT"),
        }
        self.assertEqual(composite_constraints(fields, items, text), {})
        fields["m"] = self.fields["sample_month"]
        self.assertEqual(set(composite_constraints(fields, items, text)), {"y"})
        self.assertEqual(
            composite_constraints(fields, periods("2020-02-29", date.today()), "2020-02-29"), {}
        )

    def test_literal_and_timestamp_safety(self):
        self.assertEqual(self.choices("weight in '2, 5, 6'", "weight"), [])
        self.assertEqual(self.choices("weight between 1 and " + "7" * 50, "weight"), [])
        self.assertEqual(self.choices("4 days after 9999-12-30"), [])
        self.assertEqual(self.matched(self.choices("on 2020-02-29 or 2022-01-12")[0]), [3, 7])
        self.assertEqual(self.choices("readings in march"), [])
