"""Local cardinality evidence is optional and must cover the entire relation."""

from unittest import TestCase

import duckdb

from beak.general import Schema
from beak.general.algebra import Field, Output, Plan
from beak.general.report import Report
from beak.general.schema import Edge
from beak.general.summaries import Summary, virtual_schema


class IndexedLookups(TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE depots(depot_id INTEGER, sector VARCHAR);
            CREATE TABLE lifts(depot_id INTEGER, packages INTEGER);
            INSERT INTO lifts VALUES (10, 6),(10, 2),(20, 9);
        """)
        self.schema = Schema.from_connection(self.con)
        (self.edge,) = self.schema.edges

    def test_lookups_confirmed_locally_enable_safe_nested_reports(self):
        self.con.execute("INSERT INTO depots VALUES (10,'East'), (20,'West')")
        self.assertFalse(self.schema.is_lookup(self.edge))
        self.schema.index_categories(self.con)
        self.assertTrue(self.schema.is_lookup(self.edge))
        self.assertFalse(self.schema.unique_keys)
        group = Output(Field("depots", "sector", "VARCHAR"))
        value = Output(Field("lifts", "packages", "INTEGER"), "sum")
        plan = Plan("lifts", (self.edge,), (group, value))
        summary = Summary("lift_summary", Report(plan, (), False, (), False), 1)
        virtual_schema(self.schema, [summary], set())
        sql = summary.inner.sql()
        self.assertEqual(sorted(self.con.execute(sql).fetchall()), [("East", 8), ("West", 9)])
        self.con.execute("INSERT INTO depots VALUES (10,'North')")
        self.schema.index_categories(self.con)
        self.assertFalse(self.schema.is_lookup(self.edge))

    def test_never_infer_uniqueness_from_partial_data(self):
        self.schema.index_categories(self.con)
        self.assertFalse(self.schema.indexed_keys)
        for tail in ("(30,'SW')", "(10,'SW')", "(NULL,'SW')"):
            self.con.execute("DELETE FROM depots")
            self.con.execute("INSERT INTO depots VALUES (10,'NE'), (20,'NW')," + tail)
            self.schema._index_lookups(self.con, limit=2)
            self.assertFalse(self.schema.is_lookup(self.edge))
            self.schema._index_lookups(self.con, limit=3)
            self.assertEqual(self.schema.is_lookup(self.edge), tail.startswith("(30"))

    def test_composite_needs_all_columns_and_escapes_names(self):
        self.con.execute('CREATE TABLE "A""B" ("lot id" INT, code INT)')
        self.con.execute('INSERT INTO "A""B" VALUES (1,1),(1,2),(2,2)')
        key = Edge("lifts", 'A"B', (("depot_id", "lot id"), ("packages", "code")), 0.8)
        schema = Schema.from_connection(self.con)
        schema.edges.append(key)
        schema.index_categories(self.con)
        self.assertTrue(schema.is_lookup(key))
        self.assertFalse(schema.is_lookup(Edge(key.left, key.right, key.pairs[:1], 1)))
