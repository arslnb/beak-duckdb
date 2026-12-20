"""Synthetic siblings with several readings and visits per workcell."""

import unittest

import duckdb

from beak.general.algebra import Field, Output, Plan, Test, bind
from beak.general.branches import branch_candidates
from beak.general.literals import Literal
from beak.general.schema import Schema

_ZONE = Field("cells", "zone", "VARCHAR")
_ENABLED = Field("cells", "enabled", "BOOLEAN")
_ENERGY = Field("cycles", "energy", "INTEGER")
_CAPACITY = Field("cycles", "capacity", "INTEGER")
_VALID = Field("cycles", "valid", "BOOLEAN")
_STATUS = Field("visits", "status", "VARCHAR")
_COST = Field("visits", "cost", "INTEGER")
_YES = Literal("Yes", "bool", "true")
_OK = Literal("Okay", "text", "ok")


class BranchScopesTest(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect(config={"enable_external_access": False, "threads": 1})
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE cells (id INTEGER PRIMARY KEY, zone VARCHAR, enabled BOOLEAN);
            CREATE TABLE cycles (
                cell INTEGER REFERENCES cells(id), energy INTEGER, capacity INTEGER, valid BOOLEAN
            );
            CREATE TABLE visits (
                cell INTEGER REFERENCES cells(id), status VARCHAR, cost INTEGER
            );
            INSERT INTO cells VALUES
                (1, 'north', true), (2, NULL, true), (3, 'empty', true),
                (4, 'south', true), (5, 'west', true), (6, 'north', false);
            INSERT INTO cycles VALUES
                (1, 8, 10, true), (1, 5, 10, true), (1, 12, 80, false),
                (2, 9, 0, true), (4, 3, 6, true), (6, 100, 100, true);
            INSERT INTO visits VALUES
                (1, 'ok', 2), (1, 'ok', 3), (1, 'late', 1), (2, 'ok', 4),
                (5, 'late', 5), (6, 'ok', 100);
        """)
        self.schema = Schema.from_connection(self.con)
        self.tree = tuple(self.schema.trees("cells", set(self.schema.tables))[0])

    def query(self, outputs, tests=(), *, join="left", **options):
        plan = Plan(
            "cells",
            self.tree,
            (Output(_ZONE), *outputs),
            (Test(_ENABLED, "eq", _YES), *tests),
            join=join,
            order=((1, False),),
            **options,
        )
        queries = bind(self.schema, branch_candidates(self.schema, plan, {}))
        self.assertEqual(len(queries), 1)
        self.sql = next(iter(queries))
        return self.con.execute(self.sql).fetchall()

    def test_nullable_group_label_matches_across_sources(self):
        result = self.query((Output(_ENERGY, "sum"), Output(_STATUS, "count")), join="inner")
        self.assertEqual(result, [("north", 25, 3), (None, 9, 1)])

    def test_selected_lookup_chain_wins_over_an_unrequested_shortcut(self):
        self.con.execute("""
            CREATE TABLE deployments (id INTEGER PRIMARY KEY, cell INTEGER REFERENCES cells(id));
            CREATE TABLE trials (
                home INTEGER REFERENCES cells(id), site INTEGER REFERENCES deployments(id),
                energy INTEGER
            );
            INSERT INTO deployments VALUES (100, 1);
            INSERT INTO trials VALUES (2, 100, 14);
        """)
        self.schema = Schema.from_connection(self.con)
        links = {(e.left, e.right): e for e in self.schema.edges}
        self.tree = (
            links["deployments", "cells"].reverse(),
            links["trials", "deployments"].reverse(),
            links["visits", "cells"].reverse(),
        )
        energy = Field("trials", "energy", "INTEGER")
        result = self.query((Output(energy, "sum"), Output(_STATUS, "count")), join="inner")
        self.assertEqual(result, [("north", 14, 3)])

    def test_multiple_values_within_one_condition_are_alternatives(self):
        result = self.query(
            (Output(_STATUS, "count"), Output(_ENERGY, "sum")),
            (
                Test(_STATUS, "eq", _OK, "metric2"),
                Test(_STATUS, "eq", Literal("Late", "text", "late"), "metric2"),
                Test(_COST, "ge", Literal("Two", "number", "2"), "metric2"),
            ),
            combine="values",
        )
        self.assertEqual(
            result,
            [
                ("empty", 0, None),
                ("north", 2, 25),
                ("south", 0, 3),
                ("west", 1, None),
                (None, 1, 9),
            ],
        )

    def test_mixed_sibling_predicate_does_not_identify_a_count_source(self):
        plan = Plan(
            "cells",
            self.tree,
            (Output(_ZONE), Output(None, "count")),
            (Test(_VALID, "eq", _YES, "metric2"), Test(_STATUS, "eq", _OK, "metric2")),
            join="left",
        )
        self.assertFalse(list(branch_candidates(self.schema, plan, {})))

    def test_disjunction_in_one_source_applies_only_to_its_metric(self):
        result = self.query(
            (Output(_STATUS, "count"), Output(_ENERGY, "sum")),
            (
                Test(_STATUS, "eq", Literal("Late", "text", "late"), "metric2"),
                Test(_COST, "ge", Literal("Three", "number", "3"), "metric2"),
            ),
            join="inner",
            combine="or",
        )
        self.assertEqual(result, [("north", 2, 25), (None, 1, 9)])

    def test_cross_source_disjunction_is_never_split_into_two_filters(self):
        plan = Plan(
            "cells",
            self.tree,
            (Output(_ZONE), Output(_ENERGY, "sum", "ratio", _COST)),
            (Test(_VALID, "eq", _YES, "metric2"), Test(_STATUS, "eq", _OK, "metric2")),
            combine="or",
        )
        self.assertFalse(list(branch_candidates(self.schema, plan, {})))

    def test_filtered_local_rate_and_unrelated_sibling_count(self):
        result = self.query(
            (Output(_ENERGY, "sum", "ratio", _CAPACITY, 2), Output(_STATUS, "count")),
            (Test(_VALID, "eq", _YES, "metric2"),),
        )
        self.assertEqual(
            result,
            [
                ("empty", None, 0),
                ("north", 0.65, 3),
                ("south", 0.5, 0),
                ("west", None, 1),
                (None, None, 1),
            ],
        )

    def test_count_stars_find_independent_sources_from_explicit_scopes(self):
        result = self.query(
            (Output(None, "count"), Output(None, "count"), Output(None, "count")),
            (
                Test(_STATUS, "eq", _OK, "metric2"),
                Test(_ENABLED, "eq", _YES, "metric2"),
                Test(_VALID, "eq", _YES, "metric3"),
            ),
        )
        self.assertEqual(
            result,
            [
                ("empty", 0, 0, 1),
                ("north", 2, 2, 1),
                ("south", 0, 1, 1),
                ("west", 0, 0, 1),
                (None, 1, 1, 1),
            ],
        )

    def test_cross_source_rate_keeps_local_tests_separate_from_total(self):
        result = self.query(
            (Output(_ENERGY, "sum", "ratio", _COST), Output(_ENERGY, "sum")),
            (Test(_VALID, "eq", _YES, "metric2"), Test(_STATUS, "eq", _OK, "metric2")),
        )
        self.assertEqual(
            result,
            [
                ("empty", None, None),
                ("north", 2.6, 25),
                ("south", None, 3),
                ("west", None, None),
                (None, 2.25, 9),
            ],
        )
