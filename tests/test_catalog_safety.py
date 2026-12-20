"""Independent checks for overlapping dimensions and explicit user labels."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field
from beak.general.algebra import Test as Predicate
from beak.general.literals import literals
from beak.general.schema import Schema


class CatalogSafeguards(unittest.TestCase):
    def test_keyless_counters_are_not_a_many_to_one_association(self):
        with duckdb.connect() as con:
            con.execute("""
                CREATE TABLE parcels (hub_id INT, vehicle_id INT, quantity INT);
                CREATE TABLE transfers (hub_id INT, vehicle_id INT, quantity INT);
                CREATE TABLE hubs (id INTEGER PRIMARY KEY);
                CREATE TABLE vehicles (id INTEGER PRIMARY KEY);
            """)
            schema = Schema.from_connection(con)
            paths = schema.trees("parcels", {"transfers"})
            self.assertTrue(paths)
            self.assertTrue(all(len(path) > 1 for path in paths))

    def test_numbered_labels_require_unique_matches_and_a_consistent_vocabulary(self):
        def resolve(terms):
            return Field("studio", "stage", "VARCHAR", terms).canonical("approved")

        self.assertEqual(resolve(("01-Initial", "03-Approved")), "03-Approved")
        self.assertEqual(resolve(("1: Initial", "2: Approved", "3: Approved")), "approved")
        self.assertEqual(resolve(("a", "02-Approved")), "approved")
        self.assertEqual(resolve(("1-Final", "2-Preapproved")), "approved")
        self.assertEqual(resolve(("AP", "IN")), "approved")
        self.assertEqual(resolve(()), "approved")

    def test_quoted_terms_are_never_inflected(self):
        with duckdb.connect() as con:
            con.execute("CREATE TABLE garden AS SELECT 'rose' AS kind")
            schema = Schema.from_connection(con)
            self.assertFalse(schema.terms)
            schema.index_categories(con)
            field = Field("garden", "kind", "VARCHAR", schema.terms["garden", "kind"])
            for q, expected in [
                ("roses", 1),
                ("'roses'", 0),
                ('"roses"', 0),
                ("“roses”", 0),
                ("'ROSE'", 1),
            ]:
                with self.subTest(q=q):
                    term = next(x for x in literals(q, date.today()).values() if x.kind == "text")
                    condition = Predicate(field, "eq", term).sql()
                    self.assertEqual(
                        con.execute("SELECT count(*) FROM garden WHERE " + condition).fetchone()[0],
                        expected,
                    )

    def test_compound_adjectives_require_one_unambiguous_label(self):
        colors = Field("pots", "color", "VARCHAR", ("red", "green", "blue"))
        self.assertEqual(colors.canonical("Red-painted"), "red")
        self.assertEqual(colors.canonical("blue-green"), "blue-green")
        self.assertEqual(colors.canonical("red-4"), "red-4")
        value = next(iter(literals("'red-painted'", date.today()).values()))
        self.assertIn("red-painted", Predicate(colors, "eq", value).sql())
