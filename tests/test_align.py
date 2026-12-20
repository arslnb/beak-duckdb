"""Offline independent water meter readings, targets and manual adjustments."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, InvalidPlan, Output, bind
from beak.general.align import Alignment, Branch, candidates
from beak.general.schema import Schema


class Select:
    def __init__(self, answers):
        self.answers = answers

    def decide(self, state, tasks):
        result = {}
        for key, (_, options) in tasks.items():
            value = self.answers.get(key, next(iter(options)))
            if value not in options:
                value = next((k for k, v in options.items() if v == value), None)
                if not value:
                    raise AssertionError((key, self.answers[key], options))
            result[key] = {"choice": value, "probabilities": {value: 1.0}}
        return result


class AlignmentTests(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE plots(id INTEGER PRIMARY KEY, district VARCHAR);
            INSERT INTO plots VALUES (1,'Oak'), (2,'Oak'), (3,'Elm');
            CREATE TABLE readings(plot INTEGER REFERENCES plots(id), recorded TIMESTAMP, litres INTEGER);
            INSERT INTO readings VALUES
                (1,'2022-01-01 10:30',10), (2,'2022-01-01 12:00',10),
                (2,'2022-02-14 18:00',8), (3,'2022-02-05 19:00',6),
                (3,'2023-02-03 08:00',999);
            CREATE TABLE periods(id INTEGER PRIMARY KEY, starts DATE);
            INSERT INTO periods VALUES (1,'2023-01-01'), (2,'2023-02-01'), (3,'2022-01-01');
            CREATE TABLE targets(zone VARCHAR, assigned INTEGER REFERENCES periods(id),
                published INTEGER REFERENCES periods(id), quota INTEGER);
            INSERT INTO targets VALUES
                ('Oak',1,3,12), ('Oak',1,3,18), ('Oak',2,3,0), ('Oak',3,1,999),
                ('Ash',1,3,19), (NULL,1,3,15);
            CREATE TABLE trims(area VARCHAR, month_no INTEGER, adjustment INTEGER);
            INSERT INTO trims VALUES ('Ash',1,7), ('Ash',1,6), ('Yew',2,-2), (NULL,1,3);
        """)
        self.schema = Schema.from_connection(self.con)
        self.fields = {
            f"{table}.{col}": Field(table, col, kind)
            for table, cols in self.schema.tables.items()
            for col, kind in cols.items()
        }
        self.settings = {
            "keys": "2",
            "n2": "1",
            "n3": "1",
            "role0": "targets.assigned = periods.id",
            "key0_0": "plots.district",
            "key0_1": "readings.recorded_month_num",
            "key1_0": "targets.zone",
            "key1_1": "periods.starts_month_num",
            "metric0_0": 'sum("readings"."litres")',
            "metric1_0": 'sum("targets"."quota")',
            "where0_readings.recorded": """("readings"."recorded" >= DATE '2022-01-01' AND "readings"."recorded" < DATE '2023-01-01')""",
            "where1_periods.starts": """("periods"."starts" >= DATE '2023-01-01' AND "periods"."starts" < DATE '2024-01-01')""",
            "s1": "1asc",
            "s2": "2asc",
        }

    def query(self, question, columns, zero=False, **choices):
        answers = self.settings | choices | {f"o{i}": c for i, c in enumerate(columns, 1)}
        options = candidates(
            Select(answers),
            self.schema,
            "readings",
            [],
            self.fields,
            question,
            question,
            {"width": str(len(columns)), "zero": zero},
            date(2024, 1, 1),
        )
        [sql] = bind(self.schema, options)
        self.assertNotIn('"targets"."published"', sql)
        cursor = self.con.execute(sql)
        self.assertEqual(len({d[0] for d in cursor.description}), len(columns))
        return cursor.fetchall()

    def test_full_join_propagates_keys_from_later_sources(self):
        rows = self.query(
            "Show 2022 reading totals, targets assigned for 2023 and all trims side by side "
            "for any district and month number in any source.",
            ["k0", "k1", "m0", "m1", "m2"],
            mode="full",
            n4="1",
            key2_0="trims.area",
            key2_1="trims.month_no",
            metric2_0='sum("trims"."adjustment")',
        )
        self.assertEqual(
            rows,
            [
                ("Ash", 1, None, 19, 13),
                ("Elm", 2, 6, None, None),
                ("Oak", 1, 20, 30, None),
                ("Oak", 2, 8, 0, None),
                ("Yew", 2, None, None, -2),
                (None, 1, None, 15, 3),
            ],
        )

    def test_intersection_with_multiple_aggregates_and_safe_division(self):
        rows = self.query(
            "Compare 2022 readings with targets assigned for 2023 for common districts and "
            "month numbers. Include reading sum, count, target total and reading to target ratio.",
            ["k0", "k1", "m0", "m1", "m2", "ratio0_2"],
            mode="inner",
            n2="2",
            metric0_1="count(*)",
        )
        self.assertEqual(rows, [("Oak", 1, 20, 2, 30, 2 / 3), ("Oak", 2, 8, 1, 0, None)])

    def test_fill_missing_after_grouping_then_sort_and_limit(self):
        rows = self.query(
            "Compare 2022 readings vs targets assigned for 2023 by district and month number. "
            "Use zero if missing. Show the two largest differences.",
            ["k0", "k1", "sub0_1"],
            zero=True,
            mode="full",
            s1="3desc",
            s2="1asc",
            limit="2",
        )
        self.assertEqual(rows, [("Oak", 2, 8), ("Elm", 2, 6)])

    def test_reject_cross_source_paths_and_incompatible_keys(self):
        def branch(table, key):
            return Branch(table, (), (Output(self.fields[key]),), (Output(None, "count"),))

        readings = branch("readings", "readings.plot")
        for targets in (branch("targets", "targets.zone"), branch("targets", "readings.plot")):
            with self.assertRaises(InvalidPlan):
                Alignment((readings, targets), "full", ("k0", "m0", "m1")).sql()

    def test_daily_summary_is_also_a_foreign_key_target(self):
        self.con.execute("""
            CREATE TABLE daily(day DATE PRIMARY KEY, budget INTEGER);
            INSERT INTO daily VALUES ('2024-07-01',18), ('2024-07-02',7);
            CREATE TABLE sessions(day DATE REFERENCES daily(day), used INTEGER);
            INSERT INTO sessions VALUES ('2024-07-01',5), ('2024-07-01',8);
        """)
        schema = Schema.from_connection(self.con)
        fields = {
            f"{table}.{col}": Field(table, col, kind)
            for table in ("daily", "sessions")
            for col, kind in schema.tables[table].items()
        }
        q = "Show daily budgets and total session usage side by side for every day."
        client = Select(
            {
                "mode": "full",
                "keys": "1",
                "n0": "1",
                "n1": "1",
                "key0_0": "daily.day",
                "key1_0": "sessions.day",
                "metric0_0": 'sum("daily"."budget")',
                "metric1_0": 'sum("sessions"."used")',
                "o1": "k0",
                "o2": "m0",
                "o3": "m1",
                "s1": "1asc",
            }
        )
        trees = schema.trees("sessions", {"daily", "sessions"})
        [sql] = bind(
            schema,
            candidates(
                client, schema, "sessions", trees, fields, q, q, {"width": "3"}, date.today()
            ),
        )
        self.assertEqual(
            self.con.execute(sql).fetchall(),
            [(date(2024, 7, 1), 18, 13), (date(2024, 7, 2), 7, None)],
        )

    def test_no_call_for_ordinary_query(self):
        q = "List district labels in ascending order."
        self.assertFalse(
            list(
                candidates(
                    None,
                    self.schema,
                    "readings",
                    [],
                    self.fields,
                    q,
                    q,
                    {"width": "1"},
                    date.today(),
                )
            )
        )


if __name__ == "__main__":
    unittest.main()
