"""Execute grouped time windows with multiple series and missing periods."""

import unittest
from dataclasses import replace
from datetime import date

import duckdb

from beak.general import Schema, timeseries
from beak.general.algebra import Field, InvalidPlan, Output, Plan, bind
from beak.general.report import Report
from beak.general.timeseries import Series


class Readings(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE pulses (room VARCHAR, channel VARCHAR, logged TIMESTAMP, amps INT, volts INT);
            INSERT INTO pulses VALUES
                ('A', 'x', '2028-01-13 19:00', 1, 4),
                ('A', 'x', '2028-01-13 21:00', 2, 3),
                ('A', 'x', '2028-03-01 22:00', 4, 2),
                ('A', 'x', '2028-04-01 09:00', 0, 3),
                ('A', 'x', '2028-05-01 11:00', 3, 2),
                ('A', 'x', '2029-01-01 00:00', 2, 3),
                ('A', 'y', '2028-05-02 05:00', 5, 4),
                ('B', 'x', '2028-03-02 06:00', 7, 2)
        """)
        self.schema = Schema.from_connection(self.db)
        self.fields = {k: Field("pulses", k, v) for k, v in self.schema.tables["pulses"].items()}
        f = self.fields
        self.outputs = (
            Output(f["logged"], calc="month"),
            Output(f["room"]),
            Output(f["channel"]),
            Output(None, "count"),
            Output(f["amps"], "sum", "mul", f["volts"]),
        )
        self.report = Report(Plan("pulses", (), self.outputs), (), False, (), False)

    def rows(self, *columns, **kwargs):
        series = Series(self.report, columns, **kwargs)
        self.assertIn(series.sql(), bind(self.schema, [(series, {})]))
        return self.db.execute(series.sql()).fetchall()

    def test_independent_series_and_annual_resets(self):
        rows = self.rows(
            "g2",
            "g3",
            "g1",
            "current1",
            "lag1",
            "delta1",
            "running1",
            "running2",
            reset="year",
            order=((1, False), (2, False), (3, False)),
        )
        self.assertEqual(
            rows,
            [
                ("A", "x", date(2028, 1, 1), 2, None, None, 2, 10),
                ("A", "x", date(2028, 3, 1), 1, 2, -1, 3, 18),
                ("A", "x", date(2028, 4, 1), 1, 1, 0, 4, 18),
                ("A", "x", date(2028, 5, 1), 1, 1, 0, 5, 24),
                ("A", "x", date(2029, 1, 1), 1, None, None, 1, 6),
                ("A", "y", date(2028, 5, 1), 1, None, None, 1, 20),
                ("B", "x", date(2028, 3, 1), 1, None, None, 1, 14),
            ],
        )

    def test_calendar_neighbors_and_zero_denominator(self):
        rows = self.rows(
            "g2",
            "g3",
            "g1",
            "lag2",
            "lead2",
            "percent2",
            "relative2",
            consecutive=True,
            order=((1, False), (2, False), (3, False)),
            limit=4,
        )
        self.assertEqual(
            [r[3:] for r in rows],
            [
                (None, None, None, None),
                (None, 0, None, None),
                (8, 6, -100, -1),
                (0, None, None, None),
            ],
        )

    def test_numeric_calendar_labels_still_use_real_chronology(self):
        rows = self.rows(
            "grain_year",
            "grain_number",
            "g2",
            "g3",
            "running1",
            order=((1, False), (2, False), (3, False), (4, False)),
        )
        self.assertEqual(rows[0], (2028, 1, "A", "x", 2))
        self.assertEqual(rows[-1], (2029, 1, "A", "x", 6))

    def test_no_partition(self):
        p = replace(self.report.plan, outputs=(self.outputs[0], self.outputs[3]))
        self.report = replace(self.report, plan=p)
        rows = self.rows("g1", "current1", "running1", "mean1", order=((1, True),), limit=1)
        self.assertEqual(rows, [(date(2029, 1, 1), 1, 8, 1.6)])

    def test_malformed_window_rejected(self):
        for outputs, reset in [
            (("g1", "oops"), "none"),
            (("g1", "current1"), "none"),
            (("lag2", "lag2"), "year"),
            (("g1", "running1"), "day"),
            (("g1", "lag2"), "year') --"),
        ]:
            with self.assertRaises(InvalidPlan):
                Series(self.report, outputs, reset).sql()

    def test_generation_with_filter_and_reversed_display(self):
        class Client:
            def decide(self, state, tasks):
                picks = {
                    "grain": "month",
                    "metrics": "1",
                    "reset": "year",
                    "by_room": "yes",
                    "op1": "sum",
                    "x1": "amps",
                    "calc1": "mul",
                    "arg1_0": "volts",
                    "out1": "g2",
                    "out2": "g1",
                    "out3": "current1",
                    "out4": "running1",
                    "gap": "observed",
                    "s1": "1asc",
                    "s2": "2desc",
                }
                answers = {}
                for k, (_, options) in tasks.items():
                    choice = picks.get(k, "no")
                    if k == "where_logged":
                        choice = next(
                            c for c, test in options.items() if test.endswith("< DATE '2028-05-01'")
                        )
                    assert choice in options
                    answers[k] = {
                        "choice": choice,
                        "probabilities": {c: float(c == choice) for c in options},
                    }
                return answers

        q = "Monthly sum of amps times volts and its running total by room, restarting each year. Before 2028-05-01. Latest first within room."
        candidates = timeseries.candidates(
            Client(), self.schema, "pulses", [()], self.fields, q, q, {"width": "4"}, date.today()
        )
        (sql,) = bind(self.schema, candidates)
        self.assertEqual(
            self.db.execute(sql).fetchall(),
            [
                ("A", date(2028, 4, 1), 0, 18),
                ("A", date(2028, 3, 1), 8, 18),
                ("A", date(2028, 1, 1), 10, 10),
                ("B", date(2028, 3, 1), 14, 14),
            ],
        )

    def test_skip_ordinary_monthly_report_without_calls(self):
        q = "Monthly totals by room"
        self.assertEqual(
            list(
                timeseries.candidates(
                    None,
                    self.schema,
                    "pulses",
                    [()],
                    self.fields,
                    q,
                    q,
                    {"width": "3"},
                    date.today(),
                )
            ),
            [],
        )
