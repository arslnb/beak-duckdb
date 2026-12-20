"""Check row-level combinations using independent synthetic recording sessions."""

import unittest
from dataclasses import replace
from datetime import date

import duckdb

from beak.general.algebra import Field, Output, Plan, Test, bind
from beak.general.bundles import candidates
from beak.general.literals import Literal
from beak.general.report import Report, periods
from beak.general.report_filters import category_lists
from beak.general.schema import Schema
from beak.general.text_predicates import text_constraints


class Votes:
    def __init__(self, picks):
        self.picks = picks
        self.sent = []

    def decide(self, state, tasks):
        self.sent.append((state, tasks))
        votes = {}
        for key, (_, options) in tasks.items():
            pick = self.picks.get(key, next(iter(options)))
            if pick not in options:
                pick = next(k for k, v in options.items() if v == pick)
            votes[key] = {"choice": pick, "probabilities": {pick: 1.0}}
        return votes


class BundleTest(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE lines(id INT PRIMARY KEY, band VARCHAR, kind VARCHAR);
            INSERT INTO lines VALUES (1,'A','X'), (2,'A','Y'), (3,'B','M'),
                (4,'B','N'), (5,'C','X'), (6,'A','M'), (7,'A','O''Brien');
            CREATE TABLE logs(seq INT, line INT REFERENCES lines(id), level INT, active BOOLEAN,
                checked BOOLEAN, direct BOOLEAN, published BOOLEAN, pilot BOOLEAN,
                score INT, loss DECIMAL(3,2));
            INSERT INTO logs VALUES
                (1,1,2, true,true,true,false,false,10,0.10),
                (2,2,5, true,false,true,true,false,20,0.20),
                (3,3,12,true,true,false,true,true,30,0.30),
                (4,4,20,false,true,true,true,true,40,0.40),
                (5,5,60,true,true,false,true,false,50,0.00),
                (6,6,4, true,false,true,false,false,60,0.50),
                (7,1,19,true,true,true,false,false,70,0.00),
                (8,4,42,true,true,false,false,true,80,0.00),
                (9,5,61,true,true,false,false,false,90,0.00),
                (10,4,20,true,false,false,true,true,100,0.10),
                (11,7,NULL,true,true,true,true,true,5,0.10);
        """)
        self.schema = Schema.from_connection(self.db)
        self.fields = {
            c: Field(t, c, kind)
            for t, cols in self.schema.tables.items()
            for c, kind in cols.items()
        }
        self.trees = self.schema.trees("logs", {"logs", "lines"})
        self.base = Plan(
            "logs", tuple(self.trees[0]), (Output(self.fields["seq"]),), order=((1, False),)
        )
        self.question = (
            "For active sessions use either band 'A', kind in ('X', 'Y'), and level between 2 and 5, "
            "or band 'B', kind in ('M', 'N'), and level 12-20, or band 'C' and level between 40 and 60."
        )
        self.choices = {
            "branches": "3",
            "where_active": "common",
            "where_band": "branch",
            "where_kind": "branch",
            "where_level": "branch",
            "g0_where_active": '"logs"."active" = TRUE',
            "g1_where_band": """lower("lines"."band") = lower('A')""",
            "g1_where_kind": """lower("lines"."kind") IN ('x', 'y')""",
            "g1_where_level": '"logs"."level" BETWEEN 2 AND 5',
            "g2_where_band": """lower("lines"."band") = lower('B')""",
            "g2_where_kind": """lower("lines"."kind") IN ('m', 'n')""",
            "g2_where_level": '"logs"."level" BETWEEN 12 AND 20',
            "g3_where_band": """lower("lines"."band") = lower('C')""",
            "g3_where_level": '"logs"."level" BETWEEN 40 AND 60',
        }

    def proposals(self, question, base, choices, shape=None):
        self.client = Votes(choices)
        proposals = candidates(
            self.client,
            self.schema,
            "logs",
            self.trees,
            self.fields,
            question,
            question,
            shape or {},
            date(2026, 1, 1),
            base=base,
        )
        return bind(self.schema, proposals)

    def query(self, question, base, choices, shape=None):
        [sql] = self.proposals(question, base, choices, shape)
        self.sql = sql
        return self.db.execute(sql).fetchall()

    def test_repeated_fields_in_three_groups_keep_their_value_lists_and_ranges(self):
        old = Test(self.fields["kind"], "eq", Literal("hidden", "text", "unrequested"))
        rows = self.query(self.question, replace(self.base, tests=(old,)), self.choices)
        self.assertEqual(rows, [(1,), (2,), (3,), (5,), (10,)])
        self.assertEqual(self.sql.count('"logs"."active"'), 1)
        self.assertNotIn("unrequested", repr(self.client.sent))
        self.assertNotIn("unrequested", self.sql)

    def test_asymmetric_boolean_groups_with_null_and_shared_restriction(self):
        flags = ("checked", "direct", "published", "pilot")
        choices = {
            "branches": "2",
            "where_active": "common",
            "where_level": "branch",
            **{f"where_{f}": "branch" for f in flags},
            "g0_where_active": '"logs"."active" = TRUE',
            "g1_where_level": '"logs"."level" <= 5',
            **{
                f"g{1 if i < 2 else 2}_where_{f}": f'"logs"."{f}" = TRUE'
                for i, f in enumerate(flags)
            },
        }
        rows = self.query(
            "List active sessions that were (checked, direct and level at most 5) or (published and pilot).",
            self.base,
            choices,
        )
        self.assertEqual(rows, [(1,), (3,), (10,), (11,)])

    def test_bound_metric_tests_having_and_order_are_preserved(self):
        count = Output(None, "count")
        checked = Test(self.fields["checked"], "eq", Literal("true", "bool", "true"), "metric3")
        having = Test(self.fields["seq"], "ge", Literal("two", "number", "2"), "having")
        base = replace(
            self.base,
            outputs=(Output(self.fields["band"]), count, count),
            tests=(checked,),
            having=(count, having),
            order=((1, True),),
            limit=1,
        )
        rows = self.query(
            self.question + " Count all sessions and checked sessions per band.", base, self.choices
        )
        self.assertEqual(rows, [("B", 2, 1)])
        self.assertIn('FILTER (WHERE "logs"."checked" = TRUE)', self.sql)
        self.assertIn("HAVING count(*) >= 2", self.sql)

    def test_report_preserves_metric_filter_and_replaces_only_where(self):
        plan = replace(self.base, outputs=(Output(self.fields["band"]), Output(None, "count")))
        base = Report(
            plan,
            (("o2", '"logs"."checked" = TRUE'), ("where", '"logs"."seq" < 0')),
            False,
            (),
            False,
        )
        rows = self.query(self.question + " Show checked counts by band.", base, self.choices)
        self.assertEqual(rows, [("A", 1), ("B", 1), ("C", 1)])
        self.assertNotIn('"logs"."seq" < 0', self.sql)

    def test_large_filter_fallback_builds_grounded_arithmetic_projection(self):
        choices = self.choices | {
            "use_band": "label",
            "use_score": "measure",
            "use_loss": "measure",
            "out0": '"lines"."band"',
            "out1": Output(self.fields["score"], "sum", "discount", self.fields["loss"]).expr(),
            "s1": "1asc",
        }
        rows = self.query(
            self.question + " Show band and sum of score times (1 - loss), sorted by band.",
            None,
            choices,
            {"width": "2", "filters": "many"},
        )
        self.assertEqual(rows, [("A", 25), ("B", 111), ("C", 50)])

    def test_same_field_can_be_filtered_globally_and_within_branches(self):
        rows = self.query(
            self.question + " In all cases level must be below 20.",
            self.base,
            self.choices | {"where_level": "both", "g0_where_level": '"logs"."level" < 20'},
        )
        self.assertEqual(rows, [(1,), (2,), (3,)])

    def test_missing_or_absorbed_branch_cannot_silently_widen_a_filter(self):
        for changes in (
            {"g0_where_active": "skip"},
            {"g3_where_band": "skip", "g3_where_level": "skip"},
            {"g3_where_band": self.choices["g1_where_band"], "g3_where_level": "skip"},
        ):
            self.assertFalse(self.proposals(self.question, self.base, self.choices | changes))

    def test_redundant_shared_candidates_can_be_declined_individually(self):
        # Several potential attributes for the same restriction can be
        # recognized in the first pass. Only one is confirmed in detail.
        extra = {f"provisional_{i}": Field("logs", f"flag_{i}", "BOOLEAN") for i in range(16)}
        self.fields.update(extra)
        self.schema.tables["logs"].update({f.column: f.kind for f in extra.values()})
        choices = self.choices | {f"where_{k}": "common" for k in extra}
        rows = self.query(self.question, self.base, choices)
        self.assertEqual(rows, [(1,), (2,), (3,), (5,), (10,)])
        self.assertNotIn("flag_", self.sql)
        self.assertIn('"logs"."active" = TRUE', self.sql)

    def test_adjacent_lists_preserve_each_branch_and_oxford_commas(self):
        text = (
            "Select amber, ruby or silver with finish satin, foil or gloss, "
            "or cobalt, violet or cyan with finish felt, brass, or silk."
        )
        self.assertEqual(
            [g.names for g in category_lists(text)],
            [
                ("amber", "ruby", "silver"),
                ("satin", "foil", "gloss"),
                ("cobalt", "violet", "cyan"),
                ("felt", "brass", "silk"),
            ],
        )

    def test_quoted_prefix_stops_before_a_multiword_attribute(self):
        question = "Use kind beginning with 'X', and signal level −2."
        options = list(
            text_constraints(
                self.fields["kind"], periods(question, date(2026, 1, 1)), question.casefold()
            )
        )
        self.assertEqual(options, ["""starts_with(lower("lines"."kind"), lower('X'))"""])

    def test_digit_prefixes_keep_leading_zeroes_and_leave_other_filters_separate(self):
        self.db.execute("""
            CREATE TABLE badges(code VARCHAR);
            INSERT INTO badges VALUES ('009-A'), ('09-A'), ('009'), ('179-Z'), ('x179'), (NULL);
        """)
        field = Field("badges", "code", "VARCHAR")
        question = "Badges starting in 009, 013, 022, 023, 100, 103, 104, 111, 115, 179, a color of red or blue."
        choices = text_constraints(field, periods(question, date(2026, 1, 1)), question.casefold())
        prefix = next(c for c in choices if c.startswith("left("))
        self.assertNotIn("red", prefix)
        self.assertEqual(
            self.db.execute(f"SELECT code FROM badges WHERE {prefix} ORDER BY 1").fetchall(),
            [("009",), ("009-A",), ("179-Z",)],
        )
        for text in (
            "starting in 2020",
            "starting with " + ", ".join(f"{i:03d}" for i in range(17)),
        ):
            self.assertFalse(list(text_constraints(field, periods(text, date(2026, 1, 1)), text)))

    def test_apostrophes_and_nulls_are_scoped_to_their_own_branch(self):
        rows = self.query(
            """List sessions where (kind is "O'Brien" and level is missing) or (band 'C' and level over 60).""",
            self.base,
            {
                "branches": "2",
                "where_kind": "branch",
                "where_level": "branch",
                "where_band": "branch",
                "g1_where_kind": """lower("lines"."kind") = lower('O''Brien')""",
                "g1_where_level": '"logs"."level" IS NULL',
                "g2_where_band": """lower("lines"."band") = lower('C')""",
                "g2_where_level": '"logs"."level" > 60',
            },
        )
        self.assertEqual(rows, [(9,), (11,)])

    def test_no_calls_for_ordinary_requests_quoted_syntax_and_unsupported_plans(self):
        for question, base in (
            ("List active and direct logs.", self.base),
            ("Where kind is 'A and B or C'.", self.base),
            ("Where band is 'A' or 'B'.", self.base),
            (self.question, replace(self.base, set_op="union")),
            (self.question, replace(self.base, join="anti")),
        ):
            self.assertFalse(self.proposals(question, base, {}))
            self.assertFalse(self.client.sent)
