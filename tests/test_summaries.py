"""Explicit decisions on invented schemas, with no prompt examples or API calls."""

from datetime import date
from unittest import TestCase

import duckdb

from beak.general import Planner, Schema
from beak.general.algebra import Field, InvalidPlan, Output, Plan
from beak.general.report import Report
from beak.general.summaries import Summary, prepare, virtual_schema
from beak.query import validate_sql


class Offered:
    """Respond by visible labels when generated column names determine keys."""

    def __init__(self, picks):
        self.picks = picks
        self.calls = []

    def decide(self, state, tasks):
        self.calls.append((state, tasks))
        votes = {}
        for name, (prompt, opts) in tasks.items():
            slot = (
                "second_"
                if "Intermediate result 2," in prompt
                else "first_"
                if "Intermediate result 1," in prompt
                else ""
            ) + name
            value = self.picks.get(slot, self.picks.get(name))
            if value is None:
                value = next(
                    (k for k in ("none", "no", "raw", "plain", "inner") if k in opts),
                    next(iter(opts)),
                )
            if value not in opts:
                value = next((k for k, v in opts.items() if v == value), None)
            if value is None:
                raise AssertionError((name, opts, self.picks.get(slot)))
            votes[name] = {
                "choice": value,
                "probabilities": {k: float(k == value) for k in opts},
                "confidence": 1,
            }
        return votes


class Stages(TestCase):
    def setUp(self):
        self.con = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE lab(code INTEGER PRIMARY KEY, region VARCHAR);
            INSERT INTO lab VALUES (1,'north'),(2,'south'),(3,'north');
            CREATE TABLE builds(site INTEGER REFERENCES lab(code), parts INT, approved BOOLEAN);
            INSERT INTO builds VALUES (1,5,true),(1,5,true),(1,30,false),(2,6,true),(3,9,true);
            CREATE TABLE faults(zone INTEGER REFERENCES lab(code), broken INT);
            INSERT INTO faults VALUES (1,3),(1,1),(2,7);
        """)
        self.schema = Schema.from_connection(self.con)
        self.fields = {
            c: Field(t, c, kind)
            for t, cols in self.schema.tables.items()
            for c, kind in cols.items()
        }
        self.today = date(2029, 6, 3)

    def summary(self, name, table, keys, measure):
        outputs = tuple(Output(self.fields[k]) for k in keys) + (
            Output(self.fields[measure], "sum"),
        )
        return Summary(name, Report(Plan(table, (), outputs), (), False, (), False), len(keys))

    def test_lookup_link_uses_the_entire_composite_key(self):
        self.con.execute("""
            CREATE TABLE lanes(building INT, dock INT, PRIMARY KEY(building,dock));
            CREATE TABLE loads(house INT, gate INT, mass INT,
                FOREIGN KEY(house,gate) REFERENCES lanes(building,dock))
        """)
        schema = Schema.from_connection(self.con)
        for c, t in schema.tables["loads"].items():
            self.fields[c] = Field("loads", c, t)
        summary = self.summary("by_gate", "loads", ["gate", "house"], "mass")
        catalog = virtual_schema(schema, [summary], {"lanes"})
        self.assertEqual(catalog.edges[0].pairs, (("dock", "k1_gate"), ("building", "k2_house")))
        partial = self.summary("bad", "loads", ["gate"], "mass")
        self.assertFalse(virtual_schema(schema, [partial], {"lanes"}).edges)

    def test_actual_measure_types_and_quoted_names(self):
        item = self.summary('my "summary"', "builds", ["site"], "parts")
        catalog = virtual_schema(self.schema, [item], set())
        self.assertEqual(catalog.tables[item.name]["m1_sum_parts"], "HUGEINT")
        self.assertEqual(
            self.con.execute(
                "WITH " + item.definition() + ' SELECT count(*) FROM "my ""summary"""'
            ).fetchone(),
            (3,),
        )
        collision = self.summary("BUILDS", "builds", ["site"], "parts")
        with self.assertRaises(InvalidPlan):
            virtual_schema(self.schema, [collision], set())

    def test_different_key_grains_cannot_create_a_cartesian_join(self):
        a = self.summary("a", "builds", ["site", "approved"], "parts")
        b = self.summary("b", "faults", ["zone"], "broken")
        catalog = virtual_schema(self.schema, [a, b], set())
        self.assertFalse(catalog.trees("a", {"a", "b"}))

    def test_inferred_lookup_must_be_unique_before_summing(self):
        self.con.execute("""
            CREATE TABLE kilns(kiln_id INTEGER, area VARCHAR);
            INSERT INTO kilns VALUES (1, 'east'), (1, 'east'), (2, 'west');
            CREATE TABLE firings(kiln_id INTEGER, trays INTEGER);
            INSERT INTO firings VALUES (1, 10), (1, 5), (2, 7);
        """)

        def compile_summary():
            schema = Schema.from_connection(self.con)
            tree = schema.trees("firings", {"kilns"})[0]
            group = Output(Field("kilns", "area", "VARCHAR"))
            total = Output(Field("firings", "trays", "INTEGER"), "sum")
            plan = Plan("firings", tuple(tree), (group, total))
            summary = Summary("by_area", Report(plan, (), False, (), False), 1)
            virtual_schema(schema, [summary], set())
            return summary.inner.sql()

        with self.assertRaisesRegex(InvalidPlan, "multiply"):
            compile_summary()
        # The source does not need a declared foreign key if its lookup key is unique.
        self.con.execute("""
            DROP TABLE kilns;
            CREATE TABLE kilns(kiln_id INTEGER UNIQUE, area VARCHAR);
            INSERT INTO kilns VALUES (1, 'east'), (2, 'west');
        """)
        self.assertEqual(
            sorted(self.con.execute(compile_summary()).fetchall()), [("east", 15), ("west", 7)]
        )

    def test_unicode_table_name_uses_the_sql_validators_normalization(self):
        self.con.execute('CREATE TABLE "Straße"(district INTEGER, volume INTEGER)')
        schema = Schema.from_connection(self.con)
        for c, t in schema.tables["Straße"].items():
            self.fields[c] = Field("Straße", c, t)
        summary = self.summary("traffic", "Straße", ["district"], "volume")
        catalog = virtual_schema(schema, [summary], set())
        self.assertEqual(catalog.unique_keys["traffic"], (("k1_district",),))

    def test_ranking_summaries_preserves_tied_winners(self):
        self.con.execute("INSERT INTO builds VALUES (3, 1, true)")
        client = Offered(
            {
                "summaries": "1",
                "first": "builds",
                "detail": "lab",
                "keys": "1",
                "measures": "1",
                "key1": "builds.site",
                "measure1": "builds.parts",
                "first_op1": "sum",
                "where_approved": '"builds"."approved" = TRUE',
                "root": "lab",
                "width": "2",
                "filters": "0",
                "out1": "lab.region",
                "out2": "grouped_1_builds.k1_site",
                "window": "top",
                "wpart": "lab.region",
                "warg": "grouped_1_builds.m1_sum_parts",
                "wop": "raw",
                "worder": "metric",
                "wdir": "desc",
                "limit": "one",
                "sorts": "0",
            }
        )
        q = "In each region list the site with the most approved parts in total, with all ties."
        planner = Planner(self.schema, client=client, today=self.today)
        sql = next(iter(planner._summaries(self.schema, self.fields, q, q, None)))
        self.assertEqual(
            sorted(self.con.execute(sql).fetchall()), [("north", 1), ("north", 3), ("south", 2)]
        )

    def test_independently_filtered_summaries_then_compare_and_subtract(self):
        client = Offered(
            {
                "summaries": "2",
                "first": "builds",
                "second": "faults",
                "keys": "1",
                "measures": "1",
                "key1": "builds.site",
                "second_key1": "faults.zone",
                "measure1": "builds.parts",
                "second_measure1": "faults.broken",
                "op1": "raw",
                "first_op1": "sum",
                "second_op1": "sum",
                "where_approved": '"builds"."approved" = TRUE',
                "width": "2",
                "filters": "1",
                "val1": "field",
                "cmp1": "gt",
                "lhs1": "grouped_1_builds.m1_sum_parts",
                "other1": "grouped_2_faults.m1_sum_broken",
                "out1": "grouped_1_builds.k1_site",
                "out2": "grouped_1_builds.m1_sum_parts",
                "op2": "raw",
                "calc2": "sub",
                "rhs2": "grouped_2_faults.m1_sum_broken",
                "sorts": "1",
                "sort1": "o1",
                "dir1": "asc",
            }
        )
        q = "For each site where approved total parts exceed broken pieces, return site and their difference."
        planner = Planner(self.schema, client=client, today=self.today)
        results = planner._summaries(self.schema, self.fields, q, q, None)
        self.assertTrue(results)
        sql = next(iter(results))
        validate_sql(self.con, sql, set(self.schema.tables))
        self.assertEqual(self.con.execute(sql).fetchall(), [(1, 6)])
        self.assertEqual(sql.count("GROUP BY"), 2)
        self.assertNotIn("north", str(client.calls))
        for state, tasks in client.calls:
            for prompt, options in tasks.values():
                if "Intermediate result 2," in prompt:
                    self.assertNotIn("builds.approved", options.values())
                    self.assertNotIn("condition restricts builds.approved", prompt)

    def test_final_rollup_uses_one_row_per_group(self):
        picks = {
            "summaries": "1",
            "first": "builds",
            "detail": "lab",
            "keys": "1",
            "measures": "1",
            "key1": "builds.site",
            "measure1": "builds.parts",
            "first_op1": "sum",
            "where_approved": '"builds"."approved" = TRUE',
            "root": "lab",
            "width": "2",
            "filters": "0",
            "out1": "lab.region",
            "op1": "raw",
            "out2": "grouped_1_builds.m1_sum_parts",
            "op2": "avg",
            "confirm2": "avg",
            "sorts": "1",
            "sort1": "o1",
            "dir1": "asc",
        }
        q = "For each region, average the approved parts totals of labs in that region."
        client = Offered(picks)
        planner = Planner(self.schema, client=client, today=self.today)
        results = planner._summaries(self.schema, self.fields, q, q, None)
        sql = next(iter(results))
        self.assertEqual(self.con.execute(sql).fetchall(), [("north", 9.5), ("south", 6)])

    def test_full_planner_verifies_the_composed_query_and_respects_a_veto(self):
        q = "Average the total parts per site across all sites."
        schema = Schema({"builds": self.schema.tables["builds"]}, [])

        class Model(Offered):
            def decide(self, state, tasks):
                if "verify" in tasks:
                    composed = tasks["verify"][1]["q0"].startswith('WITH "grouped_')
                    self.picks["verify"] = "q0" if composed and accept else "reject"
                if "Already computed intermediate" in state:
                    self.picks.update(
                        out1="grouped_1_builds.m1_sum_parts", op1="avg", confirm1="avg"
                    )
                return super().decide(state, tasks)

        for accept in (False, True):
            client = Model(
                {
                    "summaries": "1",
                    "keys": "1",
                    "measures": "1",
                    "key1": "builds.site",
                    "measure1": "builds.parts",
                    "first_op1": "sum",
                    "width": "1",
                    "sorts": "0",
                    "filters": "0",
                    "reduce": "none",
                    "op1": "avg",
                    "out1": "builds.parts",
                    "confirm1": "avg",
                }
            )
            result = Planner(schema, client=client, today=self.today).decide(q)
            self.assertEqual(result["decisions"]["attempts"][-1]["operation"], "summaries")
            if accept:
                self.assertEqual(result["status"], "ok")
                self.assertEqual(self.con.execute(result["sql"]).fetchone(), (55 / 3,))
            else:
                self.assertEqual(result["status"], "unsupported")
                self.assertNotIn("sql", result)

    def test_fallback_skips_unrelated_questions(self):
        c = Offered({})
        self.assertIsNone(prepare(c, self.schema, self.fields, "", "List lab codes.", self.today))
        self.assertFalse(c.calls)


class JointSummaryTests(TestCase):
    @staticmethod
    def vote(**weights):
        return {"choice": max(weights, key=weights.get), "probabilities": weights}

    def test_distinct_roles_and_compatible_measure_pairs(self):
        from beak.general.summaries import _outputs

        fields = {
            k: Field("lab", k, t)
            for k, t in [("area", "VARCHAR"), ("site", "VARCHAR"), ("cost", "DECIMAL(9,2)")]
        }
        votes = {
            "key1": self.vote(area=0.9, site=0.1),
            "key2": self.vote(area=0.6, site=0.4),
            "measure1": self.vote(site=0.55, cost=0.45),
            "op1": self.vote(sum=0.99, count=0.01),
            "measure2": self.vote(cost=1),
            "op2": self.vote(sum=0.55, avg=0.45),
        }
        keys, metrics = _outputs(votes, fields, {"keys": "2", "measures": "2"})
        self.assertEqual(keys, [fields["area"], fields["site"]])
        self.assertEqual(metrics, [Output(fields["cost"], op) for op in ("sum", "avg")])
        self.assertEqual(votes["key2"]["choice"], "area")
        self.assertEqual(votes["op2"]["choice"], "sum")

    def test_repeated_calendar_buckets_and_no_invented_operations(self):
        from beak.general.summaries import _outputs

        fields = {"time": Field("visit", "time", "TIMESTAMP")}
        votes = {
            "key1": self.vote(time=1),
            "key2": self.vote(time=1),
            "measure1": self.vote(rows=1),
            "op1": self.vote(count=1),
        }
        layout = {"keys": "2", "measures": "1"}
        keys, metrics = _outputs(votes, fields, layout)
        self.assertEqual(keys, [fields["time"]] * 2)
        self.assertEqual(metrics, [Output(None, "count")])
        with self.assertRaises(InvalidPlan):
            _outputs(votes | {"op1": self.vote(sum=1, count=0)}, fields, layout)

    def test_physical_binding_stops_at_first_valid_batch(self):
        from beak.general.planner import _attach

        schema = Schema({"visit": {"id": "INTEGER"}}, [])
        invalid = 'SELECT "missing" FROM "visit"'
        valid = 'SELECT "id" FROM "visit"'

        def expand(seen):
            self.assertEqual(seen, {invalid})
            yield {valid: 2}
            self.fail("searched past the first valid batch")

        for first, score in ((invalid, 2), (valid, 1)):
            result = _attach(schema, {first: 1}, expand, str, {"derived": ["test"]})
            self.assertEqual(result, {valid: {"outer": score, "derived": ["test"]}})
