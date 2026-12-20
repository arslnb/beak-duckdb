"""Model-independent scope tests on a fictional visitor and event database."""

from copy import deepcopy
from unittest import TestCase

from beak.general.algebra import Field
from beak.general.predicate_scope import variants


class Model:
    def __init__(self, *picks):
        self.picks = picks

    def decide(self, state, tasks):
        return {
            key: {"choice": pick, "probabilities": {pick: 1.0}}
            for key, pick in zip(tasks, self.picks, strict=True)
        }


class Scopes(TestCase):
    def setUp(self):
        self.scopes = {"outer": "visitors", "A": "visits", "B": "exhibits"}
        self.fields = {
            "area": Field("places", "zone", "VARCHAR"),
            "day": Field("cycles", "date", "DATE"),
            "fiscal": Field("cycles", "fiscal_year", "INTEGER"),
            "closed": Field("cycles", "closed_on", "DATE"),
        }
        self.zone = '"places"."zone" = \'West\''
        self.day = (
            """"cycles"."date" >= DATE '2025-03-01' AND "cycles"."date" < DATE '2025-04-01'"""
        )
        self.fiscal = '"cycles"."fiscal_year" = 2025'

    def proposals(self, tests, *choices):
        tasks, votes = {}, {}
        restrictions = {s: {} for s in self.scopes}
        for scope, field, sql in tests:
            key = scope + "_where_" + field
            restrictions[scope][key] = self.fields[field].table
            tasks[key] = ("", {"no": "Not needed", "yes": sql})
            votes[key] = {"choice": "yes", "probabilities": {"yes": 1.0, "no": 0.0}}
        original = deepcopy(votes)
        result = [
            a
            for a, _ in variants(
                Model(*choices), "", self.scopes, restrictions, self.fields, tasks, votes
            )
        ]
        self.assertEqual(votes, original)
        return result

    def test_only_confirmed_owners_retain_the_lookup(self):
        tests = [(s, "area", self.zone) for s in self.scopes]
        self.assertFalse(self.proposals(tests, "all"))
        [entity] = self.proposals(tests, "entity")
        self.assertEqual(list(entity.values()), ["yes", "no", "no"])
        [events] = self.proposals(tests, "events")
        self.assertEqual(list(events.values()), ["no", "yes", "yes"])
        self.assertFalse(self.proposals(tests[1:]))

    def test_ownership_and_date_selection_apply_together(self):
        tests = [
            ("outer", "area", self.zone),
            ("B", "area", self.zone),
            ("A", "day", self.day),
            ("A", "fiscal", self.fiscal),
        ]
        [picked] = self.proposals(tests, "entity", "only0")
        self.assertEqual(list(picked.values()), ["yes", "no", "yes", "no"])
        self.assertFalse(self.proposals(tests, "all", "all"))

    def test_independent_clocks_and_categories_are_left_alone(self):
        tests = [
            ("outer", "area", self.zone),
            ("A", "area", self.zone.replace("West", "East")),
            ("A", "day", self.day),
            ("A", "closed", self.day.replace("date", "closed_on")),
        ]
        self.assertFalse(self.proposals(tests))

    def test_collective_calendar_vote_preserves_other_roles(self):
        from beak.general.predicate_scope import calendar_roles
        from beak.general.schema import Edge, Schema

        owners = ["visits", "exhibits"]
        tables = {owner: {"started_id": "INT", "closed_id": "INT"} for owner in owners}
        tables["cycles"] = {"id": "INT", "instant": "DATE"}
        edges = [Edge(t, "cycles", ((col, "id"),), 1.0) for t in owners for col in tables[t]]
        schema = Schema(tables, edges)
        links = {(owner, "cycles"): [e for e in edges if e.left == owner] for owner in owners}
        roles = {
            ("A", ("visits", "cycles")): "a",
            ("B", ("exhibits", "cycles")): "b",
            ("B", ("exhibits", "visitors")): "organizer",
        }
        active = {"A": {"p1": "cycles"}, "B": {"p2": "cycles"}}
        votes = {
            k: {"choice": v} for k, v in {"a": "0", "b": "1", "p1": "yes", "p2": "yes"}.items()
        }
        args = ("Use start dates throughout", schema, self.scopes, roles, links, active, votes)
        self.assertEqual(calendar_roles(Model("r0"), *args), {"b": "0"})
        self.assertEqual(calendar_roles(Model("keep"), *args), {})
        votes["p1"]["choice"] = "no"
        self.assertEqual(calendar_roles(None, *args), {})
