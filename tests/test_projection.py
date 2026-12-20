"""Final projection edits on a laboratory database, with no reference labels."""

import unittest

import duckdb

from beak.general.algebra import Field
from beak.general.projection import proposals
from beak.general.schema import Schema


class Votes:
    def __init__(self, **picks):
        self.picks = picks

    def decide(self, state, tasks):
        answers = {}
        for key, (_, options) in tasks.items():
            value = self.picks.get(key, next(iter(options)))
            selected = (
                value if value in options else next(k for k, v in options.items() if v == value)
            )
            answers[key] = {
                "choice": selected,
                "probabilities": {k: float(k == selected) for k in options},
            }
        return answers


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE probes (site VARCHAR, mass DOUBLE, region VARCHAR);
            INSERT INTO probes VALUES ('z',4,'N'),('z',8,'N'),('q',5,'S'),('q',30,'W');
        """)
        self.schema = Schema.from_connection(self.con)
        self.fields = {k: Field("probes", k, v) for k, v in self.schema.tables["probes"].items()}

    def repair(self, sql, question, **picks):
        choices = Votes(seed="q0", **picks)
        return proposals(
            choices, self.schema, self.fields, question, question, {sql: 0.4, "select 1": 0.01}
        )

    def test_add_summary_preserves_sorting_limit_and_populations(self):
        query = "SELECT site,sum(mass),count(*) FROM probes WHERE region <> 'W' GROUP BY 1 ORDER BY 2 DESC LIMIT 1"
        [fixed] = self.repair(
            query,
            "Site, total mass, mean mass, count",
            action="add",
            new='avg("probes"."mass")',
            place="3",
        )
        self.assertEqual(self.con.execute(fixed).fetchall(), [("z", 12, 6, 2)])

    def test_extra_output_can_be_removed_from_nested_result(self):
        query = (
            "WITH a AS (SELECT * FROM probes WHERE mass > 6) SELECT site, mass FROM a ORDER BY mass"
        )
        [fixed] = self.repair(
            query, "Show sites with the highest total mass", action="remove", drop="2"
        )
        self.assertEqual(self.con.execute(fixed).fetchall(), [("z",), ("q",)])

    def test_replace_one_aggregate_only(self):
        query = "SELECT site,sum(mass) FROM probes GROUP BY 1 ORDER BY 1"
        [fixed] = self.repair(
            query,
            "Show average mass by site",
            action="replace",
            drop="2",
            new='avg("probes"."mass")',
        )
        self.assertEqual(self.con.execute(fixed).fetchall(), [("q", 17.5), ("z", 6)])

    def test_no_action_or_untrusted_sql_cannot_reach_execution(self):
        self.assertFalse(
            self.repair(
                "SELECT site, count(*) FROM probes GROUP BY 1", "count by site", action="none"
            )
        )
        self.assertFalse(self.repair("SELECT * FROM read_csv('/no')", "mean reading", action="add"))

    def test_ranking_uses_replacement_before_limiting(self):
        query = "SELECT site,sum(mass) FROM probes GROUP BY 1 ORDER BY 2 DESC LIMIT 1"
        self.con.execute("INSERT INTO probes VALUES ('a', 21, 'W'),('a', 21, 'W')")
        [fixed] = self.repair(
            query,
            "Site with highest maximum mass",
            action="replace",
            drop="2",
            new='max("probes"."mass")',
        )
        self.assertEqual(self.con.execute(fixed).fetchall(), [("q", 30)])
        self.assertFalse(
            self.repair(
                query.replace("BY 2", "BY sum(mass)"),
                "Site with highest maximum mass",
                action="replace",
                drop="2",
                new='max("probes"."mass")',
            )
        )

    def test_existing_and_distinct_aggregates_are_not_repeated(self):
        from beak.general.projection import _missing, _node

        for column in ("mass", "probes.mass"):
            node = _node(self.con, f"SELECT count(distinct {column}),sum({column}) FROM probes")
            self.assertEqual(
                _missing(node, self.fields, "total and distinct count"),
                {"m0": 'count("probes"."mass")'},
            )
        node = _node(self.con, "SELECT sum(mass) FILTER (WHERE mass>10) FROM probes")
        self.assertEqual(_missing(node, self.fields, "total"), {"m0": 'sum("probes"."mass")'})
