"""Request-local event joins on synthetic instrumentation logs."""

import unittest

import duckdb

from beak.general.algebra import Field, Output, Plan, bind
from beak.general.event_links import additional
from beak.general.schema import Schema

PAIR = ("captures", "detections")
ALL = (*PAIR, "reviews")
KEYS = (("device_id", "device_id"), ("pulse_no", "pulse_no"))
MATCH = "Match captures to detections by device ID and pulse number."


class Choice:
    def __init__(self, answer):
        self.answer = answer
        self.offers = []

    def decide(self, state, tasks):
        self.offers.append(tasks["event_link"][1])
        return {"event_link": {"choice": self.answer}}


class EventLinksTest(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE devices(id INTEGER PRIMARY KEY, label VARCHAR);
            CREATE TABLE captures(cid INTEGER PRIMARY KEY, device_id INTEGER REFERENCES devices(id),
                                  pulse_no INTEGER, batch INTEGER);
            CREATE TABLE detections(did INTEGER PRIMARY KEY, device_id INTEGER REFERENCES devices(id),
                                    pulse_no BIGINT, batch INTEGER);
            CREATE TABLE reviews(rid INTEGER PRIMARY KEY, device_id INTEGER REFERENCES devices(id),
                                 pulse_no INTEGER, batch INTEGER);
            INSERT INTO devices VALUES (1, 'Blue'), (2, 'Red');
            INSERT INTO captures VALUES (1,1,1,10), (2,1,2,11), (3,2,1,12), (4,1,NULL,13);
            INSERT INTO detections VALUES (101,1,1,20), (102,1,2,21), (103,2,1,22),
                                          (104,1,1,23), (105,1,NULL,24);
            INSERT INTO reviews VALUES (201,1,1,21), (202,2,1,22);
        """)
        self.schema = Schema.from_connection(self.con)

    def check_rows(self, question, tables, root, fields, expected, client=None):
        [tree] = additional(client, self.schema, tables, root, question, question)
        output = tuple(Output(Field(t, c, self.schema.tables[t][c])) for t, c in fields)
        order = tuple((i + 1, False) for i in range(len(output)))
        plan = Plan(root, tuple(tree), output, order=order)
        self.assertEqual(bind(self.schema, [(plan, "candidate")]), {plan.sql(): "candidate"})
        self.assertEqual(self.con.execute(plan.sql()).fetchall(), expected, plan.sql())
        return tree

    def test_shared_lookup_does_not_replace_composite_keys(self):
        before = self.schema.trees("captures", PAIR)
        self.assertTrue(any(e.right == "devices" for tree in before for e in tree))
        [link] = self.check_rows(
            MATCH,
            PAIR,
            "captures",
            [("captures", "cid"), ("detections", "did")],
            [(1, 101), (1, 104), (2, 102), (3, 103)],
        )
        self.assertEqual(link.pairs, KEYS)
        self.assertEqual(self.schema.trees("captures", PAIR), before)

    def test_passive_and_ordered_wording(self):
        question = (
            "List captures matched with detections by device ID and pulse number, sorted by batch."
        )
        [[link]] = additional(None, self.schema, PAIR, "captures", {}, question)
        self.assertEqual(link.pairs, KEYS)

    def test_three_named_tables_rerooted(self):
        tree = self.check_rows(
            "Join captures, detections, and reviews using both device and pulse number, then show IDs.",
            ALL,
            "reviews",
            [("captures", "cid"), ("detections", "did"), ("reviews", "rid")],
            [(1, 101, 201), (1, 104, 201), (3, 103, 202)],
        )
        self.assertEqual(tree[0].left, "reviews")
        self.assertEqual([e.pairs for e in tree], [KEYS, KEYS])

    def test_different_components_for_each_pair(self):
        tree = self.check_rows(
            "Match captures and detections by device ID and pulse number "
            "and link detections to reviews on device ID and batch.",
            ALL,
            "captures",
            [("captures", "cid"), ("detections", "did"), ("reviews", "rid")],
            [(2, 102, 201), (3, 103, 202)],
        )
        self.assertEqual(tree[1].left, "detections")
        self.assertEqual(tree[1].pairs, (KEYS[0], ("batch", "batch")))

    def test_extra_selected_lookup_uses_verified_key(self):
        tree = self.check_rows(
            MATCH,
            (*PAIR, "devices"),
            "devices",
            [("devices", "label"), ("detections", "did")],
            [("Blue", 101), ("Blue", 102), ("Blue", 104), ("Red", 103)],
            Choice("p0"),
        )
        self.assertTrue(self.schema.is_lookup(tree[0].reverse()))
        self.assertEqual(tree[1].pairs, KEYS)

    def test_strict_trigger_skips_unrequested_or_partial_joins_without_calls(self):
        for question in (
            "Count captures and detections by device ID and pulse number.",
            "Show 'match captures and detections by device ID and pulse number'.",
            "Do not " + MATCH,
            "Match captures or detections by device ID and pulse number.",
            "Match captures with no detections by device ID and pulse number.",
            "Match captures to detections by device ID.",
            "Match captures to detections by device ID or pulse number.",
            "Match captures to detections by device ID and device.",
            "Match captures to detections by device ID and pulse number and missing.",
            "Join captures, detections and reviews by device ID and pulse number.",
            "Join captures, detections and unknowns by device ID and pulse number.",
            "Match captures to detections by device ID and pulse number and",
            "Match captures to detections by device ID and pulse number and 'confidential'.",
            "Match captures to detections by device ID and pulse number > 10.",
            "Match captures to detections by device ID and pulse number and batch or label.",
        ):
            with self.subTest(question=question):
                self.assertEqual(additional(None, self.schema, PAIR, "captures", {}, question), [])
        self.assertEqual(additional(None, self.schema, ALL, "captures", {}, MATCH), [])

    def test_namespace_prefixes_aliases_and_type_check(self):
        schema = Schema(
            {
                "fact_uploads": {
                    "u_run_key": "INTEGER",
                    "u_unit_number": "BIGINT",
                    "u_flag": "BOOLEAN",
                },
                "fact_downloads": {
                    "d_run_id": "BIGINT",
                    "d_unit_no": "INTEGER",
                    "d_flag": "BOOLEAN",
                },
            },
            [],
        )
        question = "For uploads and downloads, match on run ID and unit number."
        args = (None, schema, schema.tables, "fact_uploads", {}, question)
        [[edge]] = additional(*args)
        self.assertEqual(edge.pairs, (("u_run_key", "d_run_id"), ("u_unit_number", "d_unit_no")))
        schema.tables["fact_downloads"]["d_run_id"] = "VARCHAR"
        self.assertEqual(additional(*args), [])

    def test_only_ambiguous_eligible_options_reach_choice(self):
        schema = Schema(
            {
                "inbound": {"ticket_id": "INTEGER", "ticket_key": "INTEGER", "lane": "INTEGER"},
                "outbound": {"ticket_id": "INTEGER", "lane": "INTEGER"},
            },
            [],
        )
        args = (
            schema,
            schema.tables,
            "inbound",
            {},
            "Pair inbound and outbound by ticket and lane",
        )
        client = Choice("p1")
        [[edge]] = additional(client, *args)
        self.assertEqual(edge.pairs, (("ticket_key", "ticket_id"), ("lane", "lane")))
        self.assertEqual([set(offer) for offer in client.offers], [{"none", "p0", "p1"}])
        for answer in ("none", "unsupported"):
            self.assertEqual(additional(Choice(answer), *args), [])
