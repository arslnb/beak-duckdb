"""Check whole-group tests with duplicate and out-of-window events."""

import unittest

import duckdb

from beak.general import Schema, group_gate
from beak.general.algebra import Field
from beak.general.schema import Edge
from tests.test_general_planner import Recorded


class GateTests(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE visits(site INTEGER, curator INTEGER, points INTEGER, visible BOOLEAN);
            INSERT INTO visits VALUES
              (1, 40, 1, true), (1, 41, 30, false), (1, 40, 3, true),
              (2, 37, 5, true), (2, 37, 7, true), (2, NULL, 4, false),
              (3, 42, 2, true), (3, 48, 8, false), (3, NULL, 6, true);
            CREATE TABLE warnings(site INTEGER, reason VARCHAR);
            INSERT INTO warnings VALUES (1,'A'), (1,'B'), (2,'A'), (NULL,'Z')
        """)
        self.schema = Schema.from_connection(self.con)
        self.fields = {"f0": Field("visits", "site", "INTEGER")}
        self.seed = (
            "SELECT v.site,sum(v.points) FROM visits v WHERE v.visible GROUP BY 1 ORDER BY 1"
        )

    def generate(self, question, seed=None, **votes):
        seed = seed or self.seed
        client = Recorded(
            **(
                {
                    "identity": "k0",
                    "attribute": "a1",
                    "rule": "ge2",
                    "polarity": "keep",
                    "witness": "none",
                    "report": "q0",
                }
                | votes
            )
        )
        result = group_gate.proposals(
            client, self.schema, self.fields, question, question, {seed: 0.61}, {seed: {}}
        )
        return result, client

    def run_gate(self, *args, **kwargs):
        result, _ = self.generate(*args, **kwargs)
        self.assertEqual(len(result), 1)
        return self.con.execute(next(iter(result))).fetchall()

    def test_qualification_uses_all_rows_but_only_visible_rows_are_reported(self):
        question = "Visible points by site for sites with at least two distinct curators."
        self.assertEqual(self.run_gate(question), [(1, 4), (3, 8)])
        self.assertEqual(
            self.run_gate("Exclude sites with multiple curators.", polarity="exclude"), [(2, 12)]
        )

    def test_alternative_member_is_relative_to_current_row(self):
        # NULL cannot be compared to the witness even when its group has two curators.
        seed = self.seed.replace("visits v", "visits _member").replace("v.", "_member.")
        self.assertEqual(
            self.run_gate(
                "Another visit to the same site by a different curator.", seed, rule="peer"
            ),
            [(1, 4), (3, 2)],
        )

    def test_presence_drops_multiplying_join_and_absence_ignores_null_witness(self):
        seed = self.seed.replace(" WHERE", " JOIN warnings w ON w.site=v.site WHERE")
        self.assertEqual(
            self.run_gate(
                "More than one distinct curator and at least one warning.",
                seed,
                rule="gt1",
                witness="present0",
            ),
            [(1, 4)],
        )
        self.assertEqual(
            self.run_gate("Multiple curators and no warnings.", seed, witness="absent0"), [(3, 8)]
        )

    def test_report_filters_stay_parenthesized(self):
        seed = self.seed.replace("v.visible", "v.visible OR v.points > 20")
        self.assertEqual(
            self.run_gate("Exactly two distinct curators.", seed, rule="eq2"), [(1, 34), (3, 8)]
        )

    def test_existing_distinct_having_moves_but_unrelated_having_stays(self):
        seed = self.seed.replace(
            "ORDER BY", "HAVING count(DISTINCT v.curator)>=2 AND sum(v.points)>5 ORDER BY"
        )
        self.assertEqual(
            self.run_gate("Sites with at least two different curators.", seed), [(3, 8)]
        )

    def test_qualified_composite_key_uses_every_component(self):
        self.con.execute("""
            CREATE TABLE notes(place INTEGER, editor INTEGER);
            INSERT INTO notes VALUES (1,40), (3,48)
        """)
        self.schema = Schema.from_connection(self.con)
        self.schema.edges = [
            Edge("visits", "notes", (("site", "place"), ("curator", "editor")), 1.0)
        ]
        self.assertEqual(
            self.run_gate(
                "Multiple distinct point values per site and curator pair with matching notes.",
                identity="k4",
                attribute="a2",
                witness="present0",
            ),
            [(1, 4)],
        )

    def test_declines_unsupported_or_ambiguous_edits(self):
        result, client = self.generate("Count distinct sites.")
        self.assertEqual((result, client.calls), ({}, []))
        result, _ = self.generate("Multiple curators.", attribute="a0")
        self.assertFalse(result)
        seed = "SELECT w.reason FROM visits v JOIN warnings w ON w.site=v.site"
        self.assertFalse(
            self.generate("Multiple curators and some warning.", seed, witness="present0")[0]
        )
        seed = "SELECT v.site FROM visits v JOIN warnings w ON w.site=v.site AND w.reason='A'"
        self.assertFalse(
            self.generate("Multiple curators and some warning.", seed, witness="present0")[0]
        )
        self.assertFalse(self.generate("Multiple curators.", self.seed + "; DELETE FROM visits")[0])
