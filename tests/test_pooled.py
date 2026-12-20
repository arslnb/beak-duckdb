"""An event union must keep duplicate observations and align lookup roles safely."""

import unittest

import duckdb

from beak.general.algebra import bind_physical, ident
from beak.general.pooled import prepare
from beak.general.schema import Schema
from beak.query import validate_sql


class Select:
    def __init__(self, role="owner"):
        self.role = role

    def decide(self, state, tasks):
        result = {}
        for key, (_, options) in tasks.items():
            if key.startswith("role"):
                value = next((k for k, v in options.items() if self.role in v), "skip")
            else:
                value = "yes"
            result[key] = {"choice": value, "probabilities": {value: 1.0}}
        return result


class UnionTest(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1, "enable_external_access": False})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE labs(lab_id INTEGER PRIMARY KEY, city VARCHAR);
            CREATE TABLE east(e_owner INTEGER REFERENCES labs(lab_id),
                              e_site INTEGER REFERENCES labs(lab_id),
                              e_volume INTEGER,e_rating DECIMAL(9,2), e_observed DATE);
            CREATE TABLE west(w_lab INTEGER REFERENCES labs(lab_id),
                              w_volume INTEGER, w_rating VARCHAR, w_observed DATE);
            INSERT INTO labs VALUES (1,'north'), (2,'south');
            INSERT INTO east VALUES (1,2,17,1.2,'2020-07-01'), (1,2,17,1.2,'2020-07-01');
            INSERT INTO west VALUES (2,12,'ok','2020-07-01');
        """)
        self.schema = Schema.from_connection(self.db)

    def plan(self, role):
        q = "Pool volume across east and west by owner lab city."
        return prepare(Select(role), self.schema, set(self.schema.tables), q, q)

    def test_types_and_roles(self):
        for role, expected in (
            ("owner", [("north", 34), ("south", 12)]),
            ("site", [("south", 46)]),
        ):
            pool = self.plan(role)
            self.assertEqual(pool.sources, ("east", "west"))
            self.assertNotIn("rating", pool.definition)
            [link] = pool.schema.edges
            key = link.pairs[0][0]
            sql = pool.attach(
                f"SELECT city, sum(e_volume) FROM {ident(pool.root)} JOIN labs ON {ident(key)}=labs.lab_id GROUP BY city ORDER BY city"
            )
            self.assertTrue(bind_physical(self.schema, sql))
            validate_sql(self.db, sql, set(self.schema.tables))
            self.assertEqual(self.db.execute(sql).fetchall(), expected)

    def test_unclear_role_never_attaches_both(self):
        pool = self.plan("unknown")
        self.assertFalse(pool.schema.edges)
        self.assertEqual(
            self.db.execute(pool.attach("SELECT count(*) FROM combined_events")).fetchone(), (3,)
        )

    def test_unrelated_requests_skip(self):
        self.assertIsNone(prepare(None, self.schema, set(self.schema.tables), "", "List all labs"))
        self.assertIsNone(prepare(None, self.schema, {"east", "labs"}, "", "Pool across all labs"))

    def test_no_partial_composite_link(self):
        with duckdb.connect() as db:
            db.execute("""
              CREATE TABLE site (lab INT, room INT, primary key(lab,room));
              CREATE TABLE a (lab INT, room INT, n INT, FOREIGN KEY(lab,room) REFERENCES site(lab,room));
              CREATE TABLE b (lab INT, room INT, n INT, FOREIGN KEY(lab,room) REFERENCES site(lab,room));
            """)
            schema = Schema.from_connection(db)
            pool = prepare(Select(), schema, set(schema.tables), "", "Pool across source tables")
            self.assertEqual(len(pool.schema.edges), 1)
            self.assertEqual({b for _, b in pool.schema.edges[0].pairs}, {"lab", "room"})
