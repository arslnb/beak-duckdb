"""Exercise paired records on an independent writing collective catalog."""

import unittest
from dataclasses import replace
from datetime import date

import duckdb

from beak.general.algebra import Field, InvalidPlan, Output, Plan, bind
from beak.general.aliases import Pairs, candidates
from beak.general.schema import Schema


class Choices:
    def __init__(self, **answers):
        self.answers = answers

    def decide(self, state, tasks):
        result = {}
        for name, (_, options) in tasks.items():
            answer = self.answers.get(name, next(iter(options)))
            if answer not in options:
                raise AssertionError((name, answer))
            result[name] = {"choice": answer, "probabilities": {answer: 1.0}}
        return result


class PairTests(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE authors(code INTEGER PRIMARY KEY, pen VARCHAR, imprint VARCHAR);
            INSERT INTO authors VALUES (1,'Zoe','Blue'),(2,'Abe','Blue'),
                (3,'Mia','Gold'),(4,'Tia',NULL),(5,'Joe',NULL),(6,'Mia','Gold');
            CREATE TABLE memberships(writer INTEGER REFERENCES authors(code), journal INTEGER);
            INSERT INTO memberships VALUES (1,13),(2,13),(3,13),(1,14),(2,14),
                (2,14),(3,14),(3,15),(2,15),(4,15),(5,NULL),(4,NULL);
        """)
        self.schema = Schema.from_connection(self.con)
        self.fields = {
            "pen": Field("authors", "pen", "VARCHAR"),
            "code": Field("authors", "code", "INTEGER"),
            "imprint": Field("authors", "imprint", "VARCHAR"),
            "journal": Field("memberships", "journal", "INTEGER"),
        }
        self.trees = self.schema.trees("memberships", {"authors"})
        projections = tuple(Output(self.fields[k]) for k in ("pen", "journal"))
        self.base = Plan("memberships", tuple(self.trees[0]), projections)

    def rows(self, plan):
        sql = plan.sql()
        self.assertEqual(bind(self.schema, [(plan, {})]), {sql: {}}, sql)
        return self.con.execute(sql).fetchall()

    def test_equal_attribute_non_unique_labels_and_nulls(self):
        outputs = tuple(Output(self.fields[k]) for k in ("pen", "imprint", "code"))
        same = Pairs(Plan("authors", (), outputs), "value")
        self.assertEqual(self.rows(same), [("Abe", "Zoe", "Blue"), ("Mia", "Mia", "Gold")])
        self.assertEqual(
            self.rows(replace(same, layout="group", descending=True)),
            [("Gold", "Mia", "Mia"), ("Blue", "Abe", "Zoe")],
        )

    def test_common_records_are_counted_once_per_pair(self):
        pairs = Pairs(self.base, "overlap", minimum=2, sort=3, descending=True)
        self.assertEqual(
            self.rows(pairs), [("Abe", "Mia", 3), ("Abe", "Zoe", 2), ("Mia", "Zoe", 2)]
        )
        self.assertEqual(self.rows(replace(pairs, layout="total")), [(3,)])
        self.assertEqual(
            self.rows(replace(pairs, layout="value", minimum=3, sort=1)),
            [("Abe", "Mia", 13), ("Abe", "Mia", 14), ("Abe", "Mia", 15)],
        )
        self.assertEqual(
            self.rows(replace(pairs, layout="names", sort=1, descending=False)),
            [("Abe", "Mia"), ("Abe", "Zoe"), ("Mia", "Zoe")],
        )

    def test_bounded_selection_separates_overlap_threshold_and_limit(self):
        question = "Show the top 2 pairs of writers who shared more than 1 journal."
        client = Choices(
            entity="pen",
            shared="journal",
            layout="overlap",
            minimum="n1",
            strict="yes",
            limit="n0",
            sort="3",
            direction="desc",
        )
        [(plan, detail)] = list(
            candidates(
                client,
                self.schema,
                "memberships",
                self.trees,
                self.fields,
                question,
                question,
                {},
                date.today(),
            )
        )
        self.assertEqual(detail, {"pairs": {}})
        self.assertEqual(plan.minimum, 2)
        self.assertEqual(self.rows(plan), [("Abe", "Mia", 3), ("Abe", "Zoe", 2)])

    def test_equal_attribute_choice_needs_no_join(self):
        question = "Which writers have the same imprint?"
        client = Choices(entity="pen", shared="imprint", layout="names")
        [(plan, _)] = list(
            candidates(
                client,
                self.schema,
                "authors",
                [[]],
                self.fields,
                question,
                question,
                {},
                date.today(),
            )
        )
        self.assertEqual(self.rows(plan), [("Abe", "Zoe")])

    def test_no_provider_needed_for_ordinary_reports(self):
        for question in [
            "Count authors by imprint.",
            "Rank the top 3 writers by article count.",
            "How many articles were published annually?",
        ]:
            self.assertEqual(
                list(
                    candidates(
                        None,
                        self.schema,
                        "authors",
                        [[]],
                        self.fields,
                        question,
                        question,
                        {},
                        date.today(),
                    )
                ),
                [],
            )

    def test_reject_unknown_projection_or_impossible_order(self):
        for plan in [
            Pairs(self.base, "unknown"),
            Pairs(self.base, "names", sort=3),
            Pairs(self.base, "overlap", minimum=0),
        ]:
            with self.assertRaises(InvalidPlan):
                plan.sql()
