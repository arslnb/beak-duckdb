"""Check alternate bindings on a fresh database, with no planner catalog or model."""

import unittest
from dataclasses import replace

import duckdb

from beak.general.algebra import Field, Output, Plan, Test, Window, bind
from beak.general.literals import Literal
from beak.general.repairs import candidates
from beak.general.schema import Schema


def text(value):
    return Literal(value, "text", value)


class Repairs(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect()
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE shifts(zone VARCHAR, accepted INTEGER, rejected INTEGER);
            INSERT INTO shifts VALUES ('Hill', 7, 2), ('Hill', 2, 3),
            ('Lake', 8, 5), ('Mesa', 3, 6), ('Island', 42, 42);
        """)
        self.schema = Schema.from_connection(self.db)
        self.zone = Field("shifts", "zone", "VARCHAR")
        self.a = Field("shifts", "accepted", "INTEGER")
        self.b = Field("shifts", "rejected", "INTEGER")
        self.plan = Plan(
            "shifts",
            (),
            (Output(self.zone), Output(self.a, "avg"), Output(None, "count")),
            order=((1, False),),
        )

    def results(self, plan, text):
        proposed = bind(self.schema, candidates(plan, text), max_plans=8)
        return [self.db.execute(sql).fetchall() for sql in proposed]

    def test_named_alternatives_and_visible_total_keep_window_order(self):
        plan = replace(
            self.plan,
            outputs=(Output(self.zone), Output(self.a)),
            tests=(Test(self.zone, "le", text("Hill")), Test(self.zone, "eq", text("Mesa"))),
            window=Window("percent", None, self.a, aggregate="sum"),
            window_slot=2,
            order=((2, True), (1, False)),
        )
        q = "For shifts in Hill, Lake or Mesa, list zone, total accepted and its percentage."
        rows = self.results(plan, q)
        self.assertIn([("Hill", 9, 45.0), ("Lake", 8, 40.0), ("Mesa", 3, 15.0)], rows)

    def test_exclusion_and_unrelated_lists_do_not_replace_existing_conditions(self):
        test = Test(self.zone, "eq", text("Hill"))
        plan = replace(self.plan, tests=(test, test))
        for q in ("Exclude shifts not in Hill or Lake", "In Mesa or Lake", "Except Hill or Lake"):
            self.assertEqual(self.results(plan, q), [])

    def test_metric_threshold_preserves_other_groups_and_measures(self):
        q = "List zone, average accepted, and count of shifts with over 6 accepted."
        self.assertIn(
            [("Hill", 4.5, 1), ("Island", 42.0, 1), ("Lake", 8.0, 1), ("Mesa", 3.0, 0)],
            self.results(self.plan, q),
        )
        self.assertEqual(self.results(self.plan, "By zone over 6 and under 10"), [])
        self.assertEqual(self.results(self.plan, "Top 6 zones by number accepted"), [])

    def test_use_difference_operands_for_row_comparison(self):
        plan = replace(self.plan, outputs=(Output(self.zone), Output(self.a, "sum", "sub", self.b)))
        question = "For shifts with fewer accepted than rejected, list zone and total difference."
        self.assertIn([("Hill", -1), ("Mesa", -3)], self.results(plan, question))
        self.assertEqual(self.results(plan, "Which zones have more than 8 accepted?"), [])
        self.assertEqual(self.results(plan, "Show 'more a than b'"), [])

    def test_initials_offer_uses_only_grounded_letters_and_unquoted_words(self):
        self.db.execute("UPDATE shifts SET zone=left(zone, 1)")
        field = replace(self.zone, terms=("H", "I", "L", "M"))
        plan = replace(self.plan, tests=(Test(field, "eq", text("Lake")),))
        [sql] = bind(self.schema, candidates(plan, "Count Lake shifts"))
        self.assertIn("left(lower('Lake'), 1)", sql)
        self.assertEqual(self.db.execute(sql).fetchall(), [("L", 8, 1)])
        for term in (replace(text("Lake"), quoted=True), text("Forest"), text("H")):
            variant = replace(plan, tests=(Test(field, "eq", term),))
            self.assertFalse(self.results(variant, term.value))
