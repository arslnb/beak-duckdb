"""Execute conditional measures at their own observation and population grains."""

import unittest
from datetime import date

import duckdb

from beak.general import Schema, conditional
from beak.general.algebra import Field, bind


class Decision:
    def __init__(self, answers):
        self.answers = answers

    def decide(self, state, tasks):
        result = {}
        for key, (_, opts) in tasks.items():
            selected = self.answers.get(key, next(iter(opts)))
            if selected not in opts:
                selected = next(k for k, value in opts.items() if value == selected)
            result[key] = {"choice": selected, "probabilities": {selected: 1.0}}
        return result


class ConditionalTests(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE devices (serial INT PRIMARY KEY, zone VARCHAR, age INT, active BOOLEAN);
            CREATE TABLE readings (device INT REFERENCES devices(serial), observed DATE, valid BOOLEAN, score INT);
            INSERT INTO devices VALUES
                (1,'N',10,true),(2,'N',30,true),(3,'S',15,true),(4,'W',17,true),(5,'S',95,false);
            INSERT INTO readings VALUES
                (1,'2031-02-01',true,10),(1,'2031-02-05',true,20),(1,'2031-03-02',false,100),
                (2,'2031-07-02',true,5),(3,'2031-04-30',false,25),(3,'2030-12-22',true,20),
                (5,'2031-03-01',true,30);
        """)
        self.schema = Schema.from_connection(self.db)
        self.q = (
            "Among active devices, by zone show zone, population size, average age, count and "
            "percentage of devices with valid 2031 readings of at least 10, mean qualifying score "
            "and count of qualifying readings. Include every zone."
        )
        self.selection = {
            "population": "devices",
            "scope_active": "base",
            "base_active": '"devices"."active" = TRUE',
            "scope_observed": "base",
            "base_observed": """("readings"."observed" >= DATE '2031-01-01' AND "readings"."observed" < DATE '2032-01-01')""",
            "scope_valid": "local",
            "scope_score": "local",
            "op1": "raw",
            "x1": "zone",
            "op2": "count",
            "x2": "rows_t0",
            "op3": "avg",
            "x3": "age",
            "op4": "count",
            "x4": "rows_t0",
            "event4": "yest1",
            "op5": "count",
            "x5": "rows_t0",
            "scale5": "percent",
            "op6": "avg",
            "x6": "score",
            "op7": "count",
            "x7": "rows_t1",
            "s1": "1asc",
        }
        for i in range(4, 8):
            self.selection[f"local{i}_valid"] = '"readings"."valid" = TRUE'
            self.selection[f"local{i}_score"] = '"readings"."score" >= 10'

    def plans(self, question, width, answers, sources=None):
        tables = sources or set(self.schema.tables)
        fields = {c: Field(t, c, k) for t in tables for c, k in self.schema.tables[t].items()}
        return bind(
            self.schema,
            conditional.candidates(
                Decision(answers),
                self.schema,
                "readings",
                self.schema.trees("readings", tables),
                fields,
                question,
                question,
                {"width": str(width)},
                date.today(),
            ),
        )

    def test_population_and_child_metrics_do_not_reweight_each_other(self):
        [sql] = self.plans(self.q, 7, self.selection)
        self.assertEqual(
            self.db.execute(sql).fetchall(),
            [
                ("N", 2, 20, 1, 50, 15, 2),
                ("S", 1, 15, 0, 0, None, 0),
                ("W", 1, 17, 0, 0, None, 0),
            ],
        )

    def test_group_threshold_on_a_percentage(self):
        [sql] = self.plans(
            self.q + " Keep zones with at least 50%.", 7, self.selection | {"having1": "5"}
        )
        self.assertEqual(self.db.execute(sql).fetchall(), [("N", 2, 20, 1, 50, 15, 2)])

    def test_hidden_population_and_undefined_event_rate(self):
        q = "By zone show valid reading count and fraction of readings that are valid, including zones with no readings."
        answers = {
            "population": "devices",
            "scope_valid": "local",
            "local2_valid": "v0",
            "local3_valid": "v0",
            "op1": "raw",
            "x1": "zone",
            "op2": "count",
            "x2": "rows_t1",
            "op3": "count",
            "x3": "rows_t1",
            "scale3": "fraction",
            "s1": "1asc",
        }
        [sql] = self.plans(q, 3, answers)
        self.assertEqual(
            self.db.execute(sql).fetchall(), [("N", 3, 0.75), ("S", 2, 2 / 3), ("W", 0, None)]
        )

    def test_conditionally_filtered_denominator(self):
        q = "Count valid readings. Among valid readings show percentage with score at least 10 and average score."
        answers = {
            "population": "readings",
            "scope_valid": "local",
            "scope_score": "local",
            "local1_valid": "v0",
            "local2_valid": "v0",
            "local3_valid": "v0",
            "local2_score": "v0",
            "op1": "count",
            "x1": "rows_t0",
            "op2": "count",
            "x2": "rows_t0",
            "scale2": "percent",
            "den2": "1",
            "op3": "avg",
            "x3": "score",
        }
        [sql] = self.plans(q, 3, answers, {"readings"})
        self.assertEqual(self.db.execute(sql).fetchall(), [(5, 80, 17)])
        self.db.execute("UPDATE readings SET valid=false")
        self.assertEqual(self.db.execute(sql).fetchall(), [(0, None, None)])

    def test_absence_is_relative_to_the_common_period(self):
        q = "Percentage of active devices without valid readings in 2031 by zone."
        answers = self.selection | {
            "scale2": "percent",
            "event2": "nott1",
            "local2_valid": '"readings"."valid" = TRUE',
        }
        [sql] = self.plans(q, 2, answers)
        self.assertEqual(self.db.execute(sql).fetchall(), [("N", 0), ("S", 100), ("W", 100)])

    def test_two_independent_children_and_parent_eligibility(self):
        self.db.execute("""
            CREATE TABLE services (unit INT REFERENCES devices(serial), fee DOUBLE, paid BOOLEAN);
            INSERT INTO services VALUES (1,17,true), (1,13,true), (1,2,false), (2,4,true);
        """)
        self.schema = Schema.from_connection(self.db)
        q = "By zone include active devices, count devices with paid service, total paid fees and mean valid score."
        answers = {
            "population": "devices",
            "base_active": '"devices"."active" = TRUE',
            "scope_active": "base",
            "scope_paid": "local",
            "local2_paid": "v0",
            "local3_paid": "v0",
            "scope_valid": "local",
            "local4_valid": "v0",
            "op1": "raw",
            "x1": "zone",
            "op2": "count",
            "x2": "rows_t0",
            "op3": "sum",
            "x3": "fee",
            "op4": "avg",
            "x4": "score",
            "s1": "1asc",
        }
        [sql] = self.plans(q, 4, answers)
        self.assertEqual(
            self.db.execute(sql).fetchall(),
            [("N", 2, 34, 35 / 3), ("S", 0, None, 20), ("W", 0, None, None)],
        )

    def test_invalid_denominator_and_unrelated_question(self):
        self.assertFalse(self.plans(self.q, 7, self.selection | {"den5": "4", "scale4": "percent"}))
        self.assertFalse(
            list(
                conditional.candidates(
                    None,
                    self.schema,
                    "readings",
                    [()],
                    {"x": Field("readings", "score", "INTEGER")},
                    "Mean score",
                    "Mean score",
                    {"width": "1"},
                    date.today(),
                )
            )
        )
