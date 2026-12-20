"""Membership over synthetic event records, including empty and unknown groups."""

import unittest
from datetime import date
from unittest.mock import Mock

import duckdb

from beak.general.algebra import Field, bind
from beak.general.quantified import candidates
from beak.general.schema import Schema


class GroupMembership(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect(":memory:", config={"threads": 1})
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE crews (badge INTEGER PRIMARY KEY, active BOOLEAN);
            INSERT INTO crews VALUES (1,true),(2,true),(3,true),(4,true),(5,false);
            CREATE TABLE drills (crew INTEGER REFERENCES crews(badge), passed BOOLEAN,
                                  kind VARCHAR, held DATE);
            INSERT INTO drills VALUES
                (1,true,'rope','2035-01-04'), (1,true,'radio','2035-02-02'),
                (1,false,'first aid','2034-01-04'), (2,true,'rope','2035-02-02'),
                (2,NULL,'rope','2035-02-12'), (3,false,'radio','2035-05-03'),
                (5,true,'rope','2035-06-12'), (NULL,true,'radio','2035-02-03');
            CREATE TABLE waivers (recipient INTEGER REFERENCES crews(badge), signed BOOLEAN);
            INSERT INTO waivers VALUES (2,true),(3,false),(NULL,true);
        """)
        self.schema = Schema.from_connection(self.con)

    def execute(
        self,
        question,
        mode,
        tests,
        *,
        tables=("crews", "drills"),
        key="badge",
        witness="auto",
        witness_b="auto",
        count=False,
    ):
        fields = {
            col: Field(t, col, kind) for t in tables for col, kind in self.schema.tables[t].items()
        }
        picks = {
            "mode": mode,
            "key": key,
            "key2": "none",
            "tree": "0",
            "direction": "asc",
            "witness": witness,
            "witness_b": witness_b,
            "out0": "count" if count else key,
        }
        client = Mock()

        def decide(state, tasks):
            choices = {}
            for slot, (_, options) in tasks.items():
                value = picks.get(slot)
                if slot in tests:
                    value = tests[slot][0 if "none" in options else 1]
                if value is None:
                    value = "none"
                if value not in options:
                    self.assertIn(value, options.values())
                    value = next(k for k, v in options.items() if v == value)
                choices[slot] = {
                    "choice": value,
                    "probabilities": {k: float(k == value) for k in options},
                }
            return choices

        client.decide.side_effect = decide
        root = "drills"
        results = bind(
            self.schema,
            candidates(
                client,
                self.schema,
                root,
                self.schema.trees(root, set(tables)),
                fields,
                question,
                question,
                {"width": 1},
                date(2042, 7, 9),
            ),
        )
        self.assertEqual(len(results), 1)
        return [x for (x,) in self.con.execute(next(iter(results))).fetchall()]

    def test_every_requires_real_success_and_explicit_empty_policy(self):
        filters = {
            "a": ("passed", '"drills"."passed" = TRUE'),
            "population": (
                "held",
                """("drills"."held" >= DATE '2035-01-01' AND "drills"."held" < DATE '2036-01-01')""",
            ),
            "entity": ("active", '"crews"."active" = TRUE'),
        }
        question = "Which active crews have passed all their drills in 2035?"
        self.assertEqual(self.execute(question, "all", filters), [1])
        self.assertEqual(
            self.execute(question + " Include crews without drills.", "vacuous", filters), [1, 4]
        )
        self.assertEqual(
            self.execute(
                "Active crews passing some but not all their drills in 2035", "some", filters
            ),
            [2],
        )

    def test_two_conditions_do_not_have_to_hold_on_the_same_row(self):
        filters = {
            "a": ("kind", """lower("drills"."kind") = lower('rope')"""),
            "b": ("kind", """lower("drills"."kind") = lower('radio')"""),
        }
        for mode, expected in (
            ("both", [1]),
            ("either", [1, 2, 3, 5]),
            ("neither", [4]),
            ("without", [2, 5]),
        ):
            with self.subTest(mode=mode):
                self.assertEqual(
                    self.execute("Which crews had both 'rope' and 'radio' drills?", mode, filters),
                    expected,
                )
        self.assertEqual(
            self.execute(
                "Count crew identifiers with both 'rope' and 'radio' drills.",
                "both",
                filters,
                tables=("drills",),
                key="crew",
                count=True,
            ),
            [1],
        )

    def test_some_but_no_checks_sibling_branches_independently(self):
        self.assertEqual(
            self.execute(
                "List crews with at least one drill but no waivers.",
                "without",
                {},
                witness="drills",
                witness_b="waivers",
                tables=("crews", "drills", "waivers"),
            ),
            [1, 5],
        )
        self.assertEqual(
            self.execute(
                "Which crews passed at least one drill but signed no waivers?",
                "without",
                {
                    "a": ("passed", '"drills"."passed" = TRUE'),
                    "b": ("signed", '"waivers"."signed" = TRUE'),
                },
                tables=("crews", "drills", "waivers"),
            ),
            [1, 5],
        )

    def test_no_matching_records_is_not_a_null_check(self):
        self.assertEqual(
            self.execute("Which crews had no drills?", "none", {}, witness="drills"), [4]
        )
        passed = {"a": ("passed", '"drills"."passed" = TRUE')}
        self.assertEqual(self.execute("Who never passed a drill?", "none", passed), [3, 4])
        self.assertEqual(self.execute("Who passed any drill?", "any", passed), [1, 2, 5])

    def test_irrelevant_question_never_contacts_client(self):
        client = Mock()
        field = Field("drills", "held", "DATE")
        question = "List drill dates in chronological order"
        self.assertFalse(
            list(
                candidates(
                    client,
                    self.schema,
                    "drills",
                    [[]],
                    {"day": field},
                    question,
                    question,
                    {"width": 1},
                    date.today(),
                )
            )
        )
        client.decide.assert_not_called()
