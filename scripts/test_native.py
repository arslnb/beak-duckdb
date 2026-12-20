"""Test a compiled module in disposable DuckDB CLI processes with provider keys removed."""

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
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in {"TYPESAFE_API_KEY", "OPENAI_API_KEY", "BEAK_OPENAI_MODEL"}
    }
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
query(DDL + "select beak_plan('count', 'bad');", error="Choose jev")
query(DDL + "select beak_plan('count','jev','[]');", error="clarifications")
query(DDL + "select beak_sql(label) from zones;", error="Beak")
disabled = query(DDL + "SET enable_external_access=false; SELECT beak_plan('count');")
assert "disabled external access" in disabled[0][0]
if not args.offline_fixture:
    rows = query(
        DDL
        + """
        SELECT beak_plan('how many?');
        SET beak_provider='openai';
        SELECT beak_plan('how many?');
        SELECT beak_plan('how many?', 'auto');
    """
    )
    jev, llm, auto = [json.loads(row[0]) for row in rows]
    assert jev["status"] == "error" and "TYPESAFE_API_KEY" in jev["message"]
    assert llm["status"] == "error" and "OPENAI_API_KEY" in llm["message"]
    assert auto["first_attempt"]["provider"] == "jev" and auto["provider"] == "openai"
    assert all(r["usage"]["calls"] == 0 for r in [jev, llm, auto])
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
    assert plan["sql"] == rows[1][0] and "JOIN" in plan["sql"]
    assert "UNSHARED" not in str(plan)
    assert rows[2][0] == "UNSHARED north" and float(rows[2][1]) == 7.5
    assert rows[3][0] == "south" and float(rows[3][1]) == 1
    assert rows[4] == ["3"]
    rows = query(
        DDL
        + """
        SELECT beak_plan('ambiguous','auto');
        FROM beak_ask('ambiguous','jev','{"dataset":"zones"}');
        SELECT beak_plan('recover','auto');
        SELECT beak_plan('count','compare');
        SELECT beak_plan('reject report');
    """
    )
    assert json.loads(rows[0][0])["status"] == "clarify" and rows[1] == ["2"]
    recovered = json.loads(rows[2][0])
    assert recovered["provider"] == "openai" and recovered["first_attempt"]["status"] == "error"
    assert json.loads(rows[3][0])["openai"]["status"] == "ok"
    rejected = json.loads(rows[4][0])
    assert rejected["status"] == "unsupported" and "sql" not in rejected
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
