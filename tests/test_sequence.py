"""Execution checks for bounded, scoped event sequences."""

import unittest
from dataclasses import replace
from datetime import date

import duckdb

from beak.general import Schema, sequence
from beak.general.algebra import Field, InvalidPlan, Plan, bind
from beak.general.algebra import Test as Condition
from beak.general.literals import Literal
from beak.general.sequence import Column, Sequence


class EventTest(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE devices (device INT PRIMARY KEY, zone VARCHAR);
            INSERT INTO devices VALUES (6, 'north'), (7, 'north'), (8, 'west');
            CREATE TABLE logs (
                sensor INT REFERENCES devices(device), record_id INT, observed TIMESTAMP,
                finished TIMESTAMP, state VARCHAR, reading INT
            );
            INSERT INTO logs VALUES
                (6, 1, '2023-02-05 23:59:59.5', '2023-02-06 00:00:01', 'idle', 14),
                (6, 3, '2023-02-06 00:01:30', '2023-02-06 00:02:00', 'idle', 21),
                (6, 2, '2023-02-06 00:01:30', '2023-02-06 00:01:30', 'active', 30),
                (7, 4, '2023-03-01 12:00:00', '2023-03-01 13:30:00', 'idle', 40),
                (8, 5, '2023-04-11 05:00:00', '2023-04-11 07:00:00', 'idle', 9),
                (8, 6, '2023-04-12 05:00:00', '2023-04-12 16:00:00', 'active', NULL);
        """)
        self.schema = Schema.from_connection(self.db)
        self.fields = {
            col: Field(t, col, kind)
            for t, cols in self.schema.tables.items()
            for col, kind in cols.items()
        }
        f = self.fields
        self.base = Sequence(
            Plan("logs", (), ()), (), f["observed"], entity=f["sensor"], tie=f["record_id"]
        )
        self.key = Column("current", f["record_id"])
        self.sensor = Column("current", f["sensor"])
        self.reading = Column("current", f["reading"])
        self.next_reading = Column("peer", f["reading"])
        self.change = Column("delta", f["reading"])
        self.elapsed = Column("elapsed")

    def execute(self, *cols, **kwargs):
        candidate = replace(self.base, columns=cols, **kwargs)
        sql = candidate.sql()
        self.assertIn(sql, bind(self.schema, [(candidate, {})]))
        return self.db.execute(sql).fetchall()

    def state(self, value):
        return Condition(self.fields["state"], "eq", Literal(value, "text", value)).sql()

    def test_lead_uses_tie_key_and_checks_presence_independently_of_values(self):
        rows = self.execute(
            self.key, self.next_reading, self.elapsed, presence="paired", unit="second"
        )
        self.assertEqual(rows, [(1, 30, 90.5), (2, 21, 0), (5, None, 86400)])
        self.assertEqual(self.execute(self.key, presence="missing"), [(3,), (4,), (6,)])

    def test_lag_change_and_unmatched_anchors(self):
        rows = self.execute(self.key, self.change, peer="previous")
        self.assertEqual(rows, [(1, None), (2, 16), (3, -9), (4, None), (5, None), (6, None)])

    def test_first_and_last_are_not_extrema(self):
        rows = self.execute(
            self.sensor, self.reading, self.next_reading, self.change, position="first", peer="last"
        )
        self.assertEqual(rows, [(6, 14, 21, 7), (7, 40, 40, 0), (8, 9, None, None)])
        reverse = self.execute(
            self.sensor, self.change, position="last", peer="first", presence="paired"
        )
        self.assertEqual(reverse, [(6, 7), (8, None)])
        self.assertEqual(self.execute(self.key, position="last", peer="row"), [(3,), (4,), (6,)])

    def test_elapsed_timestamp_precision_and_two_different_columns(self):
        args = {"peer": "row", "end": self.fields["finished"]}
        for unit, expected in [
            ("millisecond", 1500),
            ("second", 1.5),
            ("minute", 0.025),
            ("hour", 1.5 / 3600),
            ("day", 1.5 / 86400),
            ("week", 1.5 / 604800),
        ]:
            self.assertAlmostEqual(
                self.execute(self.key, self.elapsed, unit=unit, **args)[0][1], expected
            )
        rows = self.execute(
            self.key, self.elapsed, start=self.fields["finished"], presence="paired", unit="second"
        )
        self.assertEqual(rows, [(1, 89), (2, 0), (5, 79200)])

    def test_qualification_preserves_all_anchors_and_groups_after_window(self):
        tree = self.schema.trees("logs", {"devices"})[0]
        plan = Plan("logs", tuple(tree), ())
        rows = self.execute(
            Column("current", self.fields["zone"]),
            Column("rows"),
            Column("matches"),
            Column("fraction"),
            Column("percent"),
            plan=plan,
            filters=(("anchor", self.state("idle")), ("peer", self.state("active"))),
            unit="minute",
            threshold=(self.elapsed, "le", Literal("two", "number", "2")),
        )
        self.assertEqual(rows, [("north", 3, 1, 1 / 3, 100 / 3), ("west", 1, 0, 0, 0)])

    def test_sequence_restrictions_are_not_anchor_restrictions(self):
        inputs = self.execute(self.key, self.next_reading, filters=(("input", self.state("idle")),))
        anchors = self.execute(
            self.key, self.next_reading, filters=(("anchor", self.state("idle")),)
        )
        self.assertEqual(inputs, [(1, 21), (3, None), (4, None), (5, None)])
        self.assertEqual(anchors, [(1, 30), (3, None), (4, None), (5, None)])

    def test_distinct_entity_rates_and_grouped_average(self):
        rows = self.execute(
            Column("entities"),
            Column("matched_entities"),
            Column("entity_percent"),
            compare=(self.fields["reading"], "gt"),
        )
        self.assertEqual(rows, [(3, 1, 100 / 3)])
        rows = self.execute(
            self.sensor, Column("elapsed", op="avg"), unit="second", presence="paired"
        )
        self.assertEqual(rows, [(6, 45.25), (8, 86400)])

    def test_invalid_unit_comparison_and_literal(self):
        for changes in (
            {"unit": "foo"},
            {"threshold": (self.elapsed, "gt", Literal("bad", "number", "1 OR TRUE"))},
            {"compare": (self.fields["state"], "anything")},
            {"peer": "unknown"},
        ):
            with self.assertRaises(InvalidPlan):
                self.execute(self.elapsed, **changes)

    def test_calendar_cohort_uses_anchor_month_before_filtering_outcomes(self):
        rows = self.execute(
            Column("current", self.fields["observed"], grain="month"),
            Column("rows"),
            Column("matches"),
            position="first",
            unit="hour",
            threshold=(self.elapsed, "le", Literal("one", "number", "1")),
        )
        self.assertEqual(
            rows,
            [
                (date(2023, 2, 1), 1, 1),
                (date(2023, 3, 1), 1, 0),
                (date(2023, 4, 1), 1, 0),
            ],
        )

    def test_one_plan_from_bounded_votes(self):
        votes = {
            "peer": "next",
            "entity": "sensor",
            "tie": "record_id",
            "event": "observed",
            "start": "observed",
            "end": "observed",
            "unit": "second",
            "type1": "current",
            "arg1": "record_id",
            "type2": "peer",
            "arg2": "reading",
            "type3": "elapsed",
            "presence": "paired",
            "s1": "1asc",
        }

        class Client:
            def decide(self, state, tasks):
                result = {}
                for key, (_, options) in tasks.items():
                    value = votes.get(key, next(iter(options)))
                    self.assert_choice(options, value)
                    result[key] = {
                        "choice": value,
                        "probabilities": {k: float(k == value) for k in options},
                    }
                return result

            @staticmethod
            def assert_choice(options, value):
                if value not in options:
                    raise ValueError("Unknown choice")

        def propose(q):
            return sequence.candidates(
                Client(),
                self.schema,
                "logs",
                [[]],
                {k: f for k, f in self.fields.items() if f.table == "logs"},
                q,
                q,
                {"width": "3", "sorts": "1"},
                date.today(),
            )

        self.assertEqual(list(propose("Show sensor counts.")), [])
        self.assertEqual(list(propose("Show sensor counts for last month.")), [])
        sql = bind(
            self.schema,
            propose(
                "For each sensor show record id, next reading, and gap in seconds. Ignore terminal events."
            ),
        )
        self.assertEqual(len(sql), 1)
        self.assertEqual(
            self.db.execute(next(iter(sql))).fetchall(),
            [(1, 30, 90.5), (2, 21, 0), (5, None, 86400)],
        )
