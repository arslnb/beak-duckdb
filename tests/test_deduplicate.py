"""Synthetic many-to-many measurements. Never infer a key from observed values."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, bind
from beak.general.deduplicate import candidates
from beak.general.schema import Schema


class _Choices:
    def __init__(self, choices):
        self.choices = choices
        self.calls = 0

    def decide(self, state, questions):
        self.calls += 1
        result = {}
        for name, (_, options) in questions.items():
            choice = self.choices.get(name, next(iter(options)))
            if callable(choice):
                choice = next(k for k, label in options.items() if choice(label))
            if choice not in options:
                raise AssertionError((name, choice, options))
            result[name] = {
                "choice": choice,
                "probabilities": {k: float(k == choice) for k in options},
            }
        return result


class DeduplicateTest(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect(config={"enable_external_access": False, "threads": 1})
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE _members (mid INTEGER PRIMARY KEY, zone VARCHAR);
            CREATE TABLE readings (
                lab INTEGER, seq INTEGER, amount INTEGER, PRIMARY KEY (lab, seq)
            );
            CREATE TABLE assignments (
                member INTEGER REFERENCES _members(mid), lab INTEGER, seq INTEGER, tag VARCHAR,
                FOREIGN KEY(lab, seq) REFERENCES readings(lab, seq)
            );
            INSERT INTO _members VALUES (1, 'west'), (2, 'west'), (3, 'east'), (4, 'south');
            INSERT INTO readings VALUES (1, 5, 10), (1, 6, 10), (2, 5, 40), (2, 8, 12);
            INSERT INTO assignments VALUES
                (1, 1, 5, 'gold'), (1, 1, 5, 'azure'), (1, 1, 6, 'silver'), (1, 2, 5, 'gold'),
                (2, 1, 5, 'gold'), (2, 1, 5, 'azure'), (3, 2, 8, 'silver');
        """)
        self.refresh()
        self.votes = {
            "unit": lambda label: "(readings.lab, readings.seq)" in label,
            "op1": "raw",
            "x1": "_members_zone",
            "op2": "rows",
            "op3": "sum",
            "x3": "readings_amount",
            "op4": "avg",
            "x4": "readings_amount",
            "s1": "1asc",
        }

    def refresh(self):
        self.schema = Schema.from_connection(self.con)
        self.fields = {
            f"{t}_{c}": Field(t, c, kind)
            for t, columns in self.schema.tables.items()
            for c, kind in columns.items()
        }

    def proposals(self, question, *, root="_members", tables=None, **shape):
        names = tables or set(self.schema.tables)
        trees = self.schema.trees(root, names)
        fields = {k: f for k, f in self.fields.items() if f.table in names}
        self.client = _Choices(self.votes)
        return bind(
            self.schema,
            candidates(
                self.client,
                self.schema,
                root,
                trees,
                fields,
                question,
                question,
                {"width": "4", "sorts": "1"} | shape,
                date(2025, 1, 1),
            ),
        )

    def result(self, question, **options):
        queries = self.proposals(question, **options)
        self.assertEqual(len(queries), 1)
        self.sql, self.metadata = next(iter(queries.items()))
        return self.con.execute(self.sql).fetchall()

    def test_each_reading_once_per_zone_even_with_equal_values(self):
        actual = self.result("Count, total and average readings per zone, once per reading.")
        self.assertEqual(actual, [("east", 1, 12, 12.0), ("west", 3, 60, 20.0)])
        self.assertEqual(self.metadata["deduplicate"], ["readings.lab", "readings.seq"])
        self.assertIn("SELECT DISTINCT", self.sql)
        self.assertNotIn("sum(DISTINCT", self.sql)

    def test_unreferenced_detail_key_survives_fanout_and_provisional_reduction(self):
        self.con.execute("""
            CREATE TABLE portions (
                pid INTEGER PRIMARY KEY, lab INTEGER, seq INTEGER, mass INTEGER,
                FOREIGN KEY(lab, seq) REFERENCES readings(lab, seq)
            );
            INSERT INTO portions VALUES
                (11,1,5,7), (12,1,5,7), (13,1,6,7), (14,2,5,21), (15,2,8,14);
        """)
        self.refresh()
        self.assertFalse(any(e.right == "portions" for e in self.schema.edges))
        self.votes.update(
            unit=lambda label: "(portions.pid)" in label,
            x3="portions_mass",
            x4="portions_mass",
        )
        # The key is needed only for record identity, not in the final projection.
        self.fields.pop("portions_pid")
        for root in ("_members", "portions"):
            with self.subTest(root=root):
                rows = self.result(
                    "Count portions, total and average their mass per zone, once per portion.",
                    root=root,
                    reduce="avg",
                )
                self.assertEqual(rows, [("east", 1, 14, 14.0), ("west", 4, 42, 10.5)])
                self.assertEqual(self.metadata["deduplicate"], ["portions.pid"])
                self.assertEqual(self.sql.count("GROUP BY"), 1)

    def test_complete_terminal_composite_key_from_catalog_or_index(self):
        self.con.execute("""
            CREATE TABLE portions (
                lab INTEGER, seq INTEGER, slot INTEGER, mass INTEGER,
                PRIMARY KEY(lab, seq, slot),
                FOREIGN KEY(lab, seq) REFERENCES readings(lab, seq)
            );
            INSERT INTO portions VALUES
                (1,5,1,7), (1,5,2,7), (1,6,1,7), (2,5,1,7), (2,8,1,14);
        """)
        self.refresh()
        self.assertFalse(any(e.right == "portions" for e in self.schema.edges))
        self.votes.update(
            unit=lambda label: "(portions.lab, portions.seq, portions.slot)" in label,
            x3="portions_mass",
            x4="portions_mass",
        )
        # Removing any component would merge at least two equal-valued portions.
        for source in ("declared", "indexed"):
            with self.subTest(source=source):
                if source == "indexed":
                    self.schema.indexed_keys["portions"] = self.schema.unique_keys.pop("portions")
                rows = self.result("Total and average the mass of distinct portions per zone.")
                self.assertEqual(rows, [("east", 1, 14, 14.0), ("west", 4, 28, 7.0)])
                self.assertEqual(
                    self.metadata["deduplicate"], ["portions.lab", "portions.seq", "portions.slot"]
                )

    def test_pair_grain_retains_two_members_in_the_same_zone(self):
        self.votes["unit"] = lambda label: "(assignments." in label
        actual = self.result("Count each member and reading pair once per zone.", root="readings")
        self.assertEqual(actual, [("east", 1, 12, 12.0), ("west", 4, 70, 17.5)])
        self.assertEqual(
            set(self.metadata["deduplicate"]),
            {"assignments.member", "assignments.lab", "assignments.seq"},
        )

    def test_filter_on_duplicate_producing_rows_precedes_distinct(self):
        self.votes["where_assignments_tag"] = lambda label: label.startswith("starts_with(")
        actual = self.result("Average readings by zone with tags starting with 'g'.")
        self.assertEqual(actual, [("west", 2, 50, 25.0)])

    def test_count_bridge_pairs_without_joining_unselected_tables(self):
        self.con.execute("INSERT INTO assignments VALUES (2, 1, NULL, 'partial')")
        self.votes.update(
            unit=lambda label: "(assignments." in label,
            op1="rows",
            x1="assignments_member",
            s1="stop",
        )
        actual = self.result(
            "Count distinct assigned member-reading pairs.",
            root="assignments",
            tables={"assignments"},
            width="1",
        )
        self.assertEqual(actual, [(5,)])
        self.assertNotIn(" JOIN ", self.sql)

    def test_sort_and_limit_apply_after_aggregation(self):
        self.votes.update(s1="3desc", limit="one")
        actual = self.result("Show the zone with the highest total.")
        self.assertEqual(actual, [("west", 3, 60, 20.0)])

    def test_outer_join_does_not_count_missing_members(self):
        actual = self.result("Count readings per zone, including zero.", join="left", zero=True)
        self.assertEqual(
            actual, [("east", 1, 12, 12.0), ("south", 0, 0, 0.0), ("west", 3, 60, 20.0)]
        )

    def test_reject_aggregating_a_value_that_varies_per_link(self):
        self.votes["x3"] = "assignments_member"
        self.assertEqual(self.proposals("Total by zone"), {})

    def test_no_call_for_simple_lookups_or_unsupported_operations(self):
        self.assertEqual(self.proposals("Count members", tables={"_members", "assignments"}), {})
        self.assertEqual(self.client.calls, 0)
        self.assertEqual(self.proposals("Count readings", window="rank"), {})
        self.assertEqual(self.client.calls, 0)
        self.assertEqual(self.proposals("Average the total by zone", reduce="avg"), {})
        self.assertEqual(self.client.calls, 0)
        self.assertEqual(self.proposals("Count readings once per zone", window="rank"), {})
        self.assertEqual(self.client.calls, 0)
        self.assertEqual(self.proposals("List all matching assignments"), {})
        self.assertEqual(self.client.calls, 0)

    def test_no_membership_requested(self):
        self.votes["unit"] = "no"
        self.assertEqual(self.proposals("Count all tags by zone"), {})
        self.assertGreater(self.client.calls, 0)
