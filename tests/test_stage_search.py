from datetime import date
from unittest import TestCase

import duckdb

from beak.general import Schema, stage_search, stages
from beak.general.algebra import bind
from tests.test_stages import Ballot


class BranchingBallot(Ballot):
    def decide(self, state, tasks):
        if "fork" in tasks:
            self.calls += 1
            labels = tasks["fork"][1]
            selected = next(
                k for k, v in labels.items() if "Change flights.route to flights.pilot" in v
            )
            return {"fork": {"choice": selected}}
        # The simulated provider initially prefers the wrong grouping unit.
        if "Compute ONLY intermediate" in state and "keys" not in tasks:
            self.step = 1
        if "Build the final display" in state:
            self.step = 2
            if "main" in tasks:
                self.step -= 1
            if "out0" in tasks:
                self.steps[2]["out0"] = next(v for v in tasks["out0"][1].values() if ".sum_" in v)
        result = super().decide(state, tasks)
        if self.step == 1 and "out0" in tasks:
            result["out0"]["probabilities"].update(c0=0.35, c1=0.65)
        return result


class StageRevisionTests(TestCase):
    def test_revision_rebuilds_dependent_scope_only_and_preserves_votes(self):
        client = BranchingBallot(
            {"depth": "1", "role0": "group"},
            {
                "keys": "1",
                "metrics": "1",
                "out0": "flights.route",
                "out1": "flights.hours",
                "e1": 'sum("flights"."hours")',
            },
            {"main": "stage_1_flights", "width": "1", "e0": 'avg("stage_1_flights"."sum_1_hours")'},
        )
        route = stage_search.Route(client)
        with duckdb.connect() as con:
            con.execute("CREATE TABLE flights(pilot INT, route INT, hours INT)")
            con.execute("INSERT INTO flights VALUES (1,4,5),(2,4,3)")
            schema = Schema.from_connection(con)

            def plan():
                q = "Average of total hours per pilot"
                return next(
                    iter(
                        bind(
                            schema,
                            stages.candidates(
                                route,
                                schema,
                                set(schema.tables),
                                q,
                                q,
                                {"sorts": 0, "row_limit": None},
                                date(2023, 1, 1),
                            ),
                        )
                    )
                )

            original = plan()
            self.assertEqual(con.execute(original).fetchall(), [(8,)])
            self.assertIn('"flights"."route" AS "key_0_route"', original)
            prior_calls = client.calls
            self.assertEqual(original, plan())
            self.assertEqual(client.calls, prior_calls)
            edits = list(route.explore("Per pilot", original))
            self.assertEqual(len(edits), 1)
            fixed = plan()
            self.assertIn('"flights"."pilot" AS "key_0_pilot"', fixed)
            self.assertEqual(con.execute(fixed).fetchall(), [(4,)])
            self.assertLess(client.calls - prior_calls - 1, prior_calls)
            self.assertTrue(
                any(r.get("out0", {}).get("choice") == "c1" for r in route.seen.values())
            )

    def test_no_alternative_means_no_new_call(self):
        route = stage_search.Route(None)
        votes = {"key": {"choice": "a", "probabilities": {"a": 1.0, "b": 0.0}}}
        route.select(votes, {"key": ("Which grouping?", {"a": "x", "b": "y"})}, 1, "columns")
        self.assertEqual(list(route.explore("request", "query")), [])
