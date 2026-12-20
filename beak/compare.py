"""Optional independent SQL planning and Jev-first recovery on a shared DuckDB session."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, time, timedelta
from decimal import Decimal
from threading import Lock
from time import perf_counter
from uuid import UUID

import duckdb

import beak

from .jev import JevError
from .openai_sql import OpenAIError, OpenAIPlanner, valid_choices
from .query import bounded_execute, mismatch, validate_sql

MODES = ("jev", "openai", "auto", "compare")


def encode(obj):
    """Encode common DuckDB result types for JSON and NDJSON responses."""
    if isinstance(obj, (date, time)):
        return obj.isoformat()
    if isinstance(obj, (Decimal, UUID, timedelta)):
        return str(obj)
    if isinstance(obj, bytes):
        return obj.hex()
    raise TypeError(type(obj).__name__)


def compare_results(jev, openai):
    if jev["status"] != "ok" or openai["status"] != "ok":
        return {"status": "unavailable", "message": "Both plans need results to compare."}
    if len(jev["columns"]) != len(openai["columns"]):
        return {"status": "different", "message": "The plans returned different column counts."}
    diff = mismatch(openai["rows"], jev["rows"])
    if diff:
        return {"status": "different", "message": f"Using Jev as the starting point. {diff}"}
    return {
        "status": "match",
        "message": "Ordered values agree. These results have no independent reference answer.",
    }


def _usage(client):
    return dict(getattr(client, "usage", {}))


def _delta(client, before):
    return {
        key: value if key == "model" else value - before.get(key, 0)
        for key, value in _usage(client).items()
    }


class Comparison:
    """Share the caller's restricted connection. Planning never holds its query lock."""

    def __init__(self, con, planner, *, client=None):
        self.con = con
        self.planner = planner
        self.llm = OpenAIPlanner(planner.schema, today=planner.today, client=client)
        self._query_lock = Lock()
        # Snapshot each client's cumulative usage independently across concurrent requests.
        self._jev_lock = Lock()
        self._llm_lock = Lock()

    def close(self):
        """The caller retains ownership of the connection."""

    def _openai(self, question, choices, query_lock):
        with self._llm_lock:
            start = perf_counter()
            before = _usage(self.llm.client)
            try:
                report = self.llm.decide(question, choices)
            except OpenAIError as error:
                report = {"status": "error", "message": str(error)}
            report["plan_ms"] = round((perf_counter() - start) * 1000, 2)
            report["usage"] = _delta(self.llm.client, before)
        if report["status"] == "ok":
            start = perf_counter()
            try:
                with query_lock:
                    names = {name.lower() for name in self.planner.schema.tables}
                    validate_sql(self.con, report["sql"], names)
                    rows, columns = bounded_execute(self.con, report["sql"])
                report.update(rows=rows, columns=columns)
            except (duckdb.Error, ValueError, OverflowError, RecursionError):
                report.update(status="error", message="Could not run the OpenAI query safely.")
            report["query_ms"] = round((perf_counter() - start) * 1000, 2)
        return report

    def _jev(self, question, choices, query_lock, emit):
        with self._jev_lock:
            start = perf_counter()
            before = _usage(self.planner.client)
            try:
                report = beak.run(
                    self.con, self.planner, question, choices, query_lock=query_lock, emit=emit
                )
            except JevError as error:
                report = {"status": "error", "message": str(error)}
            except (duckdb.Error, ValueError, OverflowError, RecursionError):
                report = {"status": "error", "message": "Could not run the Jev query safely."}
            report.setdefault("plan_ms", round((perf_counter() - start) * 1000, 2))
            report["usage"] = _delta(self.planner.client, before)
            return report

    def ask(self, question, choices=None, *, query_lock=None, mode="jev", emit=None):
        """Run only the requested planners. Recovery waits for any user clarification."""
        if mode not in MODES:
            raise ValueError("Unknown execution mode.")
        if not isinstance(question, str) or not question.strip() or len(question) > 6000:
            return {"status": "unsupported", "message": "Enter a question up to 6000 characters."}
        choices = {} if choices is None else choices
        if not valid_choices(self.planner.schema, choices):
            return {"status": "unsupported", "message": "Invalid clarification."}
        choices = choices.copy()
        if not self.planner.schema.tables:
            return {"status": "unsupported", "message": "No report tables are available."}
        if query_lock is None:
            query_lock = self._query_lock
        event_lock = Lock()

        def send(event):
            if emit is not None:
                with event_lock:
                    emit(event)

        def publish(model, report):
            if report["status"] == "ok":
                try:
                    json.dumps(report["rows"], default=encode, allow_nan=False)
                except (ValueError, TypeError, OverflowError, RecursionError):
                    report.pop("rows")
                    report.pop("columns")
                    report.update(status="error", message="The result cannot be encoded as JSON.")
            send({"type": "result", "model": model, "result": report})
            return report

        def direct():
            return publish("openai", self._openai(question, choices, query_lock))

        def staged():
            event_handler = send if emit is not None else None
            return publish("jev", self._jev(question, choices, query_lock, event_handler))

        route = ""
        result, openai = {"status": "skipped"}, {"status": "skipped"}
        if mode == "compare":
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(direct)
                result = staged()
                openai = future.result()
        elif mode == "openai":
            openai = direct()
        else:
            result = staged()
            if mode == "auto":
                recover = result["status"] in {"unsupported", "error"}
                if recover and self.llm.client.configured:
                    route = (
                        "Jev stopped. Trying OpenAI with the original question and your choices."
                    )
                elif recover:
                    route = (
                        "Jev stopped and OpenAI is unavailable. Set OPENAI_API_KEY for recovery."
                    )
                elif result["status"] == "clarify":
                    route = "Waiting for your choice. OpenAI has not been called."
                else:
                    route = "Jev answered. No OpenAI call was needed."
                send({"type": "route", "message": route})
                if recover and self.llm.client.configured:
                    openai = direct()
        return result | {
            "openai": openai,
            "comparison": compare_results(result, openai),
            "mode": mode,
            "route": route,
            "overrides": choices,
        }
