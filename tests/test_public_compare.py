"""The optional second planner uses the same read-only session, never a data export."""

import io
import json
import os
import tempfile
import unittest
from datetime import date, time
from decimal import Decimal
from pathlib import Path
from threading import Barrier, Event, Lock
from unittest.mock import patch

import duckdb

from beak import JevError, Planner, Schema
from beak.compare import Comparison, encode
from beak.openai_sql import OpenAIClient, OpenAIError
from beak.query import bounded_execute, restrict, validate_sql
from tests.test_general_planner import Recorded

QUESTION = "How many readings are there?"
COUNT = 'SELECT count(*) AS n FROM "Readings"'


class Decisions(Recorded):
    @property
    def usage(self):
        return {"model": "choices", "calls": len(self.calls)}


class Direct:
    configured = True

    def __init__(self):
        self.prompts = []
        self.reply = {"status": "ok", "sql": COUNT}

    @property
    def usage(self):
        return {"model": "direct", "calls": len(self.prompts)}

    def complete(self, prompt):
        self.prompts.append(json.loads(prompt))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


class PublicComparisonTests(unittest.TestCase):
    def setUp(self):
        path = str(Path(self.enterContext(tempfile.TemporaryDirectory())) / "input.duckdb")
        with duckdb.connect(path) as source:
            source.execute("""
                CREATE TABLE "Readings" AS
                SELECT DATE '2021-09-19' AS observed, i AS energy, 'local-only' AS memo
                FROM range(2001) r(i);
                CREATE TABLE unlisted AS SELECT 123 AS x;
            """)
        self.con = duckdb.connect(path, read_only=True)
        self.addCleanup(self.con.close)
        restrict(self.con)
        schema = Schema.from_connection(self.con)
        schema.tables.pop("unlisted")
        schema.terms["Readings", "memo"] = ("cached-only",)
        self.model = Decisions()
        self.direct = Direct()
        planner = Planner(
            schema, today=date(2025, 8, 2), client=self.model, context="private-context"
        )
        self.pair = Comparison(self.con, planner, client=self.direct)

    def test_jev_default_and_successful_auto_skip_other_provider(self):
        for mode in ({}, {"mode": "auto"}):
            answer = self.pair.ask(QUESTION, **mode)
            self.assertEqual(answer["rows"], [(2001,)])
            self.assertEqual(answer["openai"]["status"], "skipped")
            self.assertGreater(answer["usage"]["calls"], 0)
            self.assertEqual(answer["mode"], mode.get("mode", "jev"))
        self.assertFalse(self.direct.prompts)

    def test_openai_only_has_metadata_without_rows_or_context(self):
        with patch("beak.compare.duckdb.connect", side_effect=AssertionError("Unexpected copy")):
            pair = Comparison(self.con, self.pair.planner, client=self.direct)
            for _ in range(2):
                answer = pair.ask(QUESTION, {"dataset": "Readings"}, mode="openai")
                self.assertEqual(answer["status"], "skipped")
                self.assertEqual(answer["openai"]["rows"], [(2001,)])
                self.assertEqual(answer["openai"]["usage"]["calls"], 1)
                self.assertEqual(answer["overrides"], {"dataset": "Readings"})
            pair.close()
        self.assertFalse(self.model.calls)
        self.assertEqual(self.con.execute(COUNT).fetchone(), (2001,))
        prompt = self.direct.prompts[0]
        self.assertEqual(
            prompt,
            {
                "today": "2025-08-02",
                "schema": self.pair.planner.schema.describe(),
                "question": QUESTION,
                "clarifications": {"dataset": "Readings"},
            },
        )
        for hidden in ("cached-only", "local-only", "unlisted", "2021-09-19", "private-context"):
            self.assertNotIn(hidden, str(prompt))

    def test_invalid_inputs_never_reach_either_planner(self):
        for question, choices in (
            (None, None),
            ("   ", None),
            ("x" * 6001, None),
            (" " * 6000 + "x", None),
            (QUESTION, []),
            (QUESTION, {"dataset": "unlisted"}),
            (QUESTION, {"sql": "SELECT * FROM unlisted"}),
            (QUESTION, {"group": 1}),
        ):
            answer = self.pair.ask(question, choices, mode="compare")
            self.assertEqual(answer["status"], "unsupported")
        with self.assertRaises(ValueError):
            self.pair.ask(QUESTION, mode="unknown")
        self.assertFalse(self.model.calls)
        self.assertFalse(self.direct.prompts)

    def test_recovery_uses_only_the_original_question_and_explicit_reply(self):
        self.model.answers.update(ambiguity="aggregate")
        first = self.pair.ask(QUESTION, mode="auto")
        self.assertEqual(first["status"], "clarify")
        self.assertIn("count", first["options"])
        self.assertFalse(self.direct.prompts)
        self.model.answers.update(width="many")
        events = []
        answer = self.pair.ask(QUESTION, {"aggregate": "count"}, mode="auto", emit=events.append)
        self.assertEqual(answer["status"], "unsupported")
        self.assertEqual(answer["openai"]["rows"], [(2001,)])
        self.assertEqual(self.direct.prompts[0]["clarifications"], {"aggregate": "count"})
        self.assertNotIn(answer["message"], str(self.direct.prompts))
        self.assertEqual([event["type"] for event in events[-3:]], ["result", "route", "result"])
        self.assertEqual([e["step"] for e in events if e["type"] == "step"], answer["steps"])

    def test_compare_runs_both_planners_and_streams_before_slow_completion(self):
        barrier, sent = Barrier(2, timeout=4), Event()
        events = []
        original = self.model.decide
        complete = self.direct.complete

        def decide(state, tasks):
            if not self.model.calls:
                barrier.wait()
            return original(state, tasks)

        def slow(prompt):
            barrier.wait()
            self.assertTrue(sent.wait(timeout=4))
            return complete(prompt)

        def emit(event):
            events.append(event)
            if event.get("model") == "jev":
                sent.set()

        self.model.decide = decide
        self.direct.complete = slow
        lock = Lock()
        calls = []

        def checked(con, sql, tables):
            self.assertIs(con, self.con)
            self.assertTrue(lock.locked())
            calls.append("validate")
            return validate_sql(con, sql, tables)

        def executed(con, sql):
            self.assertIs(con, self.con)
            self.assertTrue(lock.locked())
            calls.append("run")
            return bounded_execute(con, sql)

        for namespace in ("beak", "beak.compare"):
            self.enterContext(patch(namespace + ".validate_sql", checked))
            self.enterContext(patch(namespace + ".bounded_execute", executed))
        result = self.pair.ask(QUESTION, mode="compare", query_lock=lock, emit=emit)
        self.assertEqual(calls, ["validate", "run", "validate", "run"])
        self.assertEqual(result["comparison"]["status"], "match")
        self.assertEqual([e["model"] for e in events if e["type"] == "result"], ["jev", "openai"])
        self.assertEqual(events[0]["type"], "step")
        json.dumps(events, default=encode, allow_nan=False)

    def test_local_guardrails_and_independent_provider_failure(self):
        for problem in (
            "DELETE FROM Readings",
            "SELECT * FROM unlisted",
            "SELECT * FROM Readings",
            "SELECT count(*) FROM Readings; SELECT 1",
            "SELECT 1/0 FROM Readings LIMIT 1",
            "SELECT * FROM read_csv('anything')",
            "SELECT missing FROM Readings",
            OpenAIError("Offline"),
        ):
            self.direct.reply = (
                problem if isinstance(problem, Exception) else {"status": "ok", "sql": problem}
            )
            answer = self.pair.ask(QUESTION, mode="compare")
            self.assertEqual(answer["status"], "ok")
            self.assertEqual(answer["openai"]["status"], "error")
            self.assertNotIn("rows", answer["openai"])
        self.assertEqual(self.con.execute(COUNT).fetchone(), (2001,))

    def test_recovery_handles_jev_or_local_query_failure(self):
        for error in (
            JevError("Failed request"),
            ValueError("exceeded row limit"),
            duckdb.Error("binder"),
        ):
            with patch("beak.run", side_effect=error):
                answer = self.pair.ask(QUESTION, mode="auto")
            self.assertEqual(answer["status"], "error")
            self.assertEqual(answer["openai"]["rows"], [(2001,)])
        self.direct.configured = False
        self.model.answers.update(width="many")
        result = self.pair.ask(QUESTION, mode="auto")
        self.assertEqual(result["openai"]["status"], "skipped")
        self.assertIn("OPENAI_API_KEY", result["route"])
        self.assertEqual(self.pair.ask(QUESTION, mode="openai")["openai"]["status"], "error")
        self.assertEqual(len(self.direct.prompts), 3)

    def test_actionable_clarification_and_comparison_disagreement(self):
        self.direct.reply = {"status": "clarify", "key": "measure", "message": "Which column?"}
        report = self.pair.ask(QUESTION, mode="openai")["openai"]
        self.assertEqual(set(report["options"]), {"energy", "rows"})
        report = self.pair.ask(QUESTION, {"measure": "energy"}, mode="openai")["openai"]
        self.assertEqual(report["status"], "error")
        for sql in (
            "SELECT sum(energy) FROM Readings",
            "SELECT count(*), min(energy) FROM Readings",
        ):
            self.direct.reply = {"status": "ok", "sql": sql}
            result = self.pair.ask(QUESTION, mode="compare")
            self.assertEqual(result["comparison"]["status"], "different")


class ExplicitKeyTests(unittest.TestCase):
    @patch("beak.openai_sql.build_opener")
    def test_explicit_credentials_only_and_strict_transport(self, opener):
        with patch.dict(os.environ, {}, clear=True):
            client = OpenAIClient()
            self.assertFalse(client.configured)
            with self.assertRaises(OpenAIError):
                client.complete("private question")
        opener.assert_not_called()
        with patch.dict(os.environ, {"OPENAI_API_KEY": "placeholder"}):
            self.assertFalse(OpenAIClient(api_key=" ").configured)
            client = OpenAIClient()
        report = {"status": "ok", "sql": COUNT, "key": "", "message": ""}
        payload = {
            "status": "completed",
            "output": [{"content": [{"type": "output_text", "text": json.dumps(report)}]}],
            "usage": {
                "input_tokens": 25,
                "output_tokens": 7,
                "input_tokens_details": {"cached_tokens": 5},
            },
        }
        opener.return_value.open.return_value = io.BytesIO(json.dumps(payload).encode())
        self.assertEqual(client.complete("test question"), report)
        req = opener.return_value.open.call_args.args[0]
        self.assertEqual(req.unredirected_hdrs["Authorization"], "Bearer placeholder")
        self.assertNotIn(b"placeholder", req.data)
        self.assertFalse(json.loads(req.data)["store"])
        self.assertEqual(client.usage["calls"], 1)
        self.assertEqual(client.usage["cached_tokens"], 5)
        opener.return_value.open.side_effect = TimeoutError("private")
        with self.assertRaises(OpenAIError) as caught:
            client.complete("private question")
        self.assertNotIn("private", str(caught.exception))
        self.assertEqual(client.usage["calls"], 1)

    def test_common_duckdb_types_are_json_serializable(self):
        row = [Decimal("2.10"), date(2024, 2, 29), time(13, 12), b"\xff"]
        self.assertEqual(
            json.loads(json.dumps(row, default=encode)), ["2.10", "2024-02-29", "13:12:00", "ff"]
        )
