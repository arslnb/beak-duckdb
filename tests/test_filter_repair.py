"""Offline votes over generated choices for a deliberately invented catalog."""

import unittest
from dataclasses import replace
from datetime import date

import duckdb

from beak.general.algebra import Field, Output, Plan, Test, bind
from beak.general.filters import candidates
from beak.general.literals import Literal
from beak.general.schema import Schema


class _Offline:
    def __init__(self, selected):
        self.selected = selected
        self.sent = []

    def decide(self, state, questions):
        self.sent.append((state, questions))
        votes = {}
        for key, (_, options) in questions.items():
            target = self.selected.get(key)
            if target:
                matching = [k for k, label in options.items() if target in label]
                if not matching:
                    raise AssertionError((key, target, options))
                choice = matching[0]
            else:
                choice = next(iter(options))
            votes[key] = {
                "choice": choice,
                "probabilities": {k: float(k == choice) for k in options},
            }
        return votes


class FilterRepairTest(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect(config={"threads": 1, "enable_external_access": False})
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE tasks (
                id INTEGER, opened DATE, closed DATE, renewal_year INTEGER, active BOOLEAN,
                domestic BOOLEAN, remote BOOLEAN, priority BOOLEAN, waiting BOOLEAN,
                tone VARCHAR, sector VARCHAR, label VARCHAR
            );
            INSERT INTO tasks VALUES
            (1, '2020-03-01', '2021-03-01', 2020, true,  true,  false, true,  false, 'B','NP','a'),
            (2, '2019-01-01', '2020-12-31', 2020, true,  false, true,  false, true,  'G','SW','b'),
            (3, '2020-01-01', '2020-01-01', 2021, false, true,  false, true,  true,  'R','NP','c'),
            (4, '2021-01-01', '2021-02-01', 2021, true,  false, false, true,  true,  'B','SW','d'),
            (5, '2020-01-01', '2020-06-01', 2020, true,  true,  true,  false, false, 'R','SW','e');
        """)
        self.schema = Schema.from_connection(self.con)
        terms = {
            "tone": ("B", "G", "R", "Q"),
            "sector": ("NP", "SW", "XZ"),
            "label": ("7 - Blue", "8 - Green", "9 - Undisclosed"),
        }
        self.fields = {
            name: Field("tasks", name, kind, terms.get(name, ()))
            for name, kind in self.schema.tables["tasks"].items()
        }
        self.base = Plan("tasks", (), (Output(self.fields["id"]),), order=((1, False),))

    def proposals(self, question, **choices):
        self.client = _Offline(choices)
        return bind(
            self.schema,
            candidates(
                self.client,
                self.fields,
                question,
                question,
                self.base,
                date(2025, 5, 5),
            ),
        )

    def results(self, question, **choices):
        proposals = self.proposals(question, **choices)
        self.assertEqual(len(proposals), 1)
        self.sql = next(iter(proposals))
        return self.con.execute(self.sql).fetchall()

    def test_replace_wrong_filter_and_group_shared_period_with_and(self):
        self.base = replace(
            self.base,
            tests=(Test(self.fields["label"], "eq", Literal("Wrong", "text", "Unrequested")),),
        )
        result = self.results(
            "Find active records opened or closed in 2020.",
            where_opened="2020-01-01",
            where_closed="2020-01-01",
            where_active="= TRUE",
            logic="(P1 OR P2) AND (P3)",
        )
        self.assertEqual(result, [(1,), (2,), (5,)])
        self.assertNotIn("Unrequested", repr(self.client.sent))
        self.assertNotIn("Unrequested", self.sql)

    def test_two_independent_disjunctions_remain_conjunctive(self):
        result = self.results(
            "Find tasks where (domestic or remote) and (priority or waiting).",
            where_domestic="= TRUE",
            where_remote="= TRUE",
            where_priority="= TRUE",
            where_waiting="= TRUE",
            logic="(P1 OR P2) AND (P3 OR P4)",
        )
        self.assertEqual(result, [(1,), (2,), (3,)])

    def test_one_year_on_two_fields_preserves_metric_filter(self):
        active = Test(self.fields["active"], "eq", Literal("Yes", "bool", "true"), "metric2")
        self.base = Plan("tasks", (), (Output(None, "count"), Output(None, "count")), (active,))
        result = self.results(
            "Count all and active tasks both opened and closed in 2020.",
            where_opened="2020-01-01",
            where_closed="2020-01-01",
        )
        self.assertEqual(result, [(2, 1)])
        self.assertIn("FILTER (WHERE", self.sql)

    def test_dynamic_same_year_on_two_dates(self):
        result = self.results(
            "Tasks opened and closed in the same calendar year.",
            calendar='year("tasks"."opened") = year("tasks"."closed")',
        )
        self.assertEqual(result, [(3,), (4,), (5,)])

    def test_year_column_compared_with_date(self):
        result = self.results(
            "Tasks closed in a different year from their renewal year.",
            calendar='year("tasks"."closed") <> "tasks"."renewal_year"',
        )
        self.assertEqual(result, [(1,), (3,)])

    def test_locally_confirmed_initials_never_advertise_stored_vocabulary(self):
        result = self.results(
            "Find active tasks with Blue or Green tone.",
            where_active="= TRUE",
            where_tone=" IN (left(",
        )
        self.assertEqual(result, [(1,), (2,), (4,)])
        for secret in ("7 - Blue", "8 - Green", "9 - Undisclosed", "'Q'", "'XZ'", "'B'", "'G'"):
            self.assertNotIn(secret, repr(self.client.sent))
            self.assertNotIn(secret, self.sql)

    def test_question_phrase_can_supply_a_locally_confirmed_acronym(self):
        result = self.results(
            "Find tasks with sector North Plains.",
            where_sector="left(lower('North'), 1) || left(lower('Plains'), 1)",
        )
        self.assertEqual(result, [(1,), (3,)])
        self.assertNotIn("'NP'", self.sql)

    def test_quoted_categories_remain_literal(self):
        self.proposals("Where tone is 'Blue' and active is true.")
        self.assertNotIn("left(lower('Blue')", repr(self.client.sent))

    def test_fixed_catalog_expansion_is_not_sent_to_verification(self):
        test = Test(self.fields["label"], "eq", Literal("Blue", "text", "Blue"), "metric1")
        self.base = Plan("tasks", (), (Output(None, "count"),), (test,))
        self.assertIn("7 - Blue", self.base.sql())
        self.assertFalse(self.proposals("Count Blue records opened or closed in 2020."))
        self.assertFalse(self.client.sent)

    def test_no_implicit_and_when_too_many_operands_for_grouping(self):
        proposals = self.proposals(
            "Active, domestic, remote, priority or waiting tasks opened or closed in 2020.",
            where_active="= TRUE",
            where_domestic="= TRUE",
            where_remote="= TRUE",
            where_priority="= TRUE",
            where_waiting="= TRUE",
            where_opened="2020-01-01",
            where_closed="2020-01-01",
        )
        self.assertTrue(self.client.sent)
        self.assertFalse(proposals)

    def test_no_repair_for_an_ordinary_projection_or_independent_set_branches(self):
        self.assertFalse(self.proposals("List task id and label."))
        self.assertFalse(self.client.sent)
        self.base = replace(self.base, set_op="union")
        self.assertFalse(self.proposals("List tasks with priority or waiting."))
        self.assertFalse(self.client.sent)

    def test_combined_check_can_drop_unrelated_similarly_named_flag(self):
        result = self.results(
            "Blue tasks that are domestic or remote and have priority.",
            where_tone="lower('Blue')",
            where_domestic="= TRUE",
            where_remote="= TRUE",
            where_priority="= TRUE",
            where_waiting="= TRUE",
            check_where_waiting="Remove",
            logic="(P1 OR P2) AND (P3) AND (P4)",
        )
        self.assertEqual(result, [(1,)])
        self.assertNotIn("waiting", self.sql)
        self.assertIn("left(lower('Blue')", self.sql)

    def test_do_not_remove_every_representation_of_a_confirmed_period(self):
        rows = self.results(
            "Active priority tasks opened in 2020 with Blue tone.",
            where_opened="2020-01-01",
            check_where_opened="Remove",
            where_active="= TRUE",
            where_priority="= TRUE",
            where_tone="lower('Blue')",
        )
        self.assertIn("DATE '2020-01-01'", self.sql)
        self.assertEqual(rows, [(1,)])
