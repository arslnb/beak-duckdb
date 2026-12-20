"""End-to-end DuckDB and loopback interfaces with offline decision responses."""

import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from threading import Thread
from unittest.mock import patch

import duckdb

import beak
from beak.__main__ import main, make_handler
from beak.compare import Comparison
from beak.query import restrict
from tests.test_general_planner import Recorded


class Offline(Recorded):
    configured = True

    @property
    def usage(self):
        return {"model": "test", "calls": len(self.calls)}


class InstallationTests(unittest.TestCase):
    def setUp(self):
        self.con = self.enterContext(duckdb.connect())

    def test_all_three_sql_functions_and_python_run_use_the_real_schema(self):
        self.con.execute("""
            CREATE TEMP VIEW "A ""strange"" name" AS
            SELECT i AS "order", 'never-send-this' AS notes FROM range(4) r(i)
        """)
        client = Offline()
        planner = beak.install(self.con, client=client)
        self.assertEqual(list(planner.schema.tables), ['A "strange" name'])
        question = "How many rows?"
        plan = json.loads(self.con.execute("SELECT beak_plan(?)", [question]).fetchone()[0])
        self.assertEqual(plan["status"], "ok")
        self.assertIn('FROM "A ""strange"" name"', plan["sql"])
        sql = self.con.execute("SELECT beak_sql(?)", [question]).fetchone()[0]
        self.assertEqual(plan["sql"], sql)
        calls = len(client.calls)
        rows = self.con.execute("FROM beak_ask(?)", [question]).fetchall()
        self.assertEqual(rows, [(4,)])
        self.assertEqual(len(client.calls) - calls, calls // 2)
        result = beak.run(self.con, planner, question)
        self.assertEqual(result["rows"], rows)
        self.assertNotIn("never-send-this", str(client.calls))
        self.assertNotIn("rows", beak.run(self.con, planner, question, plan_only=True))

    def test_refusal_and_empty_catalog_do_not_execute(self):
        client = Offline()
        planner = beak.install(self.con, client=client)
        self.assertEqual(beak.run(self.con, planner, "Count rows")["status"], "unsupported")
        self.assertFalse(client.calls)
        with self.assertRaises(duckdb.Error):
            self.con.execute("FROM beak_ask('Count rows')")
        self.assertFalse(client.calls)

    def test_explicit_source_correction(self):
        self.con.execute("""
            CREATE TABLE a AS SELECT 1 AS id;
            CREATE TABLE b AS SELECT i AS id FROM range(7) r(i);
        """)
        client = Offline(ambiguity="dataset", t0="no", t1="yes", confirm="unsure")
        planner = beak.install(self.con, client=client)
        question = "How many records?"
        first = beak.run(self.con, planner, question)
        self.assertEqual(first["status"], "clarify")
        self.assertEqual(first["options"], {"a": "a", "b": "b"})
        second = beak.run(self.con, planner, question, {first["key"]: "b"})
        self.assertEqual(second["rows"], [(7,)])
        self.assertIn('FROM "b"', second["sql"])

    def test_credentials_and_labels_are_explicit(self):
        self.con.execute("CREATE TABLE t AS SELECT 'cobalt' AS color")
        with self.assertRaises(ValueError):
            beak.install(self.con, client=Offline(), api_key="secret")
        with self.assertRaises(ValueError):
            beak.install(self.con, category_menu=True)
        planner = beak.install(self.con, api_key="", category_index=True)
        self.assertFalse(planner.client.configured)
        self.assertEqual(planner.schema.terms, {("t", "color"): ("cobalt",)})
        with self.assertRaises(beak.JevError):
            beak.run(self.con, planner, "How many rows?")

    def test_reject_unsafe_report_even_with_an_injected_planner(self):
        self.con.execute("CREATE TABLE keep_me (i int)")
        planner = beak.install(self.con, client=Offline())
        with (
            patch.object(
                planner, "decide", return_value={"status": "ok", "sql": "DROP TABLE keep_me"}
            ),
            self.assertRaises(ValueError),
        ):
            beak.run(self.con, planner, "Count")
        self.assertEqual(self.con.execute("SHOW TABLES").fetchall(), [("keep_me",)])


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(tempfile.TemporaryDirectory())) / "input.duckdb"
        with duckdb.connect(str(self.db)) as con:
            con.execute("""
                CREATE TABLE hidden (i INTEGER);
                CREATE SCHEMA "ops.beta";
                CREATE TABLE "ops.beta".objects AS SELECT 'local' AS label;
            """)
        self.enterContext(patch.dict(os.environ, {}, clear=True))

    def test_read_only_file_selected_schema_and_indexing(self):
        before = self.db.read_bytes()
        for options in ([], ["--plan-only"], ["--category-index", "--category-menu"]):
            with self.subTest(options=options):
                client = Offline()
                output = StringIO()
                with (
                    patch("beak.general.planner.JevClient", return_value=client),
                    patch("beak.__main__._planner", wraps=beak._planner) as create,
                    redirect_stdout(output),
                ):
                    args = ["--db", str(self.db), "--schema", "ops.beta", *options]
                    code = main([*args, "How many rows?"])
                self.assertEqual(code, 0)
                report = json.loads(output.getvalue())
                self.assertIn('FROM "objects"', report["sql"])
                self.assertNotIn("hidden", str(client.calls))
                self.assertEqual(
                    create.call_args.kwargs["category_index"], "--category-index" in options
                )
                if "--plan-only" in options:
                    self.assertNotIn("rows", report)
                else:
                    self.assertEqual(report["rows"], [[1]])
        self.assertEqual(self.db.read_bytes(), before)

    def test_bad_path_or_flags_do_not_create_or_query_files(self):
        missing = self.db.with_name("missing.duckdb")
        for args in (
            ["--db", str(missing)],
            ["--db", str(self.db), "--category-menu"],
            ["--db", str(self.db), "--choose", "invalid", "Count"],
            ["--plan-only", "--mode", "openai", "--db", str(self.db), "Count"],
            ["Count"],
        ):
            with (
                self.subTest(args=args),
                redirect_stderr(StringIO()),
                self.assertRaises(SystemExit) as error,
            ):
                main(args)
            self.assertEqual(error.exception.code, 2)
        self.assertFalse(missing.exists())

    def test_missing_key_message(self):
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["--db", str(self.db), "How many?"]), 1)
        result = json.loads(out.getvalue())
        self.assertIn("TYPESAFE_API_KEY", result["message"])
        self.assertEqual(result["usage"]["calls"], 0)
        self.assertEqual(result["openai"]["status"], "skipped")


class LocalAppTests(unittest.TestCase):
    def setUp(self):
        con = self.enterContext(duckdb.connect())
        con.execute("CREATE TABLE samples AS SELECT 'local-preview' AS note")
        restrict(con)
        self.client = Offline()
        planner = beak.Planner(beak.Schema.from_connection(con), client=self.client)
        handler = make_handler(
            con, planner, "/unshared/path/input.duckdb", Comparison(con, planner)
        )
        self.server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), handler))
        thread = Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, path, data=None, **headers):
        conn = HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(conn.close)
        if data is not None:
            conn.request(
                "POST", path, json.dumps(data), {"Content-Type": "application/json", **headers}
            )
        else:
            conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        return response.status, response.read()

    def test_browser_does_not_need_inference(self):
        status, page = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn(b"Data browser", page)
        self.assertNotIn(b"<!-- workspace -->", page)
        status, data = self.request("/catalog")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["database"], "input.duckdb")
        self.assertNotIn(b"unshared", data)
        self.assertNotIn(b"local-preview", data)
        status, data = self.request("/preview?dataset=samples")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["rows"], [["local-preview"]])
        self.assertFalse(self.client.calls)

    def test_bad_origins_and_arbitrary_files_are_blocked(self):
        self.assertEqual(self.request("/catalog", Host="untrusted.invalid")[0], 403)
        self.assertEqual(self.request("/catalog", Origin="http://example.org")[0], 403)
        self.assertEqual(self.request("/ask", {}, Origin="null")[0], 403)
        self.assertEqual(self.request("/ask", {"mode": "unknown"})[0], 400)
        self.assertEqual(self.request("/preview?dataset=unknown")[0], 400)
        for path in ("/benchmark", "/.env", "/../pyproject.toml", "/beak/jev.py"):
            self.assertEqual(self.request(path)[0], 404)
        self.assertFalse(self.client.calls)

    def test_stream_contains_model_votes_and_local_answer(self):
        status, data = self.request("/ask", {"question": "How many samples?", "stream": True})
        self.assertEqual(status, 200)
        events = [json.loads(line) for line in data.splitlines()]
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(events[-2]["type"], "result")
        result = events[-1]["result"]
        self.assertEqual(result["mode"], "jev")
        self.assertEqual(result["rows"], [[1]])
        self.assertEqual(result["steps"], [e["step"] for e in events if e["type"] == "step"])
        self.assertEqual(result["steps"][-1]["name"], "verify")
        self.assertNotIn("local-preview", str(self.client.calls))
