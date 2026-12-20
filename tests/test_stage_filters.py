"""Execute predicate choices with independent row and group boundaries."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, Output
from beak.general.report import periods
from beak.general.stage_filters import having, rows
from beak.query import validate_sql


class StageFilters(unittest.TestCase):
    height = Field("readings", "height", "DOUBLE")
    width = Field("readings", "width", "INTEGER")
    tag = Field("readings", "tag", "VARCHAR")
    count = Output(None, "count")

    def menu(self, field, question):
        return list(rows(field, periods(question, date(2025, 1, 1)), question.casefold()))

    def test_combined_row_and_group_conditions_execute_at_their_own_grains(self):
        text = (
            "Count readings per site for heights 2–4 or 8–12 and tags 'main', 'yard' or "
            "'New Site', keeping 7–14 inclusive."
        )
        [height] = self.menu(self.height, text)
        [category] = self.menu(self.tag, text)
        [post] = having(self.count, text.casefold())
        prior = Field("stage_1_readings", "count_1_rows", "BIGINT")
        [outer] = self.menu(prior, text)
        with duckdb.connect() as con:
            con.execute("""
                CREATE TABLE readings AS
                SELECT site, [2,4,8,12][1+i%4] AS height, ['main','YARD','new site'][1+i%3] AS tag
                FROM (VALUES (6), (7), (14), (15)) AS ids(site), range(site) r(i)
                UNION ALL VALUES (6, 5, 'main'), (6, 2, 'other'), (14, 13, 'main'), (14, 1, 'yard')
            """)
            base = f"""
                SELECT site, count(*) AS count_1_rows FROM readings
                WHERE {height} AND {category} GROUP BY site
            """
            for sql in (
                f"{base} HAVING {post} ORDER BY site",
                f"WITH stage_1_readings AS ({base}) SELECT * FROM stage_1_readings WHERE {outer} ORDER BY site",
            ):
                validate_sql(con, sql, {"readings"})
                self.assertEqual(con.execute(sql).fetchall(), [(7, 7), (14, 14)])

    def test_range_links_are_local_and_field_owned(self):
        for text in (
            "width 2-4 and heights 2-4 or 8-12",
            "heights between 2 and 4 or between 8 and 12",
            "heights from 2 to 4 or from 8 through 12",
        ):
            with self.subTest(text=text):
                [predicate] = self.menu(self.height, text)
                self.assertEqual(
                    predicate,
                    '("readings"."height" BETWEEN 2 AND 4 OR "readings"."height" BETWEEN 8 AND 12)',
                )
                self.assertFalse(self.menu(self.width, text))
                self.assertFalse(list(having(self.count, text)))
        [multi] = self.menu(self.height, "heights -4.5 to -1.5, 2–4 or 8–12")
        self.assertIn("BETWEEN -4.5 AND -1.5", multi)
        self.assertEqual(multi.count("BETWEEN"), 3)

    def test_no_spurious_ranges(self):
        for text in (
            "heights 2–4 or width 8–12",
            "heights 2–4 or 3–5",
            "heights 1–8 and 10–20",
            "heights 2–4 or 10–8",
            "heights 2–4 or 8–12 exclusive",
            "heights 1-2, 3-4, 5-6, 7-8, 9-10, 11-12 or 13-14",
            "heights '2–4 or 8–12'",
            "heights 5 and 9. keep 2023-10-01 through 2024-10-01",
            "heights 2–4 or 8–12 percent of the median",
        ):
            with self.subTest(text=text):
                self.assertFalse(self.menu(self.height, text))
                self.assertFalse(list(having(self.count, text)))

    def test_only_numeric_aggregates_get_group_thresholds(self):
        text = "keep groups with an average between 2.5 and 4.5 inclusive"
        [test] = having(Output(self.height, "avg"), text)
        self.assertEqual(test, 'avg("readings"."height") BETWEEN 2.5 AND 4.5')
        self.assertFalse(list(having(Output(self.tag, "min"), text)))
        self.assertFalse(list(having(Output(self.height), text)))
        [test] = having(Output(self.tag, "unique"), "sites with 7-14 different tags")
        self.assertIn('count(DISTINCT "readings"."tag") BETWEEN 7 AND 14', test)

    def test_literal_lists_are_exact_and_sql_quoted(self):
        [codes] = self.menu(self.tag, "Use bins A, B or C, keeping 10-20 only.")
        self.assertIn(" IN ('a', 'b', 'c')", codes)
        [labels] = self.menu(self.tag, """Tags "O'Reilly" or "Customs" """)
        self.assertIn(" IN ('o''reilly', 'customs')", labels)
        for text in (
            "show name, height or width",
            "tags starting with 'a' or 'b'",
            "tags excluding 'a' or 'b'",
            "tags 'a' and width 'b'",
        ):
            self.assertFalse(self.menu(self.tag, text))
