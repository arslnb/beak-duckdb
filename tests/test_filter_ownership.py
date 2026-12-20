from unittest import TestCase

import duckdb

from beak.general.filter_ownership import alternatives
from beak.general.schema import Schema


class FilterOwnership(TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1, "enable_external_access": False})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE pools(code INT PRIMARY KEY, depth INT);
            CREATE TABLE fish(pool INT, weight INT);
            INSERT INTO pools VALUES (41, 6), (42, 12), (43, 2);
            INSERT INTO fish VALUES (41, 1), (42, 5), (43, 9);
        """)
        self.schema = Schema.from_connection(self.db)
        self.body = "SELECT weight FROM fish f JOIN pools p ON p.code = f.pool WHERE "
        self.key = "f.pool BETWEEN 3 AND 8"
        self.attr = "p.depth BETWEEN 3 AND 8"

    def test_keeps_original_and_offers_an_independent_option_for_nested_sources(self):
        part = self.body + self.key + " AND " + self.attr + " AND f.weight > 0"
        query = f"WITH k AS ({part}) SELECT sum(weight) FROM (SELECT * FROM k UNION ALL {part})"
        batch = {query: {"source": "grouped"}}
        candidates = alternatives(self.schema, batch)
        [sql] = candidates
        self.assertEqual(self.db.execute(sql).fetchone(), (2,))
        self.assertEqual(candidates[sql]["duplicate_key_ranges"], ["f.pool", "f.pool"])
        self.assertEqual(candidates[sql]["source"], "grouped")
        self.assertEqual(self.db.execute(query).fetchone(), (None,))
        self.assertEqual(list(batch), [query])

    def test_preserves_distinct_scopes_values_and_boolean_logic(self):
        for query in [
            self.body + self.key + " OR " + self.attr,
            self.body + self.key + " AND NOT (" + self.attr + ")",
            self.body + self.key + " AND p.depth BETWEEN 3 AND 9",
            self.body + self.key + " AND f.weight BETWEEN 3 AND 8",
            self.body + self.key + " UNION ALL " + self.body + self.attr,
            self.body.replace("JOIN", "LEFT JOIN") + self.key + " AND " + self.attr,
            self.body + self.key + " AND p.code BETWEEN 3 AND 8",
        ]:
            with self.subTest(query=query):
                self.assertEqual(alternatives(self.schema, {query: {}}), {})
