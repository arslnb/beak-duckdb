"""Search budgets should buy different, relevant SQL proposals."""

import unittest

from beak.general import Planner
from beak.general.algebra import Field, Output, Plan, bind
from beak.general.choices import alternatives
from beak.general.planner import _dependencies, _plans
from beak.general.schema import Schema
from tests.test_general_planner import Recorded


def votes(**probs):
    return {"choice": max(probs, key=probs.get), "probabilities": probs}


class Search(unittest.TestCase):
    def test_uncertain_unused_operands_cannot_starve_other_metrics(self):
        fields = {f"f{i}": Field("t", f"x{i}", "INTEGER") for i in range(1, 8)}
        schema = Schema({"t": {f.column: f.kind for f in fields.values()}}, [])
        distribution = {"limit": votes(no=1.0)}
        for i, key in enumerate(fields, 1):
            distribution.update(
                {
                    f"out{i}": votes(**{key: 1}),
                    f"op{i}": votes(sum=0.70, avg=0.30) if i == 1 else votes(sum=1),
                    f"calc{i}": votes(plain=1),
                    f"rhs{i}": votes(f1=0.51, f2=0.49),
                }
            )
        shape = {
            "width": "7",
            "filters": "0",
            "window": "none",
            "having": "no",
            "set": "none",
            "distinct": "no",
        }
        bound = bind(schema, _plans(schema, shape, "t", [[]], fields, {}, {}, distribution))
        self.assertEqual(len(bound), 2)
        self.assertTrue(any('avg("t"."x1")' in sql for sql in bound))

    def test_dependency_activates_on_non_greedy_parent(self):
        slots = {
            "lhs1": votes(x=0.51, y=0.49),
            "rhs1": votes(x=0.52, y=0.48),
            "calc1": votes(plain=0.7, mul=0.3),
            "val1": votes(absent=0.8, field=0.2),
            "other1": votes(x=0.55, y=0.45),
        }
        dependencies = _dependencies({"width": "1", "filters": "1"}, slots)
        variants = list(alternatives(slots, dependencies=dependencies))
        for selected, changes in variants:
            if selected["val1"] == "absent":
                self.assertFalse(changes.keys() & {"lhs1", "other1"})
            if selected["calc1"] == "plain":
                self.assertNotIn("rhs1", changes)
        self.assertIn({"val1": "field", "other1": "y"}, [changes for _, changes in variants])
        self.assertIn({"calc1": "mul", "rhs1": "y"}, [changes for _, changes in variants])

    def test_seen_after_normalizing_limit_does_not_take_a_slot(self):
        schema = Schema({"t": {f"k{i}": "INTEGER" for i in range(10)}}, [])
        plans = [
            (Plan("t", (), (Output(Field("t", col, kind)),), limit=17), idx)
            for idx, (col, kind) in enumerate(schema.tables["t"].items())
        ]
        seen = set(bind(schema, plans, 8, row_limit=3))
        remaining = bind(schema, plans, max_plans=2, row_limit=3, exclude=seen)
        self.assertEqual(list(remaining.values()), [8, 9])
        self.assertFalse(seen.intersection(remaining))


class Uncertain(Recorded):
    """Three fields and three aggregates give nine possible single-column reports."""

    def __init__(self, approve=None):
        super().__init__(out1="f0", op1="sum", calc1="plain", rhs1="none")
        self.approve = approve

    def decide(self, state, tasks):
        if "verify" in tasks:
            candidates = tasks["verify"][1]
            self.answers["verify"] = next(
                (key for key, sql in candidates.items() if sql == self.approve), "reject"
            )
        answer = super().decide(state, tasks)
        for key in ("out1", "op1", "confirm1"):
            if key in answer:
                opts = ("f0", "f1", "f2") if key == "out1" else ("sum", "avg", "max")
                probs = dict.fromkeys(tasks[key][1], 0.0)
                probs.update(zip(opts, (0.40, 0.35, 0.25)))
                answer[key] = votes(**probs)
        return answer


class Retry(unittest.TestCase):
    def setUp(self):
        self.schema = Schema({"samples": {x: "INTEGER" for x in "abc"}}, [])
        self.fields = {f"f{i}": Field("samples", x, "INTEGER") for i, x in enumerate("abc")}
        self.question = "What is the total for a?"
        self.client = Uncertain()
        self.planner = Planner(self.schema, client=self.client, record_offers=True)

    def native(self):
        shape = dict(self.client.answers, row_limit=None)
        return self.planner._native(
            self.schema,
            {"samples"},
            "samples",
            self.question,
            self.question,
            shape,
            [[]],
            self.fields,
        )

    def test_reuse_votes_and_skip_candidates_already_reviewed(self):
        initial, _, expand = self.native()
        calls = len(self.client.calls)
        self.assertEqual(len(initial), 7)
        (retry,) = expand(initial)
        self.assertEqual(len(retry), 2)
        self.assertFalse(set(initial) & set(retry))
        previous, last = retry
        (fresh,) = expand(set(initial) | {previous})
        self.assertEqual(list(fresh), [last])
        self.assertEqual(len(self.client.calls), calls)

    def test_immediate_success_skips_retries(self):
        initial, _, _ = self.native()
        self.client.approve = next(iter(initial))
        result = self.planner.decide(self.question)
        self.assertEqual(result["sql"], self.client.approve)
        self.assertEqual(len(self.planner.offers), 1)

    def test_final_veto_still_withholds_sql(self):
        result = self.planner.decide(self.question)
        self.assertEqual(result["status"], "unsupported")
        self.assertNotIn("sql", result)
        self.assertEqual(result["decisions"]["attempts"][-1]["operation"], "expanded")
        self.assertEqual(self.planner.offers[-1]["choice"], "reject")

    def test_retry_requires_explicit_approval(self):
        initial, _, expand = self.native()
        (retry,) = expand(initial)
        self.client.approve = list(retry)[-1]
        result = self.planner.decide(self.question)
        self.assertEqual(result["sql"], self.client.approve)
        self.assertEqual(result["decisions"]["attempts"][-1]["operation"], "expanded")
        self.assertTrue(all(batch["choice"] == "reject" for batch in self.planner.offers[:-1]))
        self.assertEqual(self.planner.offers[-1]["choice"], "q1")
