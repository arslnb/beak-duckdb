import json
from unittest import TestCase

from beak.general.schema import Edge, Schema
from beak.general.source_review import resolved


def vote(**scores):
    return {"choice": max(scores, key=scores.get), "probabilities": scores}


class Review:
    def __init__(self, weak=None, **answers):
        self.calls = []
        self.weak = weak
        self.answers = {
            "activity": "travelled",
            "records": "runs",
            "clock": "runs.completed_at",
            "quantity": "runs.distance",
        } | answers

    def decide(self, state, tasks):
        self.calls.append((state, tasks))
        result = {}
        for k, (_, options) in tasks.items():
            label = self.answers[k]
            key = next(opt for opt, value in options.items() if value == label) if label else "none"
            if self.weak == k:
                result[k] = vote(**{key: 0.57, "none": 0.43})
            else:
                result[k] = vote(**{key: 1.0})
        return result


class SourceReviewTests(TestCase):
    question = "Maximum distance travelled by station in 2024"

    def setUp(self):
        self.schema = Schema(
            {
                "runs": {
                    "run_id": "INTEGER",
                    "completed_at": "TIMESTAMP",
                    "distance": "DOUBLE",
                    "station": "INTEGER",
                    "serial": "INTEGER",
                },
                "requests": {"requested_at": "DATE", "distance": "DOUBLE", "station": "INTEGER"},
                "stations": {"id": "INTEGER", "city": "VARCHAR"},
            },
            [Edge(t, "stations", (("station", "id"),), 1) for t in ("runs", "requests")],
            terms={("stations", "city"): ("unseen-local-value", "Bristol")},
            unique_keys={"runs": (("serial",),)},
        )
        self.votes = {
            "ambiguity": vote(dataset=1),
            "root": vote(t0=0.95, t1=0.05),
            "t0": vote(yes=0.85, no=0.15),
        }
        self.check = {
            "support": vote(yes=0.42, no=0.58),
            "confirm": vote(t0=0.56, t1=0.36, unsure=0.08),
        }

    def resolve(self, client=None, question=None, **choices):
        request = "Today: 2025-09-07. User report request: " + json.dumps(question or self.question)
        return resolved(client, self.schema, request, choices, self.votes, self.check)

    def test_independent_agreement_on_native_fields(self):
        reviewer = Review()
        self.assertTrue(self.resolve(reviewer))
        [(state, tasks)] = reviewer.calls
        self.assertIn(self.question, state)
        self.assertNotIn("unseen-local-value", str(reviewer.calls))
        self.assertNotIn("0.95", state)
        self.assertEqual(set(tasks), {"activity", "records", "clock", "quantity"})
        self.assertEqual(
            {v for k, v in tasks["quantity"][1].items() if k != "none"},
            {"runs.distance", "requests.distance"},
        )

    def test_row_threshold_and_explicit_time(self):
        self.assertTrue(
            self.resolve(Review(activity="runs"), "How many runs above 15 kilometres last year?")
        )
        self.assertFalse(self.resolve(question="How many runs above 15 days last year?"))

    def test_weak_disagreeing_or_missing_evidence_keeps_clarification(self):
        for key in ("activity", "records", "clock", "quantity"):
            with self.subTest(key=key):
                self.assertFalse(self.resolve(Review(weak=key)))
                self.assertFalse(self.resolve(Review(**{key: None})))
        for evidence in (
            {"records": "requests"},
            {"clock": "requests.requested_at"},
            {"quantity": "requests.distance"},
        ):
            with self.subTest(evidence=evidence):
                self.assertFalse(self.resolve(Review(**evidence)))

    def test_no_vote_for_generic_or_incomplete_requests(self):
        for query in (
            "Count records by year",
            "Total distance by station city in 2024",
            "Total distance for Bristol in 2024",
            "Total distance for 'travelled' by city in 2024",
            "Count events above 5 in 2024",
            "Average distance travelled by station",
            "How many races by city in 2024?",
            "Maximum distance travelled above 2024",
            "Maximum serial by race in 2024",
            "Average distance on requests in 2024",
            "Compare runs and requests by total distance last year",
        ):
            with self.subTest(query=query):
                self.assertFalse(self.resolve(question=query))

    def test_require_differentiator_between_same_event_clocks(self):
        self.schema.tables["requests"] = {"completed_at": "TIMESTAMP", "distance": "DOUBLE"}
        self.assertFalse(self.resolve())
        self.assertTrue(self.resolve(Review(activity="runs"), "Maximum distance for runs in 2024"))

    def test_never_override_user_selection_or_clear_veto(self):
        self.assertFalse(self.resolve(dataset="requests"))
        self.assertFalse(self.resolve(aggregate="max"))
        for key, ballot in (
            ("support", vote(yes=0.04, no=0.96)),
            ("support", vote(yes=0.95, no=0.05)),
            ("confirm", vote(t0=0.28, t1=0.72)),
            ("confirm", vote(t0=0.28, unsure=0.72)),
            ("root", vote(t0=0.6, t1=0.4)),
            ("t0", vote(yes=0.55, no=0.45)),
            ("ambiguity", vote(measure=1)),
        ):
            with self.subTest(key=key):
                ballots = self.check if key in self.check else self.votes
                original = ballots[key]
                ballots[key] = ballot
                self.assertFalse(self.resolve())
                ballots[key] = original
