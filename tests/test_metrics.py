"""Check wide projection binding and results without a provider or stored answers."""

import unittest
from datetime import date

import duckdb

from beak.general import Schema, metrics
from beak.general.algebra import Field, bind


class Decisions:
    def __init__(self, **answers):
        self.answers = answers

    def decide(self, state, tasks):
        result = {}
        for key, (_, options) in tasks.items():
            chosen = self.answers.get(key)
            if chosen is None:
                chosen = next(x for x in ("no", "plain", "stop") if x in options)
            if chosen not in options:
                chosen = next(k for k, v in options.items() if v == chosen)
            result[key] = {
                "choice": chosen,
                "probabilities": {k: float(k == chosen) for k in options},
            }
        return result


class WideMetrics(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.db.close)

    def run_report(self, question, client, width):
        schema = Schema.from_connection(self.db)
        table, columns = next(iter(schema.tables.items()))
        fields = {c: Field(table, c, kind) for c, kind in columns.items()}
        candidates = metrics.candidates(
            client,
            schema,
            table,
            [()],
            fields,
            question,
            question,
            {"width": str(width)},
            date.today(),
        )
        found = bind(schema, candidates)
        self.assertEqual(len(found), 1)
        return self.db.execute(next(iter(found))).fetchall()

    def test_grouped_reductions_on_per_record_arithmetic(self):
        self.db.execute("""
            CREATE TABLE ceramics (
                kiln VARCHAR, finish VARCHAR, mass DOUBLE, loss DOUBLE, coating DOUBLE,
                hours DOUBLE, fired DATE
            );
            INSERT INTO ceramics VALUES
                ('N', 'G', 8, 0.25, 0.5, 4, '2030-04-12'),
                ('N', 'G', 4, 0, 0.25, NULL, '2030-04-17'),
                ('N', 'F', 5, 0, 0, 2, '2030-02-05'),
                ('S', 'G', 4, 0.5, 0, 3, '2030-02-11'),
                ('N', 'G', 99, 0, 0, 1, '2030-05-01')
        """)
        question = (
            "For each kiln and finish, show total mass, total mass after loss, "
            "total mass after loss including coating, mean mass, mean loss, mean hours, "
            "record count and count of non-null hours. Before 2030-05-01. Sort by kiln and finish."
        )
        client = Decisions(
            **{f"n{i}": str(int(i < 10)) for i in range(13)},
            op1="raw",
            x1="kiln",
            op2="raw",
            x2="finish",
            op3="sum",
            x3="mass",
            op4="sum",
            x4="mass",
            calc4="discount",
            arg4_0="loss",
            op5="sum",
            x5="mass",
            calc5="net",
            arg5_0="loss",
            arg5_1="coating",
            op6="avg",
            x6="mass",
            op7="avg",
            x7="loss",
            op8="avg",
            x8="hours",
            op9="rows",
            x9="hours",
            op10="count",
            x10="hours",
            where_fired='"ceramics"."fired" < DATE \'2030-05-01\'',
            s1="1asc",
            s2="2asc",
        )
        # A mistaken initial width must not truncate independent outputs.
        self.assertEqual(
            self.run_report(question, client, 9),
            [
                ("N", "F", 5, 5, 5, 5, 0, 2, 1, 1),
                ("N", "G", 12, 10, 14, 6, 0.125, 4, 2, 1),
                ("S", "G", 4, 2, 2, 4, 0.5, 3, 1, 1),
            ],
        )

    def test_key_first_reorders_sort_ordinals_and_divides_within_rows(self):
        self.db.execute("""
            CREATE TABLE samples (array_name VARCHAR, volts DOUBLE, baseline DOUBLE, seconds INT);
            INSERT INTO samples VALUES ('a', 8, 1, 4), ('a', 0, 0, 0), ('b', 6, 1, 2)
        """)
        question = (
            "Average volts / seconds, sum of (volts - baseline) * seconds, "
            "count rows by array name. Sort by average descending."
        )
        client = Decisions(
            n0="1",
            n1="1",
            n2="2",
            n3="0",
            op1="avg",
            x1="volts",
            calc1="div",
            arg1_0="seconds",
            op2="sum",
            x2="volts",
            calc2="spread",
            arg2_0="baseline",
            arg2_1="seconds",
            op3="rows",
            x3="seconds",
            op4="raw",
            x4="array_name",
            keys="first",
            s1="1desc",
        )
        self.assertEqual(self.run_report(question, client, 4), [("b", 3, 10, 1), ("a", 2, 28, 2)])
        client.answers["keys"] = "listed"
        self.assertEqual(self.run_report(question, client, 4), [(3, 10, 1, "b"), (2, 28, 2, "a")])

    def test_same_attribute_can_supply_two_statistics(self):
        phrases = list(
            metrics._phrases(
                "Show totals for output, damaged, discarded, then averages for output, damaged, "
                "discarded, sort by damaged, discarded."
            )
        )
        contexts = metrics._shared_attributes(phrases)
        self.assertEqual(contexts, {1: "total", 2: "total", 4: "average", 5: "average"})
        original, _ = metrics._count_task(0, phrases[0], 6, contexts)
        shared, _ = metrics._count_task(4, phrases[4], 6, contexts)
        self.assertNotIn("different statistic", original)
        self.assertIn("different statistic", shared)
        self.assertIn("average", shared)
        self.assertFalse(
            metrics._shared_attributes(["sum of input", "lost", "sort by site", "lost"])
        )

    def test_phrase_boundaries(self):
        self.assertEqual(
            list(metrics._phrases("A, 'B and C', sum((a + b) * c), between 1,000.75 and 2000")),
            ["A", "'B and C'", "sum((a + b) * c)", "between 1,000.75", "2000"],
        )
        votes = {
            "n0": {"choice": "1", "probabilities": {"0": 0.45, "1": 0.55}},
            "n1": {"choice": "2", "probabilities": {"1": 0.45, "2": 0.55}},
        }
        self.assertEqual(
            list(metrics._slots(["unit", "sum A / B"], votes, 2)),
            ['Phrase 1 "unit"', 'Phrase 2 "sum A / B"'],
        )

    def test_coordinated_verbs_cannot_duplicate_output_fields(self):
        phrases = ["site", "total energy", "Group", "sort by site"]
        votes = {
            f"n{i}": {"choice": n, "probabilities": {n: 1.0}}
            for i, n in enumerate(("1", "1", "1", "0"))
        }
        self.assertEqual(
            list(metrics._slots(phrases, votes, 3)),
            ['Phrase 1 "site"', 'Phrase 2 "total energy"'],
        )
        phrases[2] = "device group"
        self.assertEqual(len(list(metrics._slots(phrases, votes, 3))), 3)

    def test_incompatible_requests_skip_without_calls(self):
        fields = {"z": Field("t", "z", "INTEGER")}
        for question, shape in [
            ("Total units, average mass", {"width": "2"}),
            ("Show the raw measurements", {"width": "10"}),
            ("Average and sum over time by group", {"width": "4", "window": "running"}),
            ("Count and sum per class", {"width": "4", "having": "yes"}),
        ]:
            self.assertFalse(
                list(
                    metrics.candidates(
                        None, None, "t", [()], fields, question, question, shape, date.today()
                    )
                )
            )

    def test_invalid_operands_rejected(self):
        fields = {"g": Field("readings", "g", "VARCHAR"), "x": Field("readings", "x", "DOUBLE")}
        with self.assertRaises(metrics.InvalidPlan):
            metrics._output(1, fields, {"op1": "sum", "x1": "g"})
        choices = {"op1": "avg", "x1": "x", "calc1": "mul"}
        with self.assertRaises(metrics.InvalidPlan):
            metrics._output(1, fields, choices)
        with self.assertRaises(metrics.InvalidPlan):
            metrics._output(1, fields, choices | {"arg1_0": "g"}).expr()
