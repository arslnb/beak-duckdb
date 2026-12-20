"""A textile catalog and inspection log with deliberately uneven group sizes."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, InvalidPlan, Output, Plan, bind
from beak.general.literals import Literal
from beak.general.population import Population, candidates
from beak.general.report import Report
from beak.general.schema import Schema


class Choices:
    def __init__(self, **answers):
        self.answers = answers

    def decide(self, state, tasks):
        votes = {}
        for key, (_, options) in tasks.items():
            answer = self.answers.get(key, next(iter(options)))
            if answer not in options:
                answer = next(k for k, v in options.items() if v == answer)
            votes[key] = {
                "choice": answer,
                "probabilities": {k: float(k == answer) for k in options},
            }
        return votes


class PopulationTests(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE yarns(id INTEGER PRIMARY KEY, family VARCHAR, unit_price INTEGER);
            INSERT INTO yarns VALUES (1,'Wool',100),(2,'Wool',100),(3,'Wool',200),
                                     (4,'Silk',50),(5,'Silk',140);
            CREATE TABLE inspections(lot INTEGER, mill VARCHAR, yarn_id INTEGER REFERENCES yarns(id),
                                     strength INTEGER, passed BOOLEAN);
            INSERT INTO inspections VALUES
                (1,'A',3,9,true),(2,'A',3,9,true),(3,'A',3,9,true),(4,'B',1,5,true),
                (5,'C',4,0,true),(6,'C',5,NULL,true),(7,'B',3,50,false);
        """)
        self.schema = Schema.from_connection(self.con)
        self.fields = {
            c: Field(t, c, kind)
            for t, cols in self.schema.tables.items()
            for c, kind in cols.items()
        }

    def query(self, question, answers, *, width=1, joined=False):
        tables = set(self.schema.tables) if joined else {"inspections"}
        fields = {c: f for c, f in self.fields.items() if f.table in tables}
        options = candidates(
            Choices(**answers),
            self.schema,
            "inspections",
            self.schema.trees("inspections", tables),
            fields,
            question,
            question,
            {"width": str(width), "sorts": "1"},
            date(2024, 4, 3),
        )
        [sql] = bind(self.schema, options)
        return self.con.execute(sql).fetchall()

    def group(self, **answers):
        selected = {
            "metric": "strength",
            "stat": "avg",
            "op": "gt",
            "baseline": "avg",
            "filter_passed": '"inspections"."passed" = TRUE',
            "scope_filter_passed": "both",
            "o1": '"inspections"."mill"',
            "s1": "1asc",
        }
        return self.query(
            "Which mills averaged above the overall average strength on passed inspections?",
            selected | answers,
        )

    def test_global_mean_uses_observations_not_group_means(self):
        # Passed inspections have mean 6.4, while averaging the three mill
        # means gives 4.67, which would incorrectly include B.
        self.assertEqual(self.group(), [("A",)])

    def test_main_and_reference_filters_are_independent(self):
        self.assertEqual(self.group(scope_filter_passed="inner"), [("A",), ("B",)])
        self.assertEqual(self.group(scope_filter_passed="outer"), [])
        self.assertEqual(self.group(scope_filter_passed="no"), [("B",)])

    def test_count_qualifying_groups(self):
        self.assertEqual(self.group(count="mill"), [(1,)])

    def price(self, question, factor, source):
        return self.query(
            question,
            {
                "metric": "unit_price",
                "stat": "raw",
                "op": "gt",
                "baseline": "avg",
                "peer": "family",
                "factor": factor,
                "source": source,
                "o1": '"inspections"."mill"',
                "o2": "count(*)",
                "s1": "1asc",
            },
            width=2,
            joined=True,
        )

    def test_120_percent_of_linked_population_before_counting(self):
        question = "Count inspections with unit prices above 120% of their family average."
        # An uninspected yarn still contributes once to the catalog average.
        self.assertEqual(self.price(question, "m0", "yarns"), [("A", 3), ("B", 1), ("C", 1)])
        # Changing only the reference grain now weights prices by usage.
        self.assertEqual(self.price(question, "m0", "inspections"), [("C", 1)])

    def test_relative_increase_vs_direct_fraction(self):
        self.assertEqual(
            self.price("Which observations were 20% above family average?", "m1", "yarns"),
            [("A", 3), ("B", 1), ("C", 1)],
        )
        self.assertEqual(
            self.price("Which observations were above 20% of family average?", "m0", "yarns"),
            [("A", 3), ("B", 2), ("C", 2)],
        )

    def test_having_compares_to_individual_peers_with_hidden_partition_key(self):
        answers = {
            "metric": "strength",
            "stat": "avg",
            "op": "gt",
            "baseline": "avg",
            "peer": "family",
            "source": "inspections",
            "filter_passed": '"inspections"."passed" = TRUE',
            "scope_filter_passed": "both",
            "o1": '"inspections"."yarn_id"',
            "s1": "1asc",
        }
        self.assertEqual(
            self.query(
                "Which yarns averaged above their family average for passed inspections?",
                answers,
                joined=True,
            ),
            [(3,)],
        )

    def test_unsafe_threshold_or_unknown_comparison_is_rejected(self):
        raw = Output(self.fields["strength"])
        mean = Output(self.fields["strength"], "avg")
        source = Report(Plan("inspections", (), (raw,)), (), False, (), False)
        reference = Report(Plan("inspections", (), (mean,)), (), False, (), False)
        for op, factor in [
            ("gt", Literal("unsafe", "number", "0 OR 1=1")),
            ("gt", Literal("text", "text", "2")),
            ("unknown", None),
        ]:
            with self.subTest(op=op, factor=factor), self.assertRaises(InvalidPlan):
                Population(source, reference, raw, op, factor).sql()

    def test_no_requests_for_plain_aggregate_or_constant_comparison(self):
        for question in ["Mean strength by mill", "Which inspections exceeded 20?"]:
            self.assertEqual(
                list(
                    candidates(
                        None,
                        self.schema,
                        "inspections",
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
