"""Independent experiments share specimen versions and a reporting calendar."""

import unittest
from datetime import date

import duckdb

from beak.general import Schema
from beak.general.algebra import Field, bind
from beak.general.parallel_aggregates import candidates
from tests.test_align import Select


class ParallelTests(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.db.close)
        self.db.execute("""
          CREATE TABLE samples(id INTEGER PRIMARY KEY, program VARCHAR, shade VARCHAR);
          INSERT INTO samples VALUES (1,'A','green'), (2,'A','red'), (3,'B','red'),
            (4,'C','green'),(5,'D','green'),(6,'A','green');
          CREATE TABLE calendar(id INTEGER PRIMARY KEY, on_day DATE, cycle INT);
          INSERT INTO calendar VALUES (1,'2025-03-01',4),(2,'2025-03-02',4),(3,'2025-04-01',5);
          CREATE TABLE alpha(sample INTEGER REFERENCES samples(id),
            collected INTEGER REFERENCES calendar(id), published INTEGER REFERENCES calendar(id),amount INTEGER);
          CREATE TABLE beta(sample INTEGER REFERENCES samples(id), recorded INTEGER REFERENCES calendar(id),amount INTEGER);
          CREATE TABLE gamma(sample INTEGER REFERENCES samples(id), recorded INTEGER REFERENCES calendar(id),amount INTEGER);
          INSERT INTO alpha VALUES (1,1,3,2),(2,2,3,8),(2,3,2,999),(3,2,3,100),(5,2,3,NULL);
          INSERT INTO beta VALUES (2,1,2),(2,2,3),(4,2,13);
          INSERT INTO gamma VALUES (2,1,1),(2,2,2),(2,2,3),(2,2,4),(2,2,5);
        """)
        self.schema = Schema.from_connection(self.db)
        self.fields = {
            f"{t}.{c}": Field(t, c, kind)
            for t, cols in self.schema.tables.items()
            for c, kind in cols.items()
        }
        self.base = {
            "mode": "full",
            "keys": "1",
            "restrictions": "2",
            "use0": "yes",
            "use1": "yes",
            "use2": "yes",
            "key0": "samples.program",
            "filter0": "calendar.on_day",
            "filter1": "samples.shade",
            "predicate0": """("calendar"."on_day" >= DATE '2025-03-01' AND "calendar"."on_day" < DATE '2025-04-01')""",
            "predicate1": """lower("samples"."shade") = lower('green')""",
            "scope1": "k0",
            "s1": "1asc",
        }
        self.question = (
            "Combine totals across experiments in March 2025 for programs with any 'green' sample."
        )

    def compile(self, columns, question=None, **changes):
        class ChooseRole(Select):
            def decide(self, state, tasks):
                for key in tasks:
                    if key.startswith("role"):
                        self.answers[key] = "alpha.collected = calendar.id"
                return super().decide(state, tasks)

        client = ChooseRole(self.base | changes | {f"out{i}": c for i, c in enumerate(columns)})
        question = question or self.question
        return bind(
            self.schema,
            candidates(
                client,
                self.schema,
                "alpha",
                [],
                self.fields,
                question,
                question,
                {"width": len(columns)},
                date(2025, 6, 1),
            ),
        )

    def rows(self, *args, **kwargs):
        [sql] = self.compile(*args, **kwargs)
        self.assertNotIn("published", sql)
        return self.db.execute(sql).fetchall()

    def test_isolated_group_qualification_does_not_duplicate_or_filter_siblings(self):
        self.assertEqual(self.rows(["k0", "total"]), [("A", 30), ("C", 13), ("D", None)])
        self.assertEqual(
            self.rows(["k0", "total"], scope1="where"), [("A", 2), ("C", 13), ("D", None)]
        )

    def test_shared_grain_and_mean_of_independent_source_totals(self):
        self.assertEqual(
            self.rows(["k0", "m0", "m1", "m2", "total", "mean", "relative0"], mode="inner"),
            [("A", 10, 5, 15, 30, 10, 100)],
        )

    def test_lookup_calendar_bucket_matches_other_dates_in_same_cycle(self):
        q = "Combine totals across all sources in the cycle containing March 1, 2025."
        rows = self.rows(
            ["k0", "total"],
            q,
            restrictions="1",
            filter0="calendar.cycle",
            predicate0=""""calendar"."cycle" IN (SELECT "calendar"."cycle" FROM "calendar" WHERE "calendar"."on_day" IN (DATE '2025-03-01'))""",
        )
        self.assertEqual(rows, [("A", 30), ("B", 100), ("C", 13), ("D", None)])

    def test_unconfirmed_or_unused_sources_do_not_generate_sql(self):
        self.assertEqual(self.compile(["k0", "total"], use1="no", use2="no"), {})
        self.schema.unique_keys.clear()
        self.assertEqual(self.compile(["k0", "total"]), {})

    def test_repeated_totals_survive_stack_and_order_matches_final_positions(self):
        self.db.execute("INSERT INTO beta VALUES (1, 1, 5)")
        query = self.question + " Return total and program, sort by total descending."
        [sql] = self.compile(["total", "k0"], query, s1="1desc")
        self.assertEqual(sql.count("UNION ALL"), 2)
        self.assertNotIn("OUTER JOIN", sql)
        self.assertEqual(self.db.execute(sql).fetchall(), [(35, "A"), (13, "C"), (None, "D")])

    def test_equal_contributions_from_different_tables_and_null_groups(self):
        self.db.execute("""
            INSERT INTO samples VALUES (7,NULL,'green');
            INSERT INTO alpha VALUES (7,1,1,3);
            INSERT INTO beta VALUES (7,1,3);
        """)
        self.assertIn((None, 6), self.rows(["k0", "total"], scope1="where"))
        self.assertEqual(self.rows(["k0", "total"], mode="inner"), [("A", 30)])

    def test_calendar_component_menu_includes_year_bound_and_rejects_ambiguous_clock(self):
        from beak.general.parallel_aggregates import _conditions
        from beak.general.report import periods

        self.db.execute("ALTER TABLE calendar ADD COLUMN month_number INTEGER")
        field = Field("calendar", "month_number", "INTEGER")
        item = periods(self.question, date(2025, 1, 1))
        full = self.base["predicate0"]
        self.assertIn(
            full, list(_conditions(field, Schema.from_connection(self.db), item, self.question))
        )
        self.db.execute("ALTER TABLE calendar ADD COLUMN revised_on DATE")
        self.assertNotIn(
            full, list(_conditions(field, Schema.from_connection(self.db), item, self.question))
        )
