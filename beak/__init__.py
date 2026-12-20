"""Decision-based reporting for an existing DuckDB connection."""

import json
from contextlib import nullcontext
from copy import copy
from datetime import date
from time import perf_counter

import duckdb

from .general import Planner, Schema
from .jev import JevClient, JevError
from .query import bounded_execute, validate_sql

__all__ = ["JevClient", "JevError", "Planner", "Schema", "install", "run"]


def _planner(
    con, *, today=None, client=None, api_key=None, category_index=False, category_menu=False
):
    if api_key is not None:
        if client is not None:
            raise ValueError("Supply either api_key or client.")
        client = JevClient(api_key=api_key)
    if category_menu and not category_index:
        raise ValueError("category_menu requires category_index.")
    schema = Schema.from_connection(con)
    if category_index:
        schema.index_categories(con)
    return Planner(schema, today=today, client=client, category_menu=category_menu)


def install(
    con: duckdb.DuckDBPyConnection,
    *,
    today: date | None = None,
    client: JevClient | None = None,
    api_key: str | None = None,
    category_index: bool = False,
    category_menu: bool = False,
) -> Planner:
    """Register session functions using a snapshot of the active schema.

    Indexing reads local labels that may enter SQL sent for review. The menu
    additionally exposes unmatched candidate labels. Both are opt-in.
    """
    planner = _planner(
        con,
        today=today,
        client=client,
        api_key=api_key,
        category_index=category_index,
        category_menu=category_menu,
    )

    def explain(question: str) -> str:
        return json.dumps(planner.decide(question), default=str)

    def to_sql(question: str) -> str:
        result = planner.decide(question)
        if result["status"] != "ok":
            raise ValueError(result["message"])
        # The compiler has bound the candidate on an empty copy of the schema.
        # Never call back into the invoking connection from inside its UDF.
        return result["sql"]

    con.create_function("beak_plan", explain, side_effects=True)
    # query() needs a constant expression at bind time.
    con.create_function("beak_sql", to_sql)
    con.execute("CREATE TEMP MACRO beak_ask(q) AS TABLE FROM query(beak_sql(q))")
    return planner


class _Trace:
    def __init__(self, client, emit):
        self.client = client
        self.emit = emit
        self.steps = []

    def decide(self, state, tasks):
        votes = self.client.decide(state, tasks)
        for name, (prompt, options) in tasks.items():
            vote = votes[name]
            step = {
                "name": name,
                "prompt": prompt,
                "options": options,
                "choice": vote["choice"],
                "probabilities": vote["probabilities"],
                "confidence": vote["confidence"],
            }
            self.steps.append(step)
            self.emit({"type": "step", "step": step})
        return votes


def run(
    con: duckdb.DuckDBPyConnection,
    planner: Planner,
    question: str,
    choices: dict[str, str] | None = None,
    *,
    query_lock=None,
    emit=None,
    plan_only: bool = False,
) -> dict:
    """Plan and validate one report. Execute only an accepted, bounded SELECT."""
    start = perf_counter()
    if emit is not None:
        planner = copy(planner)
        planner.client = _Trace(planner.client, emit)
    result = planner.decide(question, choices)
    if emit is not None:
        result["steps"] = planner.client.steps
    planned = perf_counter()
    result["plan_ms"] = round((planned - start) * 1000, 2)
    if result["status"] == "ok":
        with query_lock if query_lock is not None else nullcontext():
            validate_sql(con, result["sql"], {t.lower() for t in planner.schema.tables})
            if not plan_only:
                rows, columns = bounded_execute(con, result["sql"])
                result.update(rows=rows, columns=columns)
                result["query_ms"] = round((perf_counter() - planned) * 1000, 2)
    return result
