"""Independent readings with duplicate events and different units of aggregation."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, InvalidPlan, bind, ident
from beak.general.schema import Schema
from beak.general.streams import Column, Ranking, Stream, Streams, candidates


class Select:
    def __init__(self, answers):
        self.answers = answers

    def decide(self, state, tasks):
        result = {}
        for key, (_, options) in tasks.items():
            value = self.answers.get(key, next(iter(options)))
            if value not in options:
                value = next(k for k, v in options.items() if v == value)
            result[key] = {"choice": value, "probabilities": {value: 1.0}}
        return result


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE hubs(hub INTEGER PRIMARY KEY, zone VARCHAR);
            INSERT INTO hubs VALUES (1,'Hill'),(2,'River'),(3,'Port');
            CREATE TABLE solar_log(hub INTEGER REFERENCES hubs(hub), observed DATE, kwh INTEGER, ok BOOLEAN);
            INSERT INTO solar_log VALUES(1,'2024-02-01',7,true),(1,'2024-02-01',7,false),
                (2,'2024-03-10',10,false),(3,'2025-03-01',200,true);
            CREATE TABLE wind_log(hub INTEGER REFERENCES hubs(hub), measured DATE, energy_kwh INTEGER, valid BOOLEAN);
            INSERT INTO wind_log VALUES(1,'2024-09-20',5,true),(1,'2024-10-21',9,true),(3,'2024-09-14',4,true);
        """)
        self.schema = Schema.from_connection(self.con)
        self.fields = {
            f"{table}.{col}": Field(table, col, kind)
            for table, cols in self.schema.tables.items()
            for col, kind in cols.items()
        }
        self.annual = {
            "where0_solar_log.observed": "c0",
            "where1_wind_log.measured": "c0",
            "field0_0": "hubs.zone",
            "field1_0": "hubs.zone",
            "field0_1": "solar_log.kwh",
            "field1_1": "wind_log.energy_kwh",
            "op1": "sum",
            "s1": "1asc",
        }

    def query(self, question, width, *, zero=True, **answers):
        options = candidates(
            Select(answers),
            self.schema,
            "solar_log",
            self.schema.trees("solar_log", set(self.schema.tables)),
            self.fields,
            question,
            question,
            {"width": str(width), "sorts": "1", "zero": zero},
            date(2024, 1, 1),
        )
        [sql] = bind(self.schema, options)
        return self.con.execute(sql).fetchall()

    def test_combined_sum_and_count_preserve_duplicate_observations(self):
        rows = self.query(
            "Combine 2024 readings by zone. Show zone, total energy, count, mean.",
            4,
            **self.annual,
            op2="count",
            op3="avg",
            field0_3="solar_log.kwh",
            field1_3="wind_log.energy_kwh",
        )
        self.assertEqual(rows, [("Hill", 28, 4, 7), ("Port", 4, 1, 4), ("River", 10, 1, 10)])

    def test_pivot_sources_without_multiplying_measures(self):
        rows = self.query(
            "In 2024, show separate solar and wind totals per zone.",
            3,
            **self.annual,
            scope1="t0",
            scope2="t1",
            op2="sum",
            field1_2="wind_log.energy_kwh",
        )
        self.assertEqual(rows, [("Hill", 14, 14), ("Port", 0, 4), ("River", 10, 0)])

    def test_conditions_apply_to_aligned_measures_independently(self):
        rows = self.query(
            "Combine 2024 readings and pivot total and valid energy by zone.",
            3,
            **self.annual,
            op2="sum",
            field0_2="solar_log.kwh",
            field1_2="wind_log.energy_kwh",
            when0_2='"solar_log"."ok" = TRUE',
            when1_2='"wind_log"."valid" = TRUE',
        )
        self.assertEqual(rows, [("Hill", 28, 21), ("Port", 4, 4), ("River", 10, 0)])

    def test_all_sources_required_after_filtering(self):
        rows = self.query(
            "For zones in both sources, give the 2024 total energy by zone.",
            2,
            **self.annual,
            mode="common",
        )
        self.assertEqual(rows, [("Hill", 28)])

    def by_year(self, question, **overrides):
        answers = {k: v for k, v in self.annual.items() if not k.startswith("where")}
        answers.update(
            field0_2="solar_log.observed",
            field1_2="wind_log.measured",
            time2="year_num",
            rank="row_number",
            part3="yes",
            score="2desc",
            s1="3asc",
            s2="1asc",
        )
        return self.query(question, 3, **(answers | overrides))

    def test_rank_after_combining_then_limit_display(self):
        self.con.execute("INSERT INTO wind_log VALUES (2,'2025-01-01',160,true)")
        rows = self.by_year(
            "Across both sources, show zone, pooled energy, year for the top 2 zones per year. Limit to 3 rows.",
            places="2",
            limit="2",
        )
        self.assertEqual(rows, [("Hill", 28, 2024), ("River", 10, 2024), ("Port", 200, 2025)])

    def test_thresholds_and_membership_precede_ranking(self):
        self.con.execute("INSERT INTO wind_log VALUES (2,'2024-01-01',1,true)")
        rows = self.by_year(
            "Among zones in both sources with total energy below 25, pick the highest total in each year.",
            mode="common",
            having0="2",
        )
        self.assertEqual(rows, [("River", 11, 2024)])

    def test_tied_scores_keep_peers_or_break_ties_explicitly(self):
        self.con.execute("INSERT INTO wind_log VALUES (2,'2024-01-01',18,true)")
        q = "Across sources select the top zone in each year by total energy."
        self.assertEqual(self.by_year(q, tie="1desc"), [("River", 28, 2024), ("Port", 200, 2025)])
        self.assertEqual(
            self.by_year(q + " Include ties.", rank="rank", tie="1desc"),
            [("Hill", 28, 2024), ("River", 28, 2024), ("Port", 200, 2025)],
        )

    def test_invalid_group_rank_rejected(self):
        for rank in (
            Ranking("random", (), ((2, True),), 1),
            Ranking("rank", (1,), ((2, True),), 1),
            Ranking("row_number", (), ((1, True),), 1),
            Ranking("rank", (), ((3, True),), 1),
        ):
            with self.assertRaises(InvalidPlan):
                rank.sql([1], ["k", "sum(x)"])

    def test_distinct_score_levels_and_missing_totals(self):
        self.con.execute("INSERT INTO wind_log VALUES (2,'2024-11-02',18,true)")
        q = "Combine readings and give the top 2 distinct energy totals per year."
        rows = self.by_year(q, rank="dense_rank", places="2")
        self.assertEqual(
            rows, [("Hill", 28, 2024), ("Port", 4, 2024), ("River", 28, 2024), ("Port", 200, 2025)]
        )
        self.con.execute("UPDATE wind_log SET energy_kwh = NULL WHERE hub = 3")
        self.assertEqual(
            self.by_year(q, rank="dense_rank", places="2", zero=False),
            [("Hill", 28, 2024), ("River", 28, 2024), ("Port", 200, 2025)],
        )

    def test_membership_across_sources_by_distinct_key(self):
        rows = self.query(
            "List distinct hub IDs represented in both sources in 2024.",
            1,
            mode="common",
            field0_0="solar_log.hub",
            field1_0="wind_log.hub",
            s1="1asc",
            **{"where0_solar_log.observed": "c0", "where1_wind_log.measured": "c0"},
        )
        self.assertEqual(rows, [(1,)])

    def test_event_time_grain_is_applied_per_source(self):
        rows = self.query(
            "Show total energy across sources grouped by calendar year.",
            2,
            field0_0="solar_log.observed",
            field1_0="wind_log.measured",
            time0="year_num",
            field0_1="solar_log.kwh",
            field1_1="wind_log.energy_kwh",
            op1="sum",
            s1="1asc",
        )
        self.assertEqual(rows, [(2024, 42), (2025, 200)])

    def test_disconnected_inputs_and_compound_membership(self):
        for name, records in [
            ("north", "('ax',4),('bx',8),('bx',8)"),
            ("east", "('bx',8),('ax',7)"),
            ("south", "('ax',4),('bx',8)"),
            ("west", "('bx',8),('ax',4),('ax',7)"),
        ]:
            self.con.execute(
                f"CREATE TABLE {name}(label VARCHAR, slot INTEGER); INSERT INTO {name} VALUES {records}"
            )
        schema = Schema.from_connection(self.con)
        tables = ("east", "north", "south", "west")
        fields = {
            f"{table}.{col}": Field(table, col, t)
            for table in tables
            for col, t in schema.tables[table].items()
        }
        for n in (2, 3, 4):
            for mode, expected in (("count_common", 1), ("count_unique", 3)):
                with self.subTest(n=n, mode=mode):
                    chosen = {"keys": "2", "mode": mode}
                    for i, t in enumerate(tables):
                        chosen[f"use{i}"] = "yes" if i < n else "no"
                        chosen[f"field{i}_0"] = f"{t}.label"
                        chosen[f"field{i}_1"] = f"{t}.slot"
                    question = "Count distinct label and slot pairs across independent logs."
                    plans = candidates(
                        Select(chosen),
                        schema,
                        "east",
                        [],
                        fields,
                        question,
                        question,
                        {"width": "1"},
                        date.today(),
                    )
                    [sql] = bind(schema, plans)
                    self.assertEqual(self.con.execute(sql).fetchall(), [(expected,)])

    def test_source_labels_are_quoted(self):
        table = 'artist\'s "list"'
        self.con.execute(f"CREATE TABLE {ident(table)} AS SELECT 1 AS n")
        s = Streams(
            (Stream("hubs", (), (None, None)), Stream(table, (), (None, None))),
            (Column("source"), Column("count")),
            "events",
        )
        self.assertCountEqual(self.con.execute(s.sql()).fetchall(), [("hubs", 3), (table, 1)])

    def test_incompatible_streams_are_rejected(self):
        solar = Stream("solar_log", (), (self.fields["solar_log.observed"],))
        wind = Stream("wind_log", (), (self.fields["wind_log.energy_kwh"],))
        for plan in (
            Streams((solar, wind), (Column("raw"),), "events"),
            Streams((solar, solar), (Column("raw"),), "events"),
            Streams((solar, wind), (Column("raw", "wind_log"),), "events"),
            Streams((solar, wind), (Column("bad_function"),), "events"),
        ):
            with self.assertRaises(InvalidPlan):
                plan.sql()

    def test_no_requests_for_single_fact_or_ordinary_question(self):
        for fields, q in (
            (self.fields, "List all available zones."),
            (
                {k: f for k, f in self.fields.items() if f.table != "wind_log"},
                "Show readings across zones.",
            ),
        ):
            self.assertEqual(
                list(
                    candidates(None, self.schema, "solar_log", [], fields, q, q, {}, date.today())
                ),
                [],
            )
