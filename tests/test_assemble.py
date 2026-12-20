"""Recombine typed SQL components without seeing data or writing SQL through Jev."""

import unittest

import duckdb

from beak.general.algebra import bind
from beak.general.assemble import candidates
from beak.general.schema import Schema


class Pick:
    def __init__(self, picks):
        self.picks = picks
        self.sent = []

    def decide(self, state, tasks):
        self.sent.append((state, tasks))
        votes = {}
        for key, (_, opts) in tasks.items():
            target = self.picks.get(key, "")
            answer = next(k for k, label in opts.items() if target in label)
            votes[key] = {"choice": answer, "probabilities": {k: float(k == answer) for k in opts}}
        return votes


class AssembleTest(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""
        CREATE TABLE traces(lab VARCHAR, noise INTEGER, ok BOOLEAN);
        INSERT INTO traces VALUES ('silent',1,false),('east',1,true),
            ('east',3,true),('west',5,true),('west',3,true),('north',9,false);
        """)
        self.schema = Schema.from_connection(self.con)

    def proposals(self, queries, **picks):
        self.client = Pick(picks)
        return bind(
            self.schema,
            candidates(
                self.client, self.schema, "traces", [[]], "Summarize", "Summarize", {}, queries
            ),
        )

    def test_projection_keeps_its_grouping_when_moving_conditions(self):
        queries = [
            "SELECT lab, avg(noise) FROM traces WHERE noise >= 3 GROUP BY 1",
            "SELECT lab, count(*) FROM traces WHERE ok GROUP BY 1 HAVING count(*) >= 2",
        ]
        [sql] = self.proposals(
            queries, project="avg", where="WHERE ok", having="count", s1="2 DESC"
        )
        self.assertEqual(self.con.execute(sql).fetchall(), [("west", 4.0), ("east", 2.0)])
        self.assertNotIn("silent", repr(self.client.sent))

    def test_keeps_literal_contents_and_all_boolean_operators(self):
        queries = [
            "SELECT DISTINCT lab FROM traces",
            """SELECT noise FROM traces WHERE (ok AND noise < 5) OR lab = 'WHERE a; SELECT --'""",
        ]
        [sql] = self.proposals(queries, project="DISTINCT", where="WHERE", s1="1 ASC")
        self.assertIn("'WHERE a; SELECT --'", sql)
        self.assertEqual(self.con.execute(sql).fetchall(), [("east",), ("west",)])

    def test_drop_incompatible_group_and_column_combinations(self):
        result = self.proposals(
            [
                "SELECT count(*) FROM traces",
                "SELECT lab FROM traces GROUP BY lab HAVING lab IS NOT NULL",
            ],
            project="count",
            having="lab",
        )
        self.assertFalse(result)

    def test_unsafe_or_unscoped_inputs_never_enter_menu(self):
        result = self.proposals(
            [
                "SELECT * FROM nowhere",
                "SELECT 1; DROP TABLE traces",
                "SELECT * FROM read_csv('x')",
                "WITH tmp AS (SELECT * FROM traces) SELECT * FROM tmp",
                "SELECT * FROM (SELECT * FROM traces) a",
            ]
        )
        self.assertFalse(result)
        self.assertFalse(self.client.sent)
