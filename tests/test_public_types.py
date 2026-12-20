"""DuckDB metadata must support typed planning without publishing enum vocabularies."""

import unittest
from unittest.mock import Mock

import duckdb

from beak.browser import preview
from beak.catalog import catalog
from beak.general import Planner, Schema
from beak.general.algebra import bind_physical, numeric, temporal
from beak.openai_sql import OpenAIPlanner


def count_votes(state, tasks):
    choices = {"out1": "rows", "op1": "count", "verify": "q0", "having": "no", "limit": "no"}
    votes = {}
    for name, (_, options) in tasks.items():
        chosen = choices.get(name, next(iter(options)))
        votes[name] = {
            "choice": chosen,
            "confidence": 1,
            "probabilities": {label: float(label == chosen) for label in options},
        }
    return votes


class PublicTypesTest(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect(config={"threads": 1, "enable_external_access": False})
        self.addCleanup(self.con.close)

    def test_no_enum_labels_in_either_planner_or_browser_metadata(self):
        self.con.execute("""
            CREATE TYPE marker AS ENUM ('hidden-A', 'private)''s', 'private,field', '');
            CREATE VIEW readings AS SELECT
                CAST('hidden-A' AS marker) AS marker,
                NULL::STRUCT(tag marker, details MAP(VARCHAR, marker[])) AS nested,
                NULL::marker[2] AS vector,
                NULL::UNION(label marker, value INTEGER) AS variant
        """)
        schema = Schema.from_connection(self.con)
        self.assertEqual(schema.tables["readings"]["marker"], "ENUM")
        self.assertEqual(schema.tables["readings"]["vector"], "ENUM[2]")
        self.assertIn("MAP(VARCHAR, ENUM[])", schema.tables["readings"]["nested"])
        self.assertIn("UNION(", schema.tables["readings"]["variant"])
        jev = Mock()
        jev.decide.side_effect = count_votes
        question = "How many readings?"
        result = Planner(schema, client=jev).decide(question)
        self.assertEqual(result["status"], "ok")
        llm = Mock(configured=True)
        llm.complete.return_value = {"status": "unsupported"}
        OpenAIPlanner(schema, client=llm).decide(question)
        for metadata in (
            schema.describe(),
            catalog(self.con, schema, None),
            jev.decide.call_args_list,
            llm.complete.call_args_list,
        ):
            self.assertIn("ENUM", str(metadata))
            self.assertNotIn("hidden-A", str(metadata))
            self.assertNotIn("private", str(metadata))
        page = preview(self.con, schema, {"dataset": ["readings"]})
        self.assertEqual(page["rows"][0][0], "hidden-A")

    def test_manual_schema_redacts_multiple_enum_types_without_mutating_names(self):
        original = {
            "enum list": {
                "field (1)": """STRUCT("enum(x)" ENUM('red', 'blue'), y enum('a''b', 'c)d'))""",
                "broken": "ENUM('unfinished'",
            }
        }
        schema = Schema(original, [])
        self.assertEqual(
            schema.tables["enum list"],
            {"field (1)": 'STRUCT("enum(x)" ENUM, y ENUM)', "broken": "UNKNOWN"},
        )
        self.assertIn("red", original["enum list"]["field (1)"])

    def test_scalar_families_ignore_containers_intervals_and_prefixes(self):
        for name in ("INTEGER", "INT", "UINTEGER", "HUGEINT", "DECIMAL(38,2)", "DOUBLE"):
            self.assertTrue(numeric(name), name)
        for name in (
            "INTERVAL",
            "INTEGER[]",
            "DECIMAL(38,2)[3]",
            "FLOATING",
            "DATE[]",
            "TIMESTAMP_MS[2]",
            "TIMESTAMP_RANDOM",
            "TIME",
            "STRUCT(x INTEGER)",
        ):
            self.assertFalse(numeric(name), name)
            self.assertFalse(temporal(name), name)

    def test_timestamp_precisions_bind_like_real_columns(self):
        self.con.execute("""
            CREATE TABLE observations (
                s TIMESTAMP_S, ms TIMESTAMP_MS, us TIMESTAMP, ns TIMESTAMP_NS, tz TIMESTAMPTZ
            )
        """)
        schema = Schema.from_connection(self.con)
        for column, kind in schema.tables["observations"].items():
            with self.subTest(kind=kind):
                self.assertTrue(temporal(kind))
                query = f"""SELECT date_trunc('month', "{column}") FROM observations"""
                self.con.execute(query)
                self.assertTrue(bind_physical(schema, query))
