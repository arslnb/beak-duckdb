"""Event support uses the request and catalog metadata, never sample answers."""

import json
import unittest
from copy import deepcopy

from beak.general.schema import Edge, Schema
from beak.general.source_support import resolved


def vote(**weights):
    return {"choice": max(weights, key=weights.get), "probabilities": weights}


class Review:
    def __init__(self, event="travelled", source="runs", certainty=1.0):
        self.event = event
        self.source = source
        self.certainty = certainty
        self.calls = []

    def decide(self, state, tasks):
        self.calls.append((state, tasks))
        events = tasks["event"][1]
        profiles = tasks["profile"][1]
        event = next((k for k, label in events.items() if label == self.event), "none")
        source = next(
            (k for k, label in profiles.items() if label.startswith(self.source + " ")), "none"
        )
        return {
            "event": vote(**{event: 1.0}),
            "profile": vote(**{source: self.certainty, "none": 1 - self.certainty})
            if source != "none"
            else vote(none=1),
        }


class SourceSupportTest(unittest.TestCase):
    def setUp(self):
        self.question = "Maximum distance travelled by station city in 2024"
        self.schema = Schema(
            {
                "stations": {"id": "INTEGER", "city": "VARCHAR"},
                "applications": {
                    "applied_on": "DATE",
                    "distance": "DOUBLE",
                    "station_id": "INTEGER",
                },
                "runs": {
                    "departed_on": "DATE",
                    "finished_on": "DATE",
                    "distance": "DOUBLE",
                    "station_id": "INTEGER",
                    "serial": "INTEGER",
                },
            },
            [Edge(t, "stations", (("station_id", "id"),), 1.0) for t in ("applications", "runs")],
            unique_keys={"runs": (("serial",),)},
            terms={("stations", "city"): ("Inverness", "private-term")},
        )
        self.votes = {
            "ambiguity": vote(dataset=1),
            "root": vote(t0=0.02, t1=0.04, t2=0.94),
            "t0": vote(yes=0.9, no=0.1),
            "t1": vote(yes=0.02, no=0.98),
            "t2": vote(yes=0.9, no=0.1),
        }
        self.check = {
            "support": vote(yes=0.36, no=0.64),
            "confirm": vote(t0=0.03, t1=0.24, t2=0.61, unsure=0.12),
        }

    def resolve(self, client=None, question=None, **choices):
        request = "Private context.\nToday: 2025-01-01. User report request: " + json.dumps(
            question or self.question
        )
        return resolved(client, self.schema, request, choices, self.votes, self.check)

    def test_profile_combines_normalized_event_evidence_without_exposing_values(self):
        original = deepcopy((self.schema, self.votes, self.check))
        client = Review()
        self.assertTrue(self.resolve(client))
        [(state, tasks)] = client.calls
        self.assertEqual(set(tasks["profile"][1]), {"none", "t1", "t2"})
        self.assertIn("departed_on", tasks["profile"][1]["t2"])
        self.assertIn("finished_on", tasks["profile"][1]["t2"])
        for clue in ("serial", "station_id", "private-term", "Private context", "0.94"):
            self.assertNotIn(clue, state + str(tasks))
        self.assertEqual(original, (self.schema, self.votes, self.check))

    def test_native_threshold_and_time_can_ground_counting_dates(self):
        question = (
            "Consider runs of at least 15 kilometres across both years. "
            "Group by station city and give the number of distinct departure dates."
        )
        self.assertTrue(self.resolve(Review(event="runs"), question))

    def test_incomplete_or_ambiguous_requests_do_not_even_trigger_review(self):
        for question in (
            "Count records by year.",
            "Daily record count for April 2024.",
            "How many records did we have from 2022 through 2024?",
            "How many journeys by station city in Inverness?",
            "Total distance by station city in 2024.",
            "How many journeys by distance in 2024?",
            "How many trips per station with at least 4 records in 2024?",
            "Maximum distance for 'travelled' by station city in 2024.",
            "Maximum distance for Inverness in 2024.",
            "Maximum distance travelled above 2024.",
            "Maximum serial on runs in 2024.",
            "How many trips of at least 5 days in 2024?",
            "Show the average distance of runs or applications in 2024.",
            "Compare runs and applications by total distance in 2024.",
            "Average distance for applications in 2024.",
        ):
            with self.subTest(question=question):
                self.assertFalse(self.resolve(question=question))

    def test_never_switch_root_or_override_user_choices(self):
        self.assertFalse(self.resolve(Review(source="applications")))
        self.assertFalse(self.resolve(Review(source="ambiguous")))
        self.assertFalse(self.resolve(Review(event="unclear")))
        self.assertFalse(self.resolve(Review(certainty=0.73)))
        self.assertFalse(self.resolve(dataset="applications"))
        self.assertFalse(self.resolve(aggregate="max"))

    def test_competing_evidence_or_an_explicit_veto_preserves_the_clarification(self):
        for slot, ballot in (
            ("ambiguity", vote(aggregate=1)),
            ("root", vote(t1=0.4, t2=0.6)),
            ("t2", vote(yes=0.5, no=0.5)),
            ("t1", vote(yes=0.8, no=0.2)),
            ("confirm", vote(t1=0.71, t2=0.29)),
            ("confirm", vote(unsure=0.8, t2=0.2)),
            ("support", vote(yes=0.01, no=0.99)),
        ):
            with self.subTest(slot=slot):
                target = self.check if slot in self.check else self.votes
                saved = target[slot]
                target[slot] = ballot
                self.assertFalse(self.resolve())
                target[slot] = saved

    def test_identical_event_clocks_require_a_named_source(self):
        self.schema.tables["applications"] = self.schema.tables["runs"].copy()
        self.assertFalse(self.resolve())
        self.assertTrue(self.resolve(Review(event="runs"), "Average distance of runs in 2024"))
