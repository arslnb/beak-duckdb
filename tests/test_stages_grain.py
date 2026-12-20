"""Regression tests for joining grouped and ungrouped inputs at different grains."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, InvalidPlan, Output
from beak.general.report import periods
from beak.general.schema import Schema
from beak.general.stages import Relation, _block, _cte, _from, _join_keys, _star


class Choices:
    def __init__(self, **picks):
        self.picks = picks
        self.menus = {}

    def decide(self, state, tasks):
        answers = {}
        for name, (_, options) in tasks.items():
            self.menus[name] = set(options.values())
            key = self.picks.get(name, next(iter(options)))
            if key not in options:
                key = next(k for k, value in options.items() if value == key)
            answers[name] = {"choice": key, "probabilities": {key: 1.0}}
        return answers


class StageGrainTest(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1, "enable_external_access": False})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE regions(id INT PRIMARY KEY, name VARCHAR);
            CREATE TABLE sites(id INT PRIMARY KEY, region INT REFERENCES regions(id));
            CREATE TABLE samples(site INT REFERENCES sites(id), units INT,
                                 observed DATE, label VARCHAR);
            INSERT INTO regions VALUES (8, 'North');
            INSERT INTO sites VALUES (1,8), (2,8);
            INSERT INTO samples VALUES (1,1,'2025-01-01','cold'),
                                       (1,2,'2025-03-05','cold'),
                                       (2,4,'2025-11-09','warm');
        """)
        self.schema = Schema.from_connection(self.db)
        self.site = Field("samples", "site", "INTEGER")
        self.id = Field("sites", "id", "INTEGER")
        self.day = Field("samples", "observed", "DATE")
        self.totals = Relation(
            "totals",
            "SELECT site, sum(units) AS amount FROM samples GROUP BY site",
            (Output(self.site),),
            (Field("totals", "site", "INTEGER"), Field("totals", "amount", "HUGEINT")),
            frozenset(),
        )

    def test_preserved_totals_cannot_fall_back_to_the_nonunique_detail_table(self):
        paths = _from(
            self.schema,
            "samples",
            {"samples"},
            [self.totals],
            {"totals": (self.site,)},
            {"totals": "inner"},
            preserve="totals",
        )
        # Joining the first site's total of 3 twice would produce 10 rather than 7.
        self.assertFalse(list(paths))

    def test_grouped_main_can_join_through_unique_lookups(self):
        paths = _from(
            self.schema,
            "sites",
            {"sites", "regions"},
            [self.totals],
            {"totals": (self.id,)},
            {"totals": "inner"},
            preserve="totals",
        )
        [source] = paths
        sql = _cte(
            [self.totals], f"SELECT regions.name, sum(totals.amount) FROM {source} GROUP BY 1"
        )
        self.assertEqual(self.db.execute(sql).fetchall(), [("North", 7)])

    def test_complete_distinct_components_required_for_a_composite_key(self):
        self.db.execute("""
            CREATE TABLE racks(site INT, slot INT, name VARCHAR, PRIMARY KEY(site,slot));
            INSERT INTO racks VALUES (1,1,'A'),(1,2,'B'),(2,4,'C');
        """)
        schema = Schema.from_connection(self.db)
        keys = (Field("racks", "site", "INTEGER"), Field("racks", "slot", "INTEGER"))
        pairs = Relation(
            "pairs",
            "SELECT DISTINCT site, units FROM samples",
            (Output(self.site), Output(Field("samples", "units", "INTEGER"))),
            (Field("pairs", "site", "INTEGER"), Field("pairs", "units", "INTEGER")),
            frozenset(),
        )
        for invalid in ((keys[0],), (self.id, self.id)):
            with self.subTest(invalid=invalid):
                with self.assertRaises(InvalidPlan):
                    pairs.link(invalid)
                self.assertFalse(list(_star(schema, pairs, {invalid[0].table}, invalid)))
        self.assertFalse(list(_star(schema, self.totals, {"racks"}, keys[:1])))
        [source] = _from(
            schema,
            "racks",
            {"racks"},
            [pairs],
            {"pairs": keys},
            {"pairs": "inner"},
            preserve="pairs",
        )
        sql = _cte([pairs], f"SELECT racks.name FROM {source} ORDER BY 1")
        self.assertEqual(self.db.execute(sql).fetchall(), [("A",), ("B",), ("C",)])

    def test_date_key_matches_entire_bucket_for_inclusion_and_exclusion(self):
        self.db.execute("INSERT INTO samples VALUES (1,8,'2026-02-01','cool')")
        for calc, kind in (("year", "DATE"), ("year_num", "BIGINT")):
            key = Output(self.day, calc=calc)
            years = Relation(
                "years",
                f"SELECT DISTINCT {key.expr()} AS bucket FROM samples WHERE units < 8",
                (key,),
                (Field("years", "bucket", kind),),
                frozenset(),
            )
            links = _join_keys(
                Choices(), "", {"id": self.site, "when": self.day}, {"years"}, [years]
            )
            self.assertEqual(links["years"], (self.day,))
            with self.assertRaises(InvalidPlan):
                years.link((self.site,))
            # A direct lookup on a raw key cannot bypass the calendar transformation.
            self.assertFalse(list(_star(self.schema, years, {"sites"}, (self.id,))))
            for mode, expected in (("semi", (3, 7)), ("anti", (1, 8))):
                with self.subTest(calc=calc, mode=mode):
                    [source] = _from(
                        self.schema, "samples", {"samples"}, [years], links, {"years": mode}
                    )
                    sql = _cte([years], f"SELECT count(*), sum(units) FROM {source}")
                    self.assertEqual(self.db.execute(sql).fetchone(), expected)

    def test_join_menu_cannot_reference_a_later_relation(self):
        repeated = Relation(
            "repeated",
            "SELECT site FROM samples GROUP BY site HAVING count(*) > 1",
            (Output(self.site),),
            (Field("repeated", "site", "INTEGER"),),
            frozenset(),
        )
        previous = [self.totals, repeated]
        fields = {
            "a": self.site,
            "b": Field("samples", "units", "INTEGER"),
            "c": self.totals.columns[0],
            "d": repeated.columns[0],
        }
        client = Choices(jointotals_0="a", joinrepeated_0="c")
        links = _join_keys(client, "", fields, {"totals", "repeated"}, previous)
        self.assertNotIn("repeated.site", client.menus["jointotals_0"])
        self.assertIn("totals.site", client.menus["joinrepeated_0"])
        [source] = _from(
            self.schema,
            "samples",
            {"samples"},
            previous,
            links,
            {"totals": "inner", "repeated": "inner"},
        )
        sql = _cte(previous, f"SELECT samples.units FROM {source} ORDER BY 1")
        self.assertEqual(self.db.execute(sql).fetchall(), [(1,), (2,)])

    def test_numeric_having_never_compares_a_text_extremum_to_a_number(self):
        question = "Show the smallest label and sample count if at least 3 records exist."
        client = Choices(
            metrics="2",
            out0="samples.label",
            out1="rows",
            e0='min("samples"."label")',
            h1="count(*) >= 3",
        )
        plans = _block(
            client,
            question,
            self.schema,
            {"samples"},
            [],
            "samples",
            "scalar",
            periods(question, date(2025, 1, 1)),
            question.casefold(),
            {},
        )
        sql, *_ = next(plans)
        # DuckDB can bind a numeric equality on min(VARCHAR) against an empty schema
        # and then fail when it tries to convert 'cold' to an integer on real rows.
        self.assertNotIn("h0", client.menus)
        self.assertIn("h1", client.menus)
        self.assertEqual(self.db.execute(sql).fetchall(), [("cold", 3)])

    def test_grouped_by_site_and_day_can_attach_site_and_region(self):
        daily = Relation(
            "daily",
            "SELECT site, observed, sum(units) AS amount FROM samples GROUP BY 1,2",
            (Output(self.site), Output(self.day)),
            (
                Field("daily", "site", "INTEGER"),
                Field("daily", "observed", "DATE"),
                Field("daily", "amount", "HUGEINT"),
            ),
            frozenset(),
        )
        question = "Return region name, observation date and total sampled units per site per day."
        client = Choices(
            main="daily",
            width="3",
            t0="use",
            t1="use",
            out0="regions.name",
            out1="daily.observed",
            out2="daily.amount",
            distinct="no",
        )
        block = _block(
            client,
            question,
            self.schema,
            {"regions", "sites"},
            [daily],
            None,
            "final",
            periods(question, date(2026, 1, 1)),
            question.lower(),
            {"sorts": "0", "row_limit": None},
        )
        sql, *_ = next(block)
        self.assertFalse(any(k.startswith("joindaily") for k in client.menus))
        rows = self.db.execute(_cte([daily], sql)).fetchall()
        self.assertEqual(
            sorted(rows),
            [("North", date(2025, m, d), n) for m, d, n in [(1, 1, 1), (3, 5, 2), (11, 9, 4)]],
        )

    def test_nested_group_lineage_does_not_join_on_metrics(self):
        from beak.general.stages import _lookups

        outer = Relation(
            "roll",
            "SELECT site AS k, sum(amount) AS n FROM totals GROUP BY site",
            (Output(self.totals.columns[0]),),
            (Field("roll", "k", "INTEGER"), Field("roll", "n", "HUGEINT")),
            frozenset({"totals"}),
        )
        [tree] = _lookups(self.schema, outer, [self.totals], {"sites"})
        self.assertEqual(tree[0].pairs, (("k", "id"),))
        self.assertFalse(_lookups(self.schema, outer, [self.totals], {"samples"}))
        from dataclasses import replace

        metric = replace(outer, keys=(Output(self.totals.columns[1]),))
        self.assertFalse(_lookups(self.schema, metric, [self.totals], {"sites"}))

    def test_lookup_rejects_incomplete_composite_but_accepts_extra_group_column(self):
        from beak.general.stages import _lookups

        self.db.execute("""
            CREATE TABLE cabinets(room INT, num INT, PRIMARY KEY(room, num));
            CREATE TABLE parts(room INT, num INT, stamp DATE,
                               FOREIGN KEY(room,num) REFERENCES cabinets(room,num));
        """)
        schema = Schema.from_connection(self.db)

        def by(cols):
            return Relation(
                "counts",
                "",
                tuple(Output(Field("parts", c, k)) for c, k in cols),
                tuple(Field("counts", c, k) for c, k in cols),
                frozenset(),
            )

        columns = [("room", "INTEGER"), ("stamp", "DATE")]
        self.assertFalse(_lookups(schema, by(columns), [], {"cabinets"}))
        [tree] = _lookups(schema, by(columns + [("num", "INTEGER")]), [], {"cabinets"})
        self.assertEqual(set(tree[0].pairs), {("room", "room"), ("num", "num")})
