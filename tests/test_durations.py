"""Typed interval and grouping checks with synthetic timestamps only."""

import unittest
from datetime import date, datetime

import duckdb

from beak.general.algebra import Field, InvalidPlan, bind
from beak.general.durations import Elapsed, candidates
from beak.general.schema import Schema


class Votes:
    def __init__(self, picks):
        self.calls = 0
        self.picks = picks

    def decide(self, state, tasks):
        self.calls += 1
        result = {}
        for name, (_, options) in tasks.items():
            key = self.picks.get(name, next(iter(options)))
            if callable(key):
                key = next(k for k, v in options.items() if key(v))
            if key not in options:
                raise AssertionError((name, key, options))
            result[name] = {"choice": key, "probabilities": {k: float(k == key) for k in options}}
        return result


class Durations(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1, "enable_external_access": False})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE arrays(aid INTEGER PRIMARY KEY, region VARCHAR);
            CREATE TABLE pulses(array_key INTEGER REFERENCES arrays(aid), detector VARCHAR, seq INTEGER,
                onset TIMESTAMP, finished TIMESTAMP, duration_ms BIGINT, source VARCHAR);
            INSERT INTO arrays VALUES (1,'north'),(2,'south');
            INSERT INTO pulses VALUES
              (1,'A',1,'2025-01-06 00:00:59.750','2025-01-06 00:01:00.250',500,'local'),
              (1,'A',2,'2025-01-06 00:30:59.750','2025-01-06 00:32:29.750',90000,'local'),
              (1,'B',3,'2025-01-06 12:00:00','2025-01-06 12:00:30',30000,'local'),
              (1,'B',4,'2025-01-06 13:00:00',NULL,NULL,'local'),
              (2,'C',5,'2025-01-07 12:00:00','2025-01-07 12:03:00',180000,'distant'),
              (2,'D',6,'2025-01-07 15:00:00','2025-01-07 15:01:00',60000,'distant');
        """)
        self.schema = Schema.from_connection(self.db)
        self.fields = {
            c: Field(t, c, kind)
            for t, cols in self.schema.tables.items()
            for c, kind in cols.items()
        }
        self.pair = {"source": "pair", "start": "onset", "end": "finished", "unit": "minute"}

    def propose(self, text, width, picks, **shape):
        self.client = Votes(picks)
        trees = self.schema.trees("pulses", set(self.schema.tables))
        result = candidates(
            self.client,
            self.schema,
            "pulses",
            trees,
            self.fields,
            text,
            text,
            {"width": str(width), **shape},
            date(2025, 2, 1),
        )
        return bind(self.schema, result, row_limit=shape.get("row_limit"), nulls=shape.get("nulls"))

    def run_report(self, *args, **kwargs):
        bound = self.propose(*args, **kwargs)
        self.assertEqual(len(bound), 1)
        self.sql = next(iter(bound))
        return self.db.execute(self.sql).fetchall()

    def test_exact_fractional_time_by_weekday(self):
        rows = self.run_report(
            "Show weekday name of onset and average, minimum and median elapsed seconds. Sort by weekday.",
            4,
            self.pair
            | {
                "unit": "second",
                "out1": "key",
                "arg1": "onset",
                "grain1": "weekday",
                "out2": "avg",
                "out3": "min",
                "out4": "median",
                "s1": "1asc",
            },
        )
        self.assertEqual(rows, [("Monday", 120.5 / 3, 0.5, 30), ("Tuesday", 120, 60, 120)])
        self.assertIn("date_diff('microseconds'", self.sql)

    def test_whole_units_differ_from_crossed_clock_boundaries(self):
        for mode, expected in [("exact", 0.5 / 60), ("whole", 0), ("boundaries", 1)]:
            with self.subTest(mode=mode):
                result = self.run_report(
                    "Shortest duration in minutes for detector 'A'.",
                    1,
                    self.pair
                    | {
                        "mode": mode,
                        "out1": "min",
                        "where_detector": lambda s: "'A'" in s and " = " in s,
                    },
                )
                self.assertEqual(result, [(expected,)])

    def test_interval_predicate_plus_text(self):
        rows = self.run_report(
            "Count pulses lasting more than a minute from 'local'.",
            1,
            self.pair
            | {
                "unit": "second",
                "out1": "rows",
                "where_source": lambda s: "'local'" in s and " = " in s,
                "cutoff": lambda s: s.endswith("> 60"),
            },
        )
        self.assertEqual(rows, [(1,)])
        self.assertEqual(self.sql.count("WHERE "), 2)

    def test_between_shared_unit_cross_conversion(self):
        result = self.run_report(
            "How many durations are between 30 and 90 seconds?",
            1,
            self.pair | {"out1": "rows", "cutoff": lambda s: "0.5" in s and "1.5" in s},
        )
        self.assertEqual(result, [(3,)])

    def test_aggregate_after_individual_duration_filter_and_having(self):
        rows = self.run_report(
            "Per region show the median duration in minutes, limited to durations at least 30 seconds. "
            "Only show groups whose mean is over a minute. Sort by median descending.",
            2,
            self.pair
            | {
                "out1": "key",
                "arg1": "region",
                "out2": "median",
                "cutoff": lambda s: s.endswith(">= 0.5"),
                "having": lambda s: s.endswith("> 1"),
                "statistic": "avg",
                "s1": "2desc",
            },
            having="yes",
        )
        self.assertEqual(rows, [("south", 2)])
        self.assertIn("HAVING avg(", self.sql)
        self.assertIn("ORDER BY 2 DESC", self.sql)

    def test_spans_at_hidden_grain_filtered_before_summary(self):
        rows = self.run_report(
            "Per region average the elapsed hours between first and last onset per detector. "
            "Require at least two events per detector.",
            2,
            {
                "source": "span",
                "start": "onset",
                "end": "onset",
                "unit": "hour",
                "out1": "key",
                "arg1": "region",
                "out2": "avg",
                "entity": "detector",
                "repeat": "yes",
            },
        )
        self.assertEqual(rows, [("north", 0.75)])

    def test_first_last_observations_and_threshold(self):
        rows = self.run_report(
            "Show the detector, first and last onset and elapsed minutes. "
            "Keep spans at least an hour apart.",
            4,
            {
                "source": "span",
                "start": "onset",
                "end": "onset",
                "unit": "minute",
                "out1": "key",
                "arg1": "detector",
                "out2": "first",
                "arg2": "onset",
                "out3": "last",
                "arg3": "onset",
                "out4": "raw",
                "cutoff": lambda s: s.endswith(">= 60"),
            },
        )
        self.assertEqual(rows, [("B", datetime(2025, 1, 6, 12), datetime(2025, 1, 6, 13), 60)])

    def test_stored_milliseconds_in_seconds_by_hour_with_threshold(self):
        rows = self.run_report(
            "For durations within two minutes show hour of onset and total stored duration in seconds "
            "largest total first. Limit to 2 rows.",
            2,
            {
                "source": "stored",
                "unit": "second",
                "out1": "key",
                "arg1": "onset",
                "grain1": "hour",
                "out2": "sum",
                "cutoff": lambda s: s.endswith("<= 120"),
                "s1": "2desc",
            },
            row_limit=2,
        )
        self.assertEqual(rows, [(0, 90.5), (15, 60)])
        self.assertTrue(self.sql.endswith("ORDER BY 2 DESC\nLIMIT 2"))

    def test_gate_skips_simple_calendar_queries(self):
        for text in [
            "Count last month's events.",
            "Show pulses over the past 3 days.",
            "Report rows containing 'elapsed time'.",
        ]:
            self.assertFalse(self.propose(text, 1, {}))
            self.assertEqual(self.client.calls, 0)

    def test_count_and_average_thresholds_have_distinct_units(self):
        rows = self.run_report(
            "For regions with at least three observations and mean duration under one minute "
            "show region, number of observations, and minimum duration in seconds.",
            3,
            self.pair
            | {
                "unit": "second",
                "out1": "key",
                "arg1": "region",
                "out2": "rows",
                "out3": "min",
                "sample": lambda s: s.endswith(">= 3"),
                "having": lambda s: s.endswith("< 60"),
                "statistic": "avg",
            },
        )
        self.assertEqual(rows, [("north", 4, 0.5)])
        self.assertIn("HAVING count(*) >= 3 AND avg(", self.sql)

    def test_day_scale_gate_and_singleton_exclusion(self):
        rows = self.run_report(
            "How many detectors have at least two pulses and first and last onset within one day?",
            1,
            {
                "source": "span",
                "start": "onset",
                "end": "onset",
                "entity": "detector",
                "unit": "day",
                "out1": "rows",
                "sample": lambda s: s.endswith(">= 2"),
                "cutoff": lambda s: s.endswith("<= 1"),
            },
        )
        self.assertEqual(rows, [(2,)])

    def test_reject_ambiguous_unit_or_untyped_operands(self):
        for calculation in [
            Elapsed("stored", Field("a", "minutes", "INTEGER"), None, "second"),
            Elapsed("pair", self.fields["seq"], self.fields["finished"], "minute"),
            Elapsed("pair", self.fields["onset"], self.fields["onset"], "hour"),
            Elapsed("span", self.fields["onset"], self.fields["finished"], "day'; other"),
        ]:
            with self.assertRaises(InvalidPlan):
                calculation.expr()
