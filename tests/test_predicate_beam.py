"""All menus here are synthetic. No records or model access are needed for decoding."""

import unittest
from copy import deepcopy
from datetime import date

from beak.general import calendar_keys, predicate_beam
from beak.general.algebra import Field, Output, Plan, bind
from beak.general.algebra import Test as Restriction
from beak.general.choices import best
from beak.general.literals import Literal
from beak.general.schema import Edge, Schema


def vote(choice, **others):
    return {"choice": choice, "probabilities": {choice: 1 - sum(others.values()), **others}}


def slot(i, lhs, value, op="eq", scope="where", **fields):
    return {
        f"lhs{i}": vote(lhs, **fields),
        f"cmp{i}": vote(op),
        f"val{i}": vote(value),
        f"scope{i}": vote(scope),
    }


class PredicateBeamTest(unittest.TestCase):
    def setUp(self):
        self.edge = Edge("flights", "calendar", (("date_key", "id"),), 1)
        self.schema = Schema(
            {
                "flights": {
                    "distance": "INTEGER",
                    "fuel": "DOUBLE",
                    "date_key": "INTEGER",
                    "event_year": "INTEGER",
                    "port": "VARCHAR",
                    "region": "VARCHAR",
                    "test_flight": "BOOLEAN",
                },
                "calendar": {"id": "INTEGER", "full_date": "DATE"},
            },
            [self.edge],
            unique_keys={"calendar": (("id",),)},
        )
        self.fields = {
            name: Field(table, name, kind)
            for table, columns in self.schema.tables.items()
            for name, kind in columns.items()
        }
        self.values = {
            "code": Literal("Port", "text", "XYZ", quoted=True),
            "flag": Literal("Flag", "bool", "true"),
            "month": Literal("Month", "period", "", date(2024, 2, 1), date(2024, 3, 1)),
            "span": Literal("Years", "period", "", date(2023, 1, 1), date(2025, 1, 1)),
            "amount": Literal("Miles", "number", "120"),
        }

    def decode(self, votes, limit=8, **shape):
        shape["filters"] = str(sum(key.startswith("lhs") for key in votes))
        return list(
            predicate_beam.repairs(
                self.schema,
                shape,
                "flights",
                [(), (self.edge,)],
                self.fields,
                self.values,
                votes,
                limit=limit,
            )
        )

    def test_four_errors_can_be_repaired_together_without_changing_a_valid_slot(self):
        votes = (
            slot(1, "distance", "code", port=0.3)
            | slot(2, "distance", "flag", scope="metric2", test_flight=0.25)
            | slot(3, "region", "month", date_key=0.1)
            | slot(4, "full_date", "amount", "gt", distance=0.2)
            | slot(5, "fuel", "amount", "lt", distance=0.2)
            | slot(6, "port", "absent")
            | {"path": vote("p1"), "rfilter1": vote("both")}
        )
        saved = deepcopy(votes)
        [(chosen, changes)] = self.decode(votes)
        self.assertEqual(votes, saved)
        self.assertEqual(
            changes,
            {"lhs1": "port", "lhs2": "test_flight", "lhs3": "date_key", "lhs4": "distance"},
        )
        self.assertEqual(chosen, best(votes) | changes)
        tests = tuple(
            Restriction(
                self.fields[chosen[f"lhs{i}"]],
                chosen[f"cmp{i}"],
                self.values[chosen[f"val{i}"]],
                chosen[f"scope{i}"],
            )
            for i in range(1, 6)
        )
        outputs = (Output(self.fields["port"]), Output(None, "count"))
        plan = Plan("flights", (self.edge,), outputs, tests)
        [sql] = bind(self.schema, [(calendar_keys.ground(self.schema, plan), changes)])
        self.assertIn("FILTER (WHERE", sql)
        self.assertIn("2024-02-01", sql)
        self.assertIn("2024-03-01", sql)
        self.assertIn("XYZ", sql)

    def test_valid_calendar_lookup_and_real_year_bounds_need_no_repair(self):
        votes = slot(1, "date_key", "month", full_date=0.3) | {"path": vote("p1")}
        self.assertFalse(self.decode(votes))
        self.assertFalse(self.decode(votes | {"path": vote("p0")}))
        self.assertFalse(self.decode(slot(1, "event_year", "span", distance=0.3)))
        self.assertFalse(self.decode(slot(1, "distance", "month", event_year=0.3)))
        votes = slot(1, "distance", "span", event_year=0.3)
        self.assertTrue(self.decode(votes))
        self.assertFalse(self.decode(votes | {"combine": vote("or")}))
        self.assertFalse(self.decode(votes, relation="compare"))

    def test_do_not_cross_anti_join_or_related_population_boundaries(self):
        votes = slot(1, "distance", "month", full_date=0.3) | {"path": vote("p1")}
        self.assertTrue(self.decode(votes))
        self.assertFalse(self.decode(votes, relation="absent"))
        self.assertFalse(self.decode(votes, join="anti"))
        via_lookup = slot(1, "distance", "month", date_key=0.3) | {"path": vote("p1")}
        self.assertFalse(self.decode(via_lookup, join="anti"))

    def test_no_silent_removal_duplicate_substitution_or_unsupported_operator(self):
        votes = slot(1, "fuel", "code", port=0.2) | slot(2, "port", "code")
        self.assertFalse(self.decode(votes))
        votes = slot(1, "fuel", "code", port=0.0) | {"val1": vote("code", absent=0.3, amount=0.1)}
        self.assertFalse(self.decode(votes))
        votes = slot(1, "fuel", "flag", "gt", test_flight=0.3)
        self.assertFalse(self.decode(votes))
        votes["cmp1"] = vote("gt", eq=0.1)
        [(chosen, changes)] = self.decode(votes)
        self.assertEqual(changes, {"lhs1": "test_flight", "cmp1": "eq"})
        self.assertEqual(chosen["val1"], "flag")
        self.assertFalse(self.decode(votes | {"scope1": vote("second")}))

    def test_preserve_compared_column_and_only_repair_the_invalid_side(self):
        votes = slot(1, "port", "field", "lt", fuel=0.3) | {
            "other1": vote("distance", region=0.3),
            "cmp1": vote("lt", gt=0.4),
        }
        [(chosen, changes)] = self.decode(votes)
        self.assertEqual(changes, {"lhs1": "fuel"})
        self.assertEqual(chosen["other1"], "distance")
        self.assertEqual(chosen["cmp1"], "lt")
        self.assertFalse(self.decode(votes | {"lhs1": vote("port")}))

    def test_likely_support_and_limit_and_distinct_projections(self):
        votes = slot(1, "fuel", "code", port=0.1, region=0.3) | {
            "out1": vote("fuel", distance=0.01),
            "out2": vote("fuel", distance=0.2),
            "op1": vote("sum"),
            "op2": vote("sum"),
        }
        [(chosen, changes)] = self.decode(votes, limit=1)
        self.assertEqual(changes, {"lhs1": "region", "out2": "distance"})
        self.assertEqual(chosen["out1"], "fuel")
        self.assertFalse(self.decode(votes | {"lhs1": vote("port")}))
        votes["scope1"] = vote("metric1")
        [(chosen, changes)] = self.decode(votes, limit=1)
        self.assertEqual(changes, {"lhs1": "region"})
        self.assertEqual(chosen["out1"], chosen["out2"])

    def test_collision_with_no_filter_keeps_other_roles_and_base_choices(self):
        picks = {
            "out1": vote("region"),
            "out2": vote("region", port=0.34),
            "out3": vote("distance"),
            "op1": vote("raw"),
            "op2": vote("raw"),
            "op3": vote("avg"),
            "sort1": vote("o2"),
        }
        [(chosen, changes)] = list(predicate_beam.projections(picks))
        self.assertEqual(changes, {"out2": "port"})
        self.assertEqual(chosen, best(picks) | changes)
        self.assertFalse(list(predicate_beam.projections(picks | {"out2": vote("port")})))
        self.assertFalse(list(predicate_beam.projections(picks | {"wslot": vote("1")})))
