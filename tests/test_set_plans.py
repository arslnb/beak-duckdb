"""Execute distinct membership reports on independent, differently named event keys."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, InvalidPlan, bind
from beak.general.schema import Schema
from beak.general.sets import SetPlan, candidates
from beak.general.streams import Stream


class Select:
    def __init__(self, picks):
        self.picks = picks

    def decide(self, state, tasks):
        result = {}
        for key, (_, options) in tasks.items():
            choice = self.picks.get(key, next(iter(options)))
            if choice not in options:
                choice = next(k for k, v in options.items() if v == choice)
            result[key] = {"choice": choice, "probabilities": {choice: 1.0}}
        return result


class Sets(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE diving(tag INT, bay VARCHAR, verified BOOLEAN);
            INSERT INTO diving VALUES (1,'N',true),(2,'N',true),(2,'N',true),(2,'N',false),
                (3,'S',true),(5,'S',true),(6,'S',false),(NULL,'S',true);
            CREATE TABLE acoustics(beacon BIGINT, station VARCHAR);
            INSERT INTO acoustics VALUES (2,'N'),(3,'S'),(4,'N'),(6,'S'),(6,'S');
            CREATE TABLE cameras(subject INT, site VARCHAR);
            INSERT INTO cameras VALUES (3,'S'),(5,'S'),(6,'S'),(7,'N');
            CREATE TABLE boats(animal INT);
            INSERT INTO boats VALUES (6),(8);
        """)
        self.schema = Schema.from_connection(self.db)
        self.fields = {
            c: Field(t, c, kind)
            for t, cols in self.schema.tables.items()
            for c, kind in cols.items()
        }
        self.base = {
            "a": "diving",
            "b": "acoustics",
            "c": "cameras",
            "field0_0": "tag",
            "field1_0": "beacon",
            "field2_0": "subject",
        }

    def query(self, question, width, **picks):
        plans = candidates(
            Select(self.base | picks),
            self.schema,
            "diving",
            [],
            self.fields,
            question,
            question,
            {"width": str(width)},
            date.today(),
        )
        [sql] = bind(self.schema, plans)
        return self.db.execute(sql).fetchall()

    def test_reconcile_distinct_unions_intersections_and_exclusions(self):
        rows = self.query(
            "Reconcile sightings across divers, acoustics and cameras, including distinct overlaps and exclusive sightings.",
            9,
            mode="counts",
            out0="all_a",
            out1="all_b",
            out2="all_ab",
            out3="all_ab_except_c",
            out4="any_ab_except_c",
            out5="exact2",
            out6="min2",
            out7="all_abc",
            out8="any_abc",
        )
        self.assertEqual(rows, [(5, 4, 3, 1, 3, 2, 4, 2, 7)])

    def test_listing_and_limit_after_difference(self):
        rows = self.query(
            "List the highest 2 tags in either diving or acoustics but not cameras.",
            1,
            mode="list",
            match="any_ab_except_c",
            s1="1desc",
            limit="2",
        )
        self.assertEqual(rows, [(4,), (2,)])

    def test_grouped_counts_use_whole_key(self):
        self.db.execute("INSERT INTO acoustics VALUES (1,'S')")
        rows = self.query(
            "By bay count distinct tags common to diving and acoustics and those only in diving.",
            3,
            mode="counts",
            c="skip",
            keys="2",
            field0_0="bay",
            field0_1="tag",
            field1_0="station",
            field1_1="beacon",
            out0="k1",
            out1="all_ab",
            out2="all_a_except_b",
            s1="1asc",
        )
        self.assertEqual(rows, [("N", 1, 1), ("S", 2, 1)])

    def test_two_positive_and_two_excluded_sources(self):
        rows = self.query(
            "Which tags were in both diving and acoustics, but not in cameras or boats?",
            1,
            mode="list",
            d="boats",
            field3_0="animal",
            match="all_ab_except_cd",
        )
        self.assertEqual(rows, [(2,)])

    def test_subtracting_an_intersection_preserves_partial_matches(self):
        rows = self.query(
            "List tags shared by diving and acoustics except those shared by cameras and boats.",
            1,
            mode="list",
            d="boats",
            field3_0="animal",
            match="all_ab_except_all_cd",
            s1="1asc",
        )
        self.assertEqual(rows, [(2,), (3,)])

    def test_independent_filters_on_repeated_event_table(self):
        selection = {
            "mode": "counts",
            "b": "diving",
            "c": "skip",
            "field1_0": "tag",
            "where0_verified": '"diving"."verified" = TRUE',
            "where1_verified": '"diving"."verified" = FALSE',
            "out0": "all_ab",
            "out1": "all_a_except_b",
            "out2": "all_b_except_a",
        }
        question = "Count tags in both verified and unverified dives, then in each alone."
        self.assertEqual(self.query(question, 3, **selection), [(1, 3, 1)])
        self.assertEqual(self.query(question, 3, nulls="yes", **selection), [(1, 4, 1)])

    def test_empty_memberships_return_zero(self):
        self.db.execute("DELETE FROM diving; DELETE FROM acoustics; DELETE FROM cameras")
        self.assertEqual(
            self.query(
                "Count tags in all three or any one.",
                2,
                mode="counts",
                out0="all_abc",
                out1="any_abc",
            ),
            [(0, 0)],
        )

    def test_distinct_tuple_includes_null_unless_complete_rows_requested(self):
        self.db.execute("INSERT INTO acoustics VALUES (NULL, 'S'), (NULL, 'S')")
        selection = {
            "mode": "counts",
            "keys": "2",
            "c": "skip",
            "field0_1": "bay",
            "field1_1": "station",
            "out0": "all_ab",
            "nulls": "no",
        }
        q = "Count distinct pairs of tag and bay shared by both sources."
        self.assertEqual(self.query(q, 1, **selection), [(4,)])
        self.assertEqual(self.query(q + " Only complete rows.", 1, **selection), [(3,)])

    def test_reject_unaligned_or_invalid_choices(self):
        a = Stream("diving", (), (self.fields["tag"],))
        b = Stream("acoustics", (), (self.fields["beacon"],))
        incompatible = Stream("acoustics", (), (self.fields["station"],))
        for plan in (
            SetPlan((a, a), ("all_a",)),
            SetPlan((a, incompatible), ("all_ab",)),
            SetPlan((a, b), ("all_abc",)),
            SetPlan((a, b), ("k1",), "1=1"),
        ):
            with self.assertRaises(InvalidPlan):
                plan.sql()

    def test_skip_ordinary_aggregate(self):
        q = "Summarize sightings by bay."
        self.assertFalse(
            list(candidates(None, self.schema, "diving", [], self.fields, q, q, {}, date.today()))
        )
