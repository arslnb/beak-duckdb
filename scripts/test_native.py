"""Test a compiled module in disposable DuckDB CLI processes without a Jev key."""

import argparse
import csv
import io
import json
import os
import subprocess
import tempfile
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("extension", type=Path)
parser.add_argument("--duckdb", default="duckdb")
parser.add_argument("--offline-fixture", action="store_true")
args = parser.parse_args()
module = args.extension.resolve(strict=True).as_posix().replace("'", "''")
cli = str(Path(args.duckdb).resolve()) if Path(args.duckdb).is_file() else args.duckdb


def query(sql, *, error=None):
    env = {k: v for k, v in os.environ.items() if k.upper() != "TYPESAFE_API_KEY"}
    with tempfile.TemporaryDirectory() as tmp:
        init = Path(tmp) / "empty.sql"
        init.write_text("")
        stmt = f"""SET autoinstall_known_extensions=false;
        SET autoload_known_extensions=false;
        LOAD '{module}';
        {sql}
        """
        result = subprocess.run(
            [
                cli,
                "-init",
                str(init),
                "-unsigned",
                "-batch",
                "-bail",
                "-noheader",
                "-csv",
                ":memory:",
            ],
            check=False,
            input=stmt,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=25,
            env=env,
            cwd=tmp,
        )
    if error:
        assert "internal error" not in result.stderr.lower(), result.stderr
        assert result.returncode and error in result.stderr, (result.stdout, result.stderr)
        return []
    assert result.returncode == 0, result.stderr
    return list(csv.reader(io.StringIO(result.stdout)))


DDL = """
CREATE TABLE zones(id INTEGER PRIMARY KEY, label VARCHAR);
CREATE TABLE samples(zone_no INTEGER REFERENCES zones(id), weight DOUBLE);
INSERT INTO zones VALUES (2,'UNSHARED north'), (3,'south');
INSERT INTO samples VALUES (2, 3), (2, 4.5), (3, 1);
"""
schema = json.loads(query(DDL + "select beak_schema();")[0][0])
assert [t["name"] for t in schema["tables"]] == ["samples", "zones"]
assert schema["links"] == [{"left": "samples", "right": "zones", "pairs": [["zone_no", "id"]]}]
assert schema["tables"][1]["columns"][0]["primary"]
assert "UNSHARED" not in str(schema)
changes = query("""
CREATE TABLE hidden(field INTEGER);
CREATE SCHEMA "separate.schema";
SET schema='"separate.schema"';
CREATE TYPE flag AS ENUM ('UNSHARED');
CREATE TABLE "odd""name" (n flag, details STRUCT(f flag));
CREATE TABLE things(i INTEGER);
BEGIN TRANSACTION;
CREATE TEMP TABLE THINGS(x TIMESTAMP_MS);
CREATE TEMP VIEW "in flight" AS SELECT x AS "time captured" FROM THINGS;
SELECT beak_schema();
ROLLBACK;
SELECT beak_schema();
""")
first, second = (json.loads(row[0]) for row in changes)
assert "UNSHARED" not in str(first) and "hidden" not in str(first)
assert [t["name"] for t in first["tables"]] == ["in flight", 'odd"name', "THINGS"]
assert first["tables"][0]["columns"][0]["name"] == "time captured"
assert "in flight" not in str(second) and "things" in str(second)
assert "TIMESTAMP_MS" in str(first) and "TIMESTAMP_MS" not in str(second)
assert query("""
SELECT function_name, len(parameters)
FROM duckdb_functions()
WHERE function_name IN ('beak_schema', 'beak_plan', 'beak_sql', 'beak_ask')
ORDER BY 1, 2;
""") == [
    [name, str(n)]
    for name in ("beak_ask", "beak_plan", "beak_schema", "beak_sql")
    for n in ((0,) if name == "beak_schema" else (1, 2))
]
query(DDL + "select beak_plan('count', 'bad');", error="clarifications")
query(DDL + "select beak_sql('count', '[]');", error="clarifications")
query(DDL + """FROM beak_ask('count', '{"dataset":1}');""", error="string values")
query(DDL + "select beak_sql(label) from zones;", error="Beak")
disabled = query(
    DDL + "SET enable_external_access=false; SELECT beak_plan('count'); SELECT beak_schema();"
)
assert "disabled external access" in disabled[0][0] and json.loads(disabled[1][0]) == schema
if not args.offline_fixture:
    jev = json.loads(query(DDL + "SELECT beak_plan('how many?');")[0][0])
    assert jev["status"] == "error" and "TYPESAFE_API_KEY" in jev["message"]
    assert jev["provider"] == "jev" and jev["usage"]["calls"] == 0 and "sql" not in jev
    query(DDL + "SELECT beak_sql('how many?');", error="TYPESAFE_API_KEY")
    query(DDL + "FROM beak_ask('how many?');", error="TYPESAFE_API_KEY")
else:
    rows = query(
        DDL
        + """
        SELECT beak_plan('grouped report');
        SELECT beak_sql('grouped report');
        FROM beak_ask('grouped report');
        FROM beak_ask('count');
    """
    )
    plan = json.loads(rows[0][0])
    assert plan["provider"] == "jev" and plan["status"] == "ok"
    assert plan["sql"] == rows[1][0] and "JOIN" in plan["sql"]
    assert "UNSHARED" not in str(plan)
    assert rows[2][0] == "UNSHARED north" and float(rows[2][1]) == 7.5
    assert rows[3][0] == "south" and float(rows[3][1]) == 1
    assert rows[4] == ["3"]
    rows = query(
        DDL
        + """
        SELECT beak_plan('ambiguous');
        SELECT beak_plan('ambiguous','{"dataset":"zones"}');
        SELECT beak_sql('ambiguous','{"dataset":"zones"}');
        FROM beak_ask('ambiguous','{"dataset":"zones"}');
        SELECT beak_plan('unavailable');
        SELECT beak_plan('reject report');
    """
    )
    clarify, clarified = (json.loads(row[0]) for row in rows[:2])
    assert clarify["status"] == "clarify" and clarify["key"] == "dataset"
    assert "zones" in clarify["options"] and "sql" not in clarify
    assert clarified["sql"] == rows[2][0] and rows[3] == ["2"]
    failed = json.loads(rows[4][0])
    assert failed["status"] == "error" and failed["usage"]["calls"] == 1 and "sql" not in failed
    rejected = json.loads(rows[5][0])
    assert rejected["status"] == "unsupported" and "sql" not in rejected
    query(DDL + "SELECT beak_sql('unavailable');", error="Simulated provider unavailable")
    query(DDL + "FROM beak_ask('reject report');", error="rejected")
    assert query("""
        BEGIN;
        CREATE TEMP TABLE "a""b" AS SELECT 12 AS "count";
        FROM beak_ask('count');
        ROLLBACK;
    """) == [["1"]]
print(
    "Native DuckDB checks passed:",
    "synthetic decisions" if args.offline_fixture else "production module, keys absent",
)
