"""Execute metadata-driven related-population plans on independent in-memory schemas."""

import unittest
from dataclasses import replace

import duckdb

from beak.general import Schema, relations
from beak.general.algebra import Field, InvalidPlan, Output, Plan, bind
from beak.general.algebra import Test as Restriction
from beak.general.literals import Literal


class PopulationTest(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.con.close)

    def define(self, ddl, root, *branches):
        self.con.execute(ddl)
        self.schema = Schema.from_connection(self.con)
        self.fields = {
            col: Field(name, col, kind)
            for name, cols in self.schema.tables.items()
            for col, kind in cols.items()
        }
        self.trees = self.schema.trees(root, set(branches))
        self.base = Plan(root, tuple(self.trees[0]), (Output(None, "count"),))

    def build(self, mode, source, plan=None, values=None, **choices):
        plan = plan or self.base
        values = values or {}
        shape = {"relation": mode, "filters": str(len(plan.tests))}
        tasks = relations.questions(shape, self.fields, values, self.trees)
        root = next(
            key for key, table in tasks["rsource"][1].items() if table.startswith(source + " (")
        )
        votes = {"rsource": root, "rkey": "all", "rkey2": "none", "rdifferent": "none"} | choices
        for i in range(1, len(plan.tests) + 1):
            votes[f"val{i}"] = "field"
        for key, (_, options) in tasks.items():
            self.assertIn(votes[key], options)
        return relations.apply(plan, shape, self.fields, values, votes, self.trees)

    def run_plan(self, plan):
        sql = plan.sql()
        self.assertIn(sql, bind(self.schema, [(plan, {})]))
        return self.con.execute(sql).fetchall()

    def test_two_hop_membership_and_absence(self):
        self.define(
            """
            CREATE TABLE venues (venue_id INT PRIMARY KEY, seats INT);
            CREATE TABLE acts (act_id INT PRIMARY KEY, genre VARCHAR);
            CREATE TABLE bookings (
                location INT REFERENCES venues(venue_id), performer INT REFERENCES acts(act_id)
            );
            INSERT INTO venues VALUES (11, 120), (12, 250), (13, 30);
            INSERT INTO acts VALUES (5, 'Indie'), (7, 'Jazz');
            INSERT INTO bookings VALUES (11, 5), (11, 5), (12, 7), (NULL, 5);
        """,
            "venues",
            "acts",
        )
        genre = Restriction(self.fields["genre"], "eq", Literal("genre", "text", "indie"))
        main = replace(self.base, tests=(genre,), outputs=(Output(self.fields["seats"], "sum"),))
        for mode, expected in [("present", 120), ("absent", 280)]:
            # Duplicates cannot inflate capacity, NULLs cannot poison an anti-join.
            plan = self.build(mode, "bookings", main, rfilter1="inner")
            self.assertEqual(self.run_plan(plan), [(expected,)])

    def test_composite_key_and_fraction_of_a_different_measure(self):
        self.define(
            """
            CREATE TABLE plots (
                block_id INT, plot_id INT, area INT, PRIMARY KEY(block_id, plot_id)
            );
            CREATE TABLE harvests (
                block INT, plot INT, weight INT,
                FOREIGN KEY(block, plot) REFERENCES plots(block_id, plot_id)
            );
            INSERT INTO plots VALUES (9, 1, 12), (9, 2, 42), (10, 1, 2), (11, 2, 100);
            INSERT INTO harvests VALUES (9, 1, 20), (9, 1, 40), (9, 2, 120), (10, 1, 80);
        """,
            "plots",
            "harvests",
        )
        fraction = Literal("25%", "number", "0.25")
        weight = self.fields["weight"]
        duplicate = (Output(weight, "sum"), Restriction(weight, "gt", fraction, "having"))
        plan = self.build(
            "compare",
            "harvests",
            replace(self.base, having=duplicate),
            values={"v": fraction},
            rfactor="v",
            rarg="weight",
            rop="sum",
            rcmp="gt",
            rfield="area",
        )
        self.assertIsNone(plan.having)
        self.assertEqual(len(plan.relations[0].links), 2)
        self.assertEqual(self.run_plan(plan), [(1,)])

    def test_group_threshold_retains_zero_and_reduces_outer_population(self):
        self.define(
            """
            CREATE TABLE books (book_id INT PRIMARY KEY, section VARCHAR);
            CREATE TABLE loans (book INT REFERENCES books(book_id));
            INSERT INTO books VALUES (1, 'A'), (2, 'A'), (3, 'B'), (4, 'A');
            INSERT INTO loans VALUES (1), (1), (2), (3);
        """,
            "books",
            "loans",
        )
        grouped = replace(
            self.base,
            outputs=(Output(self.fields["section"]), Output(None, "count")),
            order=((1, False),),
        )
        plan = self.build(
            "threshold",
            "loans",
            grouped,
            values={"v": Literal("two", "number", "2")},
            rarg="rows",
            rop="count",
            rcmp="lt",
            rvalue="v",
        )
        self.assertEqual(self.run_plan(plan), [("A", 2), ("B", 1)])

    def test_peer_aggregate_can_use_independent_row_restrictions(self):
        self.define(
            """
            CREATE TABLE "__related_0" (cohort INT, score INT, eligible BOOLEAN);
            INSERT INTO "__related_0" VALUES
                (1, 10, true), (1, 18, false), (2, 21, true), (2, 20, false);
        """,
            "__related_0",
        )
        filter_ = Restriction(self.fields["eligible"], "eq", Literal("enabled", "bool", "true"))
        plan = self.build(
            "compare",
            "__related_0",
            replace(self.base, tests=(filter_,)),
            rkey="cohort",
            rfield="score",
            rcmp="gt",
            rop="avg",
            rarg="score",
            rfactor="none",
            rfilter1="inner",
        )
        self.assertEqual(self.run_plan(plan), [(1,)])

    def test_peer_identity_and_missing_key(self):
        self.define(
            """
            CREATE TABLE shifts (person INT, team INT);
            INSERT INTO shifts VALUES (3, 8), (3, 8), (4, 9), (7, 9);
        """,
            "shifts",
        )
        plan = self.build("absent", "shifts", rkey="team", rdifferent="person")
        self.assertEqual(self.run_plan(plan), [(2,)])
        with self.assertRaises(InvalidPlan):
            self.build("absent", "shifts").sql()
        self.assertEqual(relations.questions({"relation": "none"}, {}, {}, []), {})

    def test_comparison_uses_all_requested_peer_keys(self):
        self.define(
            """
            CREATE TABLE races (heat INT, lane INT, runner VARCHAR, seconds INT);
            INSERT INTO races VALUES
                (1, 2, 'A', 11), (1, 2, 'B', 13), (1, 3, 'C', 15), (2, 2, 'D', 10);
        """,
            "races",
        )
        plan = self.build(
            "compare",
            "races",
            replace(self.base, outputs=(Output(self.fields["runner"]),), order=((1, False),)),
            rkey="heat",
            rkey2="lane",
            rfield="seconds",
            rcmp="lt",
            rop="avg",
            rarg="seconds",
            rfactor="none",
        )
        self.assertEqual(self.run_plan(plan), [("A",)])

    def test_alternative_values_stay_inside_the_correlation(self):
        self.define(
            """
            CREATE TABLE crews (crew_id INT PRIMARY KEY);
            CREATE TABLE tasks (crew INT REFERENCES crews(crew_id), tag VARCHAR);
            INSERT INTO crews VALUES (1), (2), (3);
            INSERT INTO tasks VALUES (1, 'urgent'), (2, 'future'), (3, 'soon');
        """,
            "crews",
            "tasks",
        )
        tests = tuple(
            Restriction(self.fields["tag"], "eq", Literal(tag, "text", tag))
            for tag in ("urgent", "soon")
        )
        plan = self.build(
            "absent",
            "tasks",
            replace(
                self.base, tests=tests, combine="values", outputs=(Output(self.fields["crew_id"]),)
            ),
            rfilter1="inner",
            rfilter2="inner",
        )
        self.assertEqual(self.run_plan(plan), [(2,)])

    def test_reject_untyped_multiplier(self):
        self.define("CREATE TABLE sessions (duration INT)", "sessions")
        value = Literal("untrusted", "number", "1 OR true")
        plan = self.build(
            "compare",
            "sessions",
            values={"v": value},
            rfield="duration",
            rcmp="gt",
            rarg="duration",
            rop="avg",
            rfactor="v",
        )
        with self.assertRaises(InvalidPlan):
            plan.sql()
