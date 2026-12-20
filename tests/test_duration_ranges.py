"""Synthetic unit conversions, evaluated on a local DuckDB only."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field
from beak.general.ranges import duration_constraints
from beak.general.report import constraints, periods
from beak.query import validate_sql


def _bounds(column, text, kind="DOUBLE"):
    return list(duration_constraints(Field("events", column, kind), text))


class DurationRangesTest(unittest.TestCase):
    def test_storage_units_numeric_and_spelled_magnitudes(self):
        cases = [
            ("duration_seconds", "longer than an hour", "> 3600"),
            ("elapsedMinutes", "no more than two days", "<= 2880"),
            ("latency_ms", "under 1.5 seconds", "< 1500"),
            ("wait_time_hours", "at least ninety minutes", ">= 1.5"),
            ("duration_days", "less than or equal to 12 hours", "<= 0.5"),
            ("delayMilliseconds", "greater than or equal to twenty-five seconds", ">= 25000"),
            ("runtime_sec", "half an hour or longer", ">= 1800"),
            ("responseTimeMS", "exactly a second", "= 1000"),
            ("elapsed_s", "at most 250ms", "<= 0.25"),
            ("processing_minutes", "≤1h 15min", "<= 75"),
            ("wait_seconds", "more than one hour and thirty minutes", "> 5400"),
            ("duration_hours", "under a second", "< (1 / 3600)"),
            ("latency_ms", "one minute or fewer", "<= 60000"),
            ("duration_seconds", ">= 2,024 milliseconds", ">= 2.024"),
        ]
        for column, text, expected in cases:
            with self.subTest(column=column, text=text):
                self.assertEqual(_bounds(column, text), [f'"events"."{column}" {expected}'])

    def test_shared_constraints_and_strict_boundaries(self):
        field = Field("events", "duration_seconds", "INTEGER")
        with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as con:
            con.execute("CREATE TABLE events(duration_seconds INTEGER)")
            con.execute("INSERT INTO events VALUES (3599), (3600), (3601), (5400), (NULL)")
            for text, expected in [
                ("over an hour", [3601, 5400]),
                ("at least an hour", [3600, 3601, 5400]),
                ("less than an hour", [3599]),
                ("at most an hour", [3599, 3600]),
                ("at least an hour but under 90 minutes", [3600, 3601]),
            ]:
                with self.subTest(text=text):
                    items = periods(text, date(2026, 1, 1))
                    options = list(constraints(field, items, text))
                    self.assertIn("3600", options[0])
                    check = next((t for t in options if " AND " in t), options[0])
                    sql = f"SELECT duration_seconds FROM events WHERE {check} ORDER BY 1"
                    validate_sql(con, sql, {"events"})
                    self.assertEqual([r[0] for r in con.execute(sql).fetchall()], expected)

    def test_reject_insufficient_or_incompatible_metadata(self):
        for name in (
            "duration",
            "unit",
            "timestamp_ms",
            "event_hour",
            "minutes_since_midnight",
            "created_day",
            "day_of_year",
            "duration_day_of_week",
            "wait_rate_per_hour",
            "response_timestamp_ms",
            "delay",
            "runtime_minutes_seconds",
            "length_meters",
        ):
            with self.subTest(name=name):
                self.assertFalse(_bounds(name, "over an hour"))
        for kind in ("VARCHAR", "DATE", "TIMESTAMP", "BOOLEAN"):
            self.assertFalse(_bounds("elapsed_seconds", "over an hour", kind))

    def test_calendar_windows_offsets_and_quoted_text_are_not_durations(self):
        for text in (
            "over the last 30 days",
            "in the past three hours",
            "over 3 days ago",
            "at least two days before 2025-03-01",
            "less than 3 hours after the visit",
            "more than one day from today",
            "over 3 days starting January 1",
            "before 2024-01-01",
            "over $3 per hour",
            "over 15% seconds",
            "labels containing 'over an hour'",
            "over three months",
            "under 5",
        ):
            with self.subTest(text=text):
                self.assertFalse(_bounds("duration_seconds", text))
