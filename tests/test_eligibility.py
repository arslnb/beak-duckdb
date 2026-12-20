"""Synthetic checks for scoped predicate proposals, without any model calls."""

import unittest

import duckdb

from beak.general import Schema, eligibility
from beak.general.algebra import Field
from tests.test_general_planner import Recorded


class Votes(Recorded):
    def __init__(self, *slots, **choices):
        super().__init__(eligibility_seed="q0", **choices)
        self.slots = slots

    def decide(self, state, tasks):
        for key, (prompt, _) in tasks.items():
            if key.startswith("p"):
                scope, arm = self.slots[int(key[1:])]
                self.answers[key] = arm if prompt.startswith("Logical") else scope
        return super().decide(state, tasks)


class EligibilityTests(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE labs(id INTEGER);
            INSERT INTO labs VALUES (1), (2), (3);
            CREATE TABLE readings(lab INTEGER, score INTEGER, phase VARCHAR, verified BOOLEAN);
            INSERT INTO readings VALUES
              (1, 3, 'trial', true), (1, 6, 'final', false),
              (1, -1, 'trial', false), (2, 4, 'trial', false),
              (2, 2, 'check', false), (4, 9, 'final', true)
        """)
        self.schema = Schema.from_connection(self.con)

    def propose(self, client, seed, question, *others, fields=None):
        return eligibility.proposals(
            client,
            self.schema,
            fields or {},
            question,
            question,
            {seed: 0.4},
            dict.fromkeys([seed, *others]),
        )

    def execute(self, *args, **kwargs):
        proposals = self.propose(*args, **kwargs)
        self.assertEqual(len(proposals), 1, proposals)
        return self.con.execute(next(iter(proposals))).fetchall()

    def test_join_keys_guard_every_alternative_and_keep_unmatched_rows(self):
        seed = """SELECT labs.id, count(readings.lab) FROM labs
                  LEFT JOIN readings ON labs.id = readings.lab
                  WHERE readings.verified AND readings.score > 5
                  GROUP BY 1 ORDER BY 1"""
        client = Votes(("on1", "A1"), ("on1", "A2"))
        self.assertEqual(
            self.execute(
                client, seed, "Include every lab, counting verified readings or scores above five."
            ),
            [(1, 2), (2, 0), (3, 0)],
        )

    def test_metric_complement_and_shared_restriction_across_prior_proposals(self):
        seed = """SELECT readings.lab, count(*) FILTER (WHERE readings.phase='trial'), count(*)
                  FROM readings WHERE readings.score > 0 GROUP BY 1 ORDER BY 1"""
        extra = "SELECT count(*) FROM readings WHERE readings.verified"
        client = Votes(("where", "all"), ("m2", "A1"), ("m2", "A2"), m3="m2")
        self.assertEqual(
            self.execute(
                client,
                seed,
                "For positive scores count trials or verified readings and all other cases by lab.",
                extra,
            ),
            [(1, 1, 1), (2, 1, 1), (4, 1, 0)],
        )

    def test_group_witnesses_preserve_having_and_measure_unrestricted_rows(self):
        seed = """SELECT readings.lab, sum(readings.score) FROM readings
                  WHERE readings.verified AND readings.phase = 'check'
                  GROUP BY 1 HAVING count(*)>1 ORDER BY 1"""
        client = Votes(("some", "all"), ("absent", "all"))
        self.assertEqual(
            self.execute(client, seed, "Labs with at least one verified reading but no checks."),
            [(1, 8)],
        )

    def test_group_can_require_two_witnesses_on_different_rows(self):
        seed = """SELECT readings.lab, sum(readings.score) FROM readings
                  WHERE readings.phase = 'trial' AND readings.phase = 'final'
                  GROUP BY 1 ORDER BY 1"""
        client = Votes(("some", "all"), ("also", "all"))
        self.assertEqual(
            self.execute(
                client, seed, "Sum every score for labs that have both trials and finals."
            ),
            [(1, 8)],
        )

    def test_two_independent_sets_of_alternatives(self):
        seed = """SELECT readings.lab, readings.score FROM readings
                  WHERE readings.phase='trial' AND readings.score BETWEEN 3 AND 4
                  AND readings.phase='final' AND readings.score > 5
                  AND readings.verified AND readings.lab=1 ORDER BY 1,2"""
        client = Votes(*[("where", arm) for arm in ("A1", "A1", "A2", "A2", "B1", "B2")])
        self.assertEqual(
            self.execute(
                client,
                seed,
                "Trials between 3 and 4 or finals above 5. Also require verified or lab one.",
            ),
            [(1, 3), (1, 6), (4, 9)],
        )

    def test_supplement_only_explicit_list_on_a_previously_bound_field(self):
        seed = "SELECT readings.score FROM readings WHERE readings.phase='trial' ORDER BY 1"
        fields = {"f1": Field("readings", "phase", "VARCHAR")}
        self.assertEqual(
            self.execute(
                Votes(("skip", "all"), ("where", "all")),
                seed,
                "Scores from 'trial' or 'check'.",
                fields=fields,
            ),
            [(-1,), (2,), (3,), (4,)],
        )

    def test_ambiguous_partial_group_and_duplicates_are_rejected(self):
        seed = "SELECT * FROM readings WHERE readings.verified AND readings.score > 0"
        for arm in ("A1", "all"):
            client = Votes(("where", arm), ("where", "all"))
            self.assertFalse(self.propose(client, seed, "Keep verified or positive readings."))

    def test_no_cross_binding_aliases_or_nested_or_untrusted_sources(self):
        seed = "SELECT r.lab FROM readings AS r WHERE r.verified"
        client = Votes(("where", "all"))
        unrelated = "SELECT r.id FROM labs AS r WHERE r.id=2"
        self.assertFalse(self.propose(client, seed, "Either choice.", unrelated))
        self.assertNotIn("r.id", str(client.calls[1:]))
        for sql in (
            "SELECT * FROM readings WHERE EXISTS (SELECT 1 FROM labs WHERE labs.id=readings.lab)",
            "SELECT * FROM unknown_table WHERE unknown_table.id=1",
            "SELECT * FROM readings; DELETE FROM readings",
        ):
            client = Votes()
            self.assertFalse(self.propose(client, sql, "Either choice."))
            self.assertEqual(client.calls, [])
