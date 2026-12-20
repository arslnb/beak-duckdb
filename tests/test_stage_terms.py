"""Whole-stage repair retains independent hidden keys and a bounded output menu."""

from datetime import date
from unittest import TestCase

import duckdb

from beak.general import Schema, stages
from beak.general.algebra import bind
from tests.test_stages import Ballot


class StageTerms(TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1, "enable_external_access": False})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE obs(species VARCHAR, height INT, weight INT);
            INSERT INTO obs VALUES ('cat', 1, 3), ('cat', 25, 51), ('cat', 11, 20),
                                   ('dog', 7, 8), ('dog', 3, 2), ('dog', 29, 60);
        """)
        self.schema = Schema.from_connection(self.db)

    def run_report(self, request, first):
        final = {
            # Simulate an incorrect display width prediction after the group step.
            "width": "1",
            "main": "stage_1_obs",
            "out0": "stage_1_obs.key_0_species",
            "out1": "stage_1_obs.count_1_rows",
        }
        client = Ballot(
            {"depth": "1", "role0": "group"},
            {
                "keys": "1",
                "metrics": "1",
                "out0": "obs.species",
                "out1": "rows",
                **first,
            },
            final,
        )
        plans = stages.candidates(
            client,
            self.schema,
            {"obs"},
            request,
            request,
            {"sorts": 0, "row_limit": None},
            date(2026, 1, 1),
            refine=True,
        )
        batch = bind(self.schema, plans)
        [sql] = batch
        return self.db.execute(sql).fetchall()

    def test_two_disjoint_intervals_then_group_filter_and_explicit_display(self):
        result = self.run_report(
            "Restrict observations to heights 1–3 or 25–28. Count matching rows per species, "
            "keeping 2–4 inclusive. Show species and count.",
            {
                "testc1": "yes",
                "pc1": '("obs"."height" BETWEEN 1 AND 3 OR "obs"."height" BETWEEN 25 AND 28)',
                "h1": "count(*) BETWEEN 2 AND 4",
            },
        )
        self.assertEqual(result, [("cat", 2)])

    def test_denominator_can_also_be_filtered(self):
        result = self.run_report(
            "Require a height of at least 1 and a weight of more than 2 units per height unit. "
            "Count rows per species. Show species and count.",
            {
                "testc1": "yes",
                "testc2": "yes",
                "pc1": '"obs"."height" >= 1',
                "pc2": '"obs"."weight" > 2 * "obs"."height"',
            },
        )
        self.assertEqual(sorted(result), [("cat", 2), ("dog", 1)])
