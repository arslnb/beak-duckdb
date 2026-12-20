"""Matched orchard events with independent calendars and repeated statistics."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, bind
from beak.general.event_match import candidates
from beak.general.schema import Schema


class Select:
    def __init__(self, answers):
        self.answers = answers

    def decide(self, state, tasks):
        result = {}
        for key, (_, opts) in tasks.items():
            answer = self.answers.get(key, next(iter(opts)))
            if answer not in opts:
                answer = next((k for k, v in opts.items() if v == answer), None)
                if answer is None:
                    raise AssertionError((key, self.answers[key], opts))
            result[key] = {"choice": answer, "probabilities": {answer: 1.0}}
        return result


PAIR = "Match sowings to harvests on orchard ID and lot number. "
WINDOW = "Use sowings planted in 2022 and harvests picked in 2023. "


class MatchTests(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE days(id INTEGER PRIMARY KEY, year INTEGER, actual DATE);
            INSERT INTO days VALUES (1,2022,'2022-12-30'),(2,2023,'2023-01-02'),
                (3,2023,'2023-01-03'),(4,2024,'2024-05-05');
            CREATE TABLE orchards(id INTEGER PRIMARY KEY, label VARCHAR);
            INSERT INTO orchards VALUES (1,'Reed'),(2,'Briar');
            CREATE TABLE sowings(orchard_id INTEGER REFERENCES orchards(id), lot_no INTEGER,
                planned INTEGER REFERENCES days(id), planted INTEGER REFERENCES days(id), seeds INTEGER);
            INSERT INTO sowings VALUES (1,10,2,1,5),(1,20,2,2,88),(2,10,2,1,7),(2,30,2,1,0);
            CREATE TABLE harvests(orchard_id INTEGER REFERENCES orchards(id), lot_no BIGINT,
                picked INTEGER REFERENCES days(id), fruit INTEGER, crates INTEGER);
            INSERT INTO harvests VALUES (1,10,2,12,4),(1,10,3,18,8),(2,10,1,7,1),
                (1,20,3,88,11),(2,10,2,16,7),(2,30,3,8,3),(2,40,3,999,203);
            CREATE TABLE checks(orchard_id INTEGER, lot_no INTEGER, inspected INTEGER REFERENCES days(id));
            INSERT INTO checks VALUES (2,10,4),(1,10,3),(2,30,3);
        """)
        self.schema = Schema.from_connection(self.con)
        self.fields = {
            f"{t}.{c}": Field(t, c, kind)
            for t, cols in self.schema.tables.items()
            for c, kind in cols.items()
        }
        self.window = {
            "where_b0_days.year": '"sowings__days"."year" = 2022',
            "where_b1_days.year": '"harvests__days"."year" = 2023',
        }
        self.block = {
            "groups": "1",
            "measures": "2",
            "stats": "2",
            "x0": "sowings__orchards.label",
            "x1": "harvests.fruit",
            "x2": "harvests.crates",
            "stat0": "sum",
            "stat1": "avg",
            "s1": "1asc",
        }

    def plans(self, client, q, width):
        return list(
            candidates(
                client,
                self.schema,
                "harvests",
                [],
                self.fields,
                q,
                q,
                {"width": str(width)},
                date(2026, 1, 1),
            )
        )

    def query(self, q, width, **answers):
        client = Select({"match": "m0", "role0": "sowings.planted=days.id"} | answers)
        [sql] = bind(self.schema, self.plans(client, q, width))
        self.sql = sql
        return self.con.execute(sql).fetchall()

    def test_repeated_fields_and_independent_calendar_roles(self):
        rows = self.query(
            PAIR
            + WINDOW
            + "By orchard label show sum and mean of fruit then sum and mean of crates.",
            5,
            layout="field",
            **self.block,
            **self.window,
        )
        self.assertEqual(rows, [("Briar", 24, 12, 10, 5), ("Reed", 30, 15, 12, 6)])
        self.assertEqual(self.sql.count('JOIN "days"'), 2)
        self.assertNotIn('"sowings"."planned"', self.sql)
        self.assertNotIn('"harvests__orchards"', self.sql)

    def test_repeated_statistics_instead_of_fields(self):
        rows = self.query(
            PAIR + WINDOW + "By orchard show totals for fruit and crates, then their averages.",
            5,
            layout="stat",
            **self.block,
            **self.window,
        )
        self.assertEqual(rows, [("Briar", 24, 10, 12, 5), ("Reed", 30, 12, 15, 6)])

    def test_computations_on_pairs_and_aggregates(self):
        rows = self.query(
            PAIR + WINDOW + "By orchard and lot show count, sum of fruit minus seeds per pair, "
            "ratio of total fruit to total seeds and average days between planting and picking.",
            6,
            **self.window,
            op0="raw",
            x0="sowings__orchards.label",
            op1="raw",
            x1="sowings.lot_no",
            op2="rows",
            op3="sum",
            x3="harvests.fruit",
            calc_x3="sub",
            y_x3="sowings.seeds",
            op4="sum",
            x4="harvests.fruit",
            calc_x4="ratio",
            y_x4="sowings.seeds",
            op5="avg",
            x5="harvests__days.actual",
            calc_x5="days",
            y_x5="sowings__days.actual",
            s1="1asc",
            s2="2asc",
        )
        self.assertEqual(
            rows,
            [
                ("Briar", 10, 1, 9, 16 / 7, 3),
                ("Briar", 30, 1, 8, None, 4),
                ("Reed", 10, 2, 20, 3, 3.5),
            ],
        )

    def test_three_way_match_filters_on_third_branch_only(self):
        rows = self.query(
            "Join sowings, harvests and checks by orchard ID and lot number. Count combinations inspected in 2024.",
            1,
            op0="rows",
            **{"where_b2_days.year": '"checks__days"."year" = 2024'},
        )
        self.assertEqual(rows, [(2,)])
        self.assertEqual(self.sql.count('JOIN "days"'), 1)

    def test_two_explicit_joins_with_different_keys(self):
        rows = self.query(
            "Match sowings to harvests on orchard ID and lot number and to checks by the same orchard ID. Count combinations.",
            1,
            op0="rows",
        )
        self.assertEqual(rows, [(9,)])
        self.assertIn(
            '"sowings"."orchard_id" = "checks"."orchard_id"',
            self.sql.replace("=", " = ").replace("  ", " "),
        )
        self.assertNotIn('"checks"."lot_no"', self.sql)

    def test_single_key_is_explicit_and_preserves_multiplicity(self):
        rows = self.query(
            "Pair sowings and harvests on lot number. Count matched records.", 1, op0="rows"
        )
        self.assertEqual(rows, [(10,)])
        self.assertNotIn('JOIN "days"', self.sql)

    def test_implicit_names_require_a_complete_key_and_a_selected_binding(self):
        q = "Count records matched on orchard ID and lot number."
        rows = self.query(
            q,
            1,
            op0="rows",
            match="harvests.orchard_id=sowings.orchard_id AND harvests.lot_no=sowings.lot_no",
        )
        self.assertEqual(rows, [(6,)])
        self.assertFalse(self.plans(Select({"match": "none"}), q, 1))

    def test_repeated_label_in_numeric_slot_does_not_drop_the_report(self):
        rows = self.query(
            PAIR + "By orchard label return total fruit, ordered by orchard label.",
            3,
            x0="sowings__orchards.label",
            x1="sowings__orchards.label",
            op1="sum",
            x2="harvests.fruit",
            op2="sum",
            s1="1asc",
        )
        self.assertEqual(rows, [("Briar", 31), ("Reed", 118)])

    def test_interval_can_replace_an_accidental_second_year_restriction(self):
        votes = Select(
            {
                "match": "m0",
                "role0": "sowings.planted=days.id",
                "op0": "rows",
                "where_b0_days.year": '"sowings__days"."year" = 2022',
                "where_b0_days.actual": '("sowings__days"."actual" >= DATE \'2022-01-01\' AND "sowings__days"."actual" < DATE \'2023-01-01\')',
            }
        )
        plans = self.plans(votes, PAIR + "For sowings in 2022 count matching pairs.", 1)
        queries = bind(self.schema, plans)
        self.assertEqual(len(queries), 2)
        self.assertIn('"year"', next(iter(queries)))
        self.assertEqual([self.con.execute(q).fetchone() for q in queries], [(5,), (5,)])

    def test_source_specific_measure_replaces_a_duplicate_projection(self):
        client = Select(
            {
                "match": "m0",
                "role0": "sowings.planted=days.id",
                "axis": "yes",
                "measure0": "sowings.seeds",
                "measure1": "harvests.fruit",
                "x0": "harvests.fruit",
                "op0": "sum",
                "x1": "harvests.fruit",
                "op1": "sum",
            }
        )
        plans = self.plans(client, PAIR + "Return totals for sown seeds and harvested fruit.", 2)
        sql = next(iter(bind(self.schema, plans)))
        self.assertEqual(self.con.execute(sql).fetchall(), [(112, 149)])

    def test_compaction_remaps_sort_by_measure(self):
        rows = self.query(
            PAIR + "Total seeds by orchard, largest total first.",
            3,
            x0="sowings__orchards.label",
            x1="sowings__orchards.label",
            op1="sum",
            x2="sowings.seeds",
            op2="sum",
            s1="3desc",
        )
        self.assertIn("ORDER BY 2 DESC", self.sql)
        self.assertEqual(rows, [("Reed", 98), ("Briar", 14)])

    def test_duplicate_row_counts_ignore_operand(self):
        plans = self.plans(
            Select(
                {
                    "match": "m0",
                    "x0": "sowings.seeds",
                    "x1": "harvests.crates",
                    "op0": "rows",
                    "op1": "rows",
                }
            ),
            PAIR + "Count matching rows.",
            2,
        )
        [sql] = bind(self.schema, plans)
        self.assertEqual(self.con.execute(sql).fetchall(), [(6,)])

    def test_shared_axis_keeps_requested_subperiod_filter(self):
        self.con.execute("ALTER TABLE days ADD COLUMN day_no INTEGER")
        self.con.execute("UPDATE days SET day_no = day(actual)")
        self.schema = Schema.from_connection(self.con)
        self.fields["days.day_no"] = Field("days", "day_no", "INTEGER")
        plans = self.plans(
            Select(
                {
                    "match": "m0",
                    "axis": "yes",
                    "measure0": "sowings.seeds",
                    "measure1": "harvests.fruit",
                    "x0": "sowings.seeds",
                    "x1": "sowings.seeds",
                    "op0": "sum",
                    "op1": "sum",
                    "where_b1_days.actual": '("harvests__days"."actual" >= DATE \'2023-01-01\' AND "harvests__days"."actual" < DATE \'2024-01-01\')',
                    "where_b1_days.day_no": '"harvests__days"."day_no" = 2',
                }
            ),
            PAIR + "Total seeds and fruit picked in 2023 with day number 2.",
            2,
        )
        [sql] = [
            q for q, meta in bind(self.schema, plans).items() if meta["choices"].get("shared_axis")
        ]
        self.assertEqual(self.con.execute(sql).fetchall(), [(12, 28)])

    def test_nested_calendar_roles_are_chosen_per_event(self):
        self.con.execute("""
            CREATE TABLE reviews(id INTEGER PRIMARY KEY, scheduled INTEGER REFERENCES days(id),
                                 completed INTEGER REFERENCES days(id));
            INSERT INTO reviews VALUES (10,1,2), (20,3,1);
            CREATE TABLE openings(batch_id INTEGER, review_id INTEGER REFERENCES reviews(id));
            CREATE TABLE closings(batch_id INTEGER, review_id INTEGER REFERENCES reviews(id));
            INSERT INTO openings VALUES (1,10), (2,20);
            INSERT INTO closings VALUES (1,20), (2,10);
        """)
        self.schema = Schema.from_connection(self.con)
        self.fields = {
            f"{t}.{c}": Field(t, c, kind)
            for t, cols in self.schema.tables.items()
            if t in {"openings", "closings", "reviews", "days"}
            for c, kind in cols.items()
        }
        client = Select(
            {
                "match": "m0",
                "role0": "reviews.scheduled=days.id",
                "role1": "reviews.completed=days.id",
                "where_b0_days.year": '"openings__days"."year" = 2022',
                "where_b1_days.year": '"closings__days"."year" = 2022',
                "op0": "rows",
            }
        )
        q = "Join openings and closings by batch ID. Count openings scheduled in 2022 with closings completed in 2022."
        candidates_ = candidates(
            client, self.schema, "openings", [], self.fields, q, q, {"width": "1"}, date(2025, 3, 1)
        )
        [sql] = bind(self.schema, candidates_)
        self.assertEqual(self.con.execute(sql).fetchall(), [(1,)])

    def test_no_partial_key_or_negated_match(self):
        for question in (
            "List orchard labels.",
            "Do not match sowings to harvests by orchard ID and lot number.",
            "Match sowings to harvests by orchard ID, lot number and missing part.",
            "Join sowings, harvests, and unknowns by orchard ID and lot number.",
        ):
            self.assertFalse(self.plans(None, question, 1))


if __name__ == "__main__":
    unittest.main()
