"""Whole keys, unmatched children and filters when switching a counting unit."""

import unittest

import duckdb

from beak.general import Schema, identity


class Choose:
    def __init__(self, label):
        self.label = label

    def decide(self, state, tasks):
        result = {}
        for name, (_, options) in tasks.items():
            selected = next(
                (k for k, label in options.items() if label.startswith(self.label)), "keep"
            )
            result[name] = {
                "choice": selected,
                "probabilities": {k: float(k == selected) for k in options},
            }
        return result


class TestCountIdentity(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE pool(id INTEGER PRIMARY KEY);
            CREATE TABLE visits(site INTEGER, badge INTEGER, lane INTEGER, PRIMARY KEY(site, badge));
            CREATE TABLE scores(owner INTEGER, grade INTEGER);
            INSERT INTO pool VALUES (1),(2);
            INSERT INTO visits VALUES (1,9,5),(1,7,5);
            INSERT INTO scores VALUES (1,10),(1,20);
        """)
        self.schema = Schema.from_connection(self.con)
        self.join = " FROM pool LEFT JOIN visits ON pool.id=visits.site LEFT JOIN scores ON pool.id=scores.owner"

    def propose(self, sql, choice):
        return identity.proposals(
            Choose(choice), self.schema, "Question", "Count per group", {sql: 0.2}, {sql: {}}
        )

    def test_composite_key_and_unmatched_child(self):
        query = "SELECT pool.id, count(*)" + self.join + " GROUP BY 1 ORDER BY 1"
        result = self.propose(query, 'count(DISTINCT CASE WHEN "visits".')
        sql = next(iter(result))
        self.assertEqual(self.con.execute(sql).fetchall(), [(1, 2), (2, 0)])

    def test_update_only_one_nested_scope_and_preserve_alias(self):
        query = (
            "WITH x AS (SELECT pool.id, count(*) AS n"
            + self.join
            + " GROUP BY 1 HAVING count(*) > 0) SELECT sum(n), count(*) FROM x"
        )
        sql = next(iter(self.propose(query, 'count("visits"."site")')))
        self.assertEqual(self.con.execute(sql).fetchall(), [(4, 1)])

    def test_preserve_conditional_metric(self):
        query = (
            "SELECT pool.id, count(*) FILTER(WHERE scores.grade > 10)"
            + self.join
            + " GROUP BY 1 ORDER BY 1"
        )
        sql = next(iter(self.propose(query, 'count(DISTINCT CASE WHEN "visits".')))
        self.assertEqual(self.con.execute(sql).fetchall(), [(1, 2), (2, 0)])
        self.assertIn("FILTER", sql)

    def test_skip_if_unchanged(self):
        self.assertFalse(self.propose("SELECT count(*) FROM pool", "keep"))
