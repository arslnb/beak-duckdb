"""The browser follows the visible DuckDB schema, with data read on preview only."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from urllib.parse import parse_qs, urlencode

import duckdb

from beak.browser import MAX_CELL_CHARS, PAGE_SIZE, preview
from beak.catalog import catalog
from beak.general import Schema


def params(dataset, **options):
    return parse_qs(urlencode({"dataset": dataset, **options}), keep_blank_values=True)


class PublicCatalogTest(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.con.close)

    def test_catalog_only_reads_metadata_preserving_keys_and_order(self):
        self.con.execute("""
            CREATE TABLE "Sites" ("region" VARCHAR, "id" INTEGER,
                                  "label" VARCHAR UNIQUE, PRIMARY KEY ("region", "id"));
            CREATE TABLE "Daily.log" (
                "zone" VARCHAR, "site" INTEGER,
                "Observed on" DATE NOT NULL, "pH" DECIMAL(5,2),
                FOREIGN KEY ("zone", "site") REFERENCES "Sites" ("region", "id")
            );
            CREATE VIEW expensive AS SELECT i FROM range(25) t(i)
                WHERE error('catalog must not execute a view');
        """)
        schema = Schema.from_connection(self.con)
        schema.terms["Sites", "label"] = ("private sample",)
        spy = Mock(wraps=self.con)
        data = catalog(spy, schema, Path("/private/folder/Field notes.duckdb"))
        self.assertEqual(spy.execute.call_count, 1)
        self.assertEqual(data["database"], "Field notes.duckdb")
        self.assertEqual(list(data["datasets"]), list(schema.tables))
        self.assertEqual(data["metrics"], {})
        self.assertNotIn("private", json.dumps(data))
        self.assertEqual(
            data["links"],
            [
                {
                    "left": "Daily.log",
                    "right": "Sites",
                    "pairs": [["zone", "region"], ["site", "id"]],
                    "score": 1.0,
                }
            ],
        )
        logs = data["datasets"]["Daily.log"]
        self.assertEqual(logs["fields"], {})
        self.assertEqual(logs["kind"], "table")
        self.assertTrue(logs["rows_estimated"])
        self.assertEqual(
            [(c["name"], c["type"], c["nullable"], c["role"]) for c in logs["columns"]],
            [
                ("zone", "VARCHAR", True, "Foreign key"),
                ("site", "INTEGER", True, "Foreign key"),
                ("Observed on", "DATE", False, "Date"),
                ("pH", "DECIMAL(5,2)", True, "Measure"),
            ],
        )
        self.assertEqual(
            [c["role"] for c in data["datasets"]["Sites"]["columns"]],
            ["Primary key", "Primary key", "Unique key"],
        )
        self.assertEqual(data["datasets"]["expensive"]["kind"], "view")
        self.assertIsNone(data["datasets"]["expensive"]["rows"])

    def test_empty_database_and_temporary_shadow(self):
        data = catalog(self.con, Schema.from_connection(self.con), ":memory:")
        self.assertEqual(data["datasets"], {})
        self.assertEqual(data["links"], [])
        self.con.execute("""
            CREATE TABLE t (id INTEGER PRIMARY KEY);
            CREATE TEMP VIEW t AS SELECT 'visible' AS id;
            CREATE SCHEMA extra;
            CREATE TABLE extra.omitted(x INTEGER);
        """)
        schema = Schema.from_connection(self.con)
        tables = catalog(self.con, schema, None)["datasets"]
        self.assertEqual(list(tables), ["t"])
        self.assertEqual(tables["t"]["kind"], "view")
        [column] = tables["t"]["columns"]
        self.assertEqual(column["type"], "VARCHAR")
        self.assertTrue(column["nullable"])
        self.assertNotEqual(column["role"], "Primary key")
        self.assertEqual(preview(self.con, schema, params("t"))["rows"], [["visible"]])

    def test_unusual_names_bound_search_and_schema_subset(self):
        self.con.execute("""
            CREATE TABLE "readings""; --" ("select" INTEGER, "tag""? $q" VARCHAR, secret VARCHAR);
            INSERT INTO "readings""; --" VALUES
                (3, 'MiX_%', 'hidden'), (1, 'MiXab', 'hidden'), (2, 'Other', 'hidden');
        """)
        name = 'readings"; --'
        label = 'tag"? $q'
        schema = Schema.from_connection(self.con)
        del schema.tables[name]["secret"]
        data = preview(self.con, schema, params(name, sort=label, q="mix_%"))
        self.assertEqual(data["rows"], [[3, "MiX_%"]])
        self.assertEqual(data["total"], 1)
        for query in ("hidden", "' OR 1=1 --"):
            self.assertEqual(preview(self.con, schema, params(name, q=query))["rows"], [])
        self.assertEqual(preview(self.con, schema, params(name))["total"], 3)
        with self.assertRaises(ValueError):
            preview(self.con, schema, params(name, sort="secret"))

    def test_preview_handles_nested_values_large_ids_and_nonfinite_numbers(self):
        self.con.execute("""
            CREATE TABLE samples AS SELECT
                true ok, NULL::VARCHAR missing, 9007199254740993::BIGINT ident,
                0.010::DECIMAL(16,3) precise, 'NaN'::DOUBLE nan_val,
                DATE '2025-01-02' stamp, INTERVAL '1 day' delta,
                [1, 2] items, {'a': 3} details, from_hex('00FF') content,
                repeat('a', 5000) || 'tail' memo
        """)
        schema = Schema.from_connection(self.con)
        page = preview(self.con, schema, params("samples", q="tail"))
        [row] = page["rows"]
        self.assertEqual(row[:6], [True, None, "9007199254740993", "0.010", "nan", "2025-01-02"])
        self.assertEqual(row[6:10], ["1 day", "[1, 2]", "{'a': 3}", r"\x00\xFF"])
        self.assertEqual(row[10], "a" * MAX_CELL_CHARS + "…")
        json.dumps(page, allow_nan=False)

    def test_paging_with_ties_and_nulls_on_a_read_only_database(self):
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "observatory.duckdb"
            with duckdb.connect(str(db)) as con:
                con.execute("""
                    CREATE TABLE results AS
                    SELECT CASE WHEN i=0 THEN NULL ELSE 10 END AS score, i AS id
                    FROM range(21) t(i) ORDER BY i DESC
                """)
            with duckdb.connect(str(db), read_only=True) as con:
                schema = Schema.from_connection(con)
                records = []
                for offset in range(0, 22 + PAGE_SIZE, PAGE_SIZE):
                    page = preview(con, schema, params("results", offset=offset, direction="desc"))
                    self.assertEqual(page["total"], 21)
                    self.assertEqual(page["sort"], "score")
                    self.assertEqual(page["limit"], PAGE_SIZE)
                    self.assertEqual(page["offset"], offset)
                    self.assertLessEqual(len(page["rows"]), PAGE_SIZE)
                    records.extend(page["rows"])
                self.assertEqual(records, [[10, i] for i in range(1, 21)] + [[None, 0]])

    def test_wide_tables_retain_every_column(self):
        self.con.execute(
            "CREATE TABLE wide AS SELECT " + ", ".join(f"{i} c{i}" for i in range(121))
        )
        page = preview(self.con, Schema.from_connection(self.con), params("wide"))
        self.assertEqual(page["rows"], [list(range(121))])

    def test_reject_invalid_parameters_before_any_query(self):
        self.con.execute("CREATE TABLE samples (a INTEGER)")
        schema = Schema.from_connection(self.con)
        for request in (
            {},
            {"dataset": "samples"},
            {"dataset": []},
            {"dataset": [1]},
            {"dataset": ["samples", "samples"]},
            params("samples", limit=10000),
            params("samples; DELETE FROM samples"),
            params("samples", sort="a, 1"),
            params("samples", direction="asc; drop table samples"),
            params("samples", offset=-1),
            params("samples", offset="9" * 19),
            params("samples", q="a" * 121),
        ):
            with self.subTest(request=request), self.assertRaises(ValueError):
                preview(None, schema, request)
