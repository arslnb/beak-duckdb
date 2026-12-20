"""Test the decision protocol without provider credentials or a reference query."""

from datetime import date
from unittest import TestCase

import duckdb

from beak.general import Planner, Schema
from beak.general.choices import alternatives, ask
from beak.jev import JevError


class Recorded:
    def __init__(self, **answers):
        self.answers = {
            "width": "1",
            "ambiguity": "none",
            "join": "inner",
            "window": "none",
            "set": "none",
            "distinct": "no",
            "having": "no",
            "limit": "no",
            "filters": "0",
            "sorts": "0",
            "out1": "rows",
            "op1": "count",
            "verify": "q0",
            **answers,
        }
        self.calls = []

    def decide(self, state, tasks):
        self.calls.append((state, tasks))
        result = {}
        for k, (_, opts) in tasks.items():
            val = self.answers.get(k, "yes" if k.startswith("t") else next(iter(opts)))
            if val not in opts:
                raise AssertionError((k, val, opts))
            result[k] = {
                "choice": val,
                "probabilities": {opt: float(opt == val) for opt in opts},
                "confidence": 1,
            }
        return result


class ProtocolTests(TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute(
            "create table samples(region varchar, value int); insert into samples values ('should stay local',8),('elsewhere',3)"
        )
        self.schema = Schema.from_connection(self.con)
        self.today = date(2025, 3, 1)

    def decide(self, client, question="How many samples?", choices=None):
        return Planner(self.schema, client=client, today=self.today).decide(question, choices)

    def test_catalog_only(self):
        client = Recorded()
        result = self.decide(client)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.con.execute(result["sql"]).fetchall(), [(2,)])
        self.assertNotIn("should stay local", str(client.calls))
        self.assertIn("verify", client.calls[-1][1])

    def test_clarification(self):
        client = Recorded(ambiguity="aggregate")
        first = self.decide(client)
        self.assertEqual(first["key"], "aggregate")
        self.assertIn("count", first["options"])
        result = self.decide(client, choices={"aggregate": "count"})
        self.assertEqual(result["status"], "ok")
        self.assertIn('"aggregate": "count"', client.calls[-1][0])
        self.assertEqual(
            self.decide(client, choices={"aggregate": "invalid"})["status"], "unsupported"
        )

    def test_review_veto_suppresses_sql(self):
        result = self.decide(Recorded(verify="reject"))
        self.assertEqual(result["status"], "unsupported")
        self.assertNotIn("sql", result)
        attempts = result["decisions"]["attempts"]
        self.assertEqual(attempts[0]["operation"], "relational")
        self.assertTrue(all(step["bound"] > 0 and step["verdict"] == "reject" for step in attempts))

    def test_audit_is_opt_in_and_cannot_override_a_veto(self):
        quiet = Planner(self.schema, client=Recorded(verify="reject"), today=self.today)
        traced = Planner(
            self.schema, client=Recorded(verify="reject"), today=self.today, record_offers=True
        )
        refused = traced.decide("How many samples?")
        self.assertEqual(quiet.decide("How many samples?"), refused)
        self.assertEqual(refused["status"], "unsupported")
        self.assertNotIn("sql", refused)
        self.assertIsNone(quiet.offers)
        self.assertTrue(traced.offers)
        self.assertTrue(all(item["choice"] == "reject" and item["sql"] for item in traced.offers))
        self.assertEqual(quiet.client.calls, traced.client.calls)

    def test_unsupported_shape(self):
        self.assertEqual(self.decide(Recorded(width="many"))["status"], "unsupported")

    def test_user_selects_table(self):
        self.schema = Schema({"alpha": {"v": "INTEGER"}, "beta": {"v": "INTEGER"}}, [])
        client = Recorded(ambiguity="dataset", t0="no", t1="yes")
        result = self.decide(client, choices={"dataset": "beta"})
        self.assertIn('FROM "beta"', result["sql"])

    def test_ranked_alternatives(self):
        votes = {
            "x": {"choice": "a", "probabilities": {"a": 0.8, "b": 0.2}},
            "y": {"choice": "c", "probabilities": {"c": 0.55, "d": 0.45}},
        }
        self.assertEqual(
            [d for v, d in alternatives(votes)], [{}, {"y": "d"}, {"x": "b"}, {"x": "b", "y": "d"}]
        )

    def test_size_retry(self):
        class Tiny(Recorded):
            def decide(self, state, tasks):
                if len(tasks) > 1:
                    raise JevError("Jev request failed (HTTP 413).")
                return super().decide(state, tasks)

        tasks = {str(i): ("choose", {"x": "yes", "y": "no"}) for i in range(6)}
        self.assertEqual(set(ask(Tiny(), "", tasks)), set(tasks))

    def test_dismiss_uncertainty_only_after_independent_support(self):
        self.schema = Schema({"alpha": {"v": "INTEGER"}, "beta": {"v": "INTEGER"}}, [])
        for source, support, status in (
            ("t0", "yes", "ok"),
            ("t1", "yes", "clarify"),
            ("unsure", "yes", "clarify"),
            ("t0", "no", "clarify"),
        ):
            with self.subTest(source=source, support=support):
                client = Recorded(
                    ambiguity="dataset",
                    root="t0",
                    t0="yes",
                    t1="no",
                    confirm=source,
                    support=support,
                )
                result = self.decide(client, "Count entries")
                self.assertEqual(result["status"], status)
                self.assertTrue(any("confirm" in tasks for _, tasks in client.calls))
        override = Recorded(ambiguity="dataset", root="t0", t0="no", t1="yes")
        result = self.decide(override, "Count entries", {"dataset": "beta"})
        self.assertNotIn("confirm", {key for _, tasks in override.calls for key in tasks})
        self.assertIn('FROM "beta"', result["sql"])

    def test_event_vote_can_resolve_weak_confirmation_only_with_support(self):
        self.schema = Schema({"alpha": {"v": "INTEGER"}, "beta": {"v": "INTEGER"}}, [])

        class Split(Recorded):
            def decide(self, state, tasks):
                answers = super().decide(state, tasks)
                if "confirm" in tasks:
                    answers["confirm"] = {
                        "choice": "t1",
                        "probabilities": {"t0": 0.35, "t1": 0.55, "unsure": 0.1},
                    }
                return answers

        for answer, evidence, expected in (
            ("t0", "yes", "ok"),
            ("t1", "yes", "clarify"),
            ("none", "yes", "clarify"),
            ("t0", "no", "clarify"),
        ):
            client = Split(
                ambiguity="dataset",
                root="t0",
                t0="yes",
                t1="no",
                confirm="t1",
                support=evidence,
                source=answer,
            )
            self.assertEqual(self.decide(client, "Count submitted events")["status"], expected)
            self.assertEqual(any("source" in batch for _, batch in client.calls), evidence == "yes")


class FocusedReview(TestCase):
    def test_only_close_veto_with_all_checks_agreeing_can_recover(self):
        class Split(Recorded):
            def decide(self, state, tasks):
                result = super().decide(state, tasks)
                if "verify" in result:
                    result["verify"]["probabilities"].update(q0=0.35, reject=0.65)
                return result

        schema = Schema({"samples": {"id": "INTEGER"}}, [])
        for check in ("population", "restriction", "output", None):
            votes = {"population": "pass", "restriction": "pass", "output": "pass"}
            if check:
                votes[check] = "fail"
            client = Split(verify="reject", **votes)
            planner = Planner(schema, client=client, record_offers=True)
            decision = planner.decide("How many samples?")
            self.assertEqual(decision["status"], "unsupported" if check else "ok")
            self.assertEqual(decision["decisions"]["attempts"][-1]["operation"], "focused_review")
            self.assertEqual(planner.offers[-1]["choice"], "reject" if check else "q0")


class IdentityReduction(TestCase):
    def test_duplicate_observations_reduce_once_per_group_at_verified_grain(self):
        with duckdb.connect() as db:
            db.execute("""
            CREATE TABLE observations(id INTEGER PRIMARY KEY, mass INTEGER);
            CREATE TABLE tags(scope VARCHAR, measurement INTEGER REFERENCES observations(id));
            INSERT INTO observations VALUES (1,6),(2,6),(3,4);
            INSERT INTO tags VALUES ('a',1),('a',1),('a',2),('b',3);
            """)
            schema = Schema.from_connection(db)

            def query(q):
                client = Recorded(
                    width="2",
                    reduce="sum",
                    entity="f0",
                    inner="sum",
                    arg="f1",
                    out1="f2",
                    op1="raw",
                    out2="f1",
                    op2="sum",
                    confirm2="sum",
                    calc2="plain",
                    root="t1",
                    sorts="1",
                    sort1="o1",
                    dir1="asc",
                )
                plan = Planner(schema, client=client).decide(q)
                return db.execute(plan["sql"]).fetchall()

            q = "Sum total mass by scope, counting each observation once per scope."
            self.assertEqual(query(q), [("a", 12), ("b", 4)])
            self.assertEqual(query("Sum total mass for all tags by scope."), [("a", 18), ("b", 4)])


class ComponentReview(TestCase):
    def test_supported_runner_up_requires_each_independent_check(self):
        class Split(Recorded):
            def decide(self, state, tasks):
                result = super().decide(state, tasks)
                if "verify" in result:
                    result["verify"]["probabilities"].update(q0=0.1, reject=0.9)
                return result

        schema = Schema({"signals": {"id": "INTEGER"}}, [])
        for check in ("keys", "dates", "projection", "sort", None):
            picks = dict.fromkeys(("keys", "dates", "projection", "sort"), "pass")
            if check:
                picks[check] = "fail"
            client = Split(verify="reject", **picks)
            planner = Planner(schema, client=client, record_offers=True)
            result = planner.decide("How many signals?")
            self.assertEqual(result["status"], "unsupported" if check else "ok")
            self.assertEqual(result["decisions"]["attempts"][-1]["operation"], "component_review")
            self.assertEqual(planner.offers[-1]["choice"], "reject" if check else "q0")
            self.assertNotIn("Explicit event matches", str(client.calls[-1]))
