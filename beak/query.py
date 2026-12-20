"""Validate generated SQL before evaluating it in an isolated DuckDB catalog."""

import json
import math
from decimal import Decimal
from threading import Timer

import duckdb

# An allowlist excludes dynamic SQL, unbounded generators, environment lookups,
# catalog functions, application UDFs and file or networking functions.
FUNCTIONS = set(
    """
    sum avg count count_star count_if countif min max any_value first last
    stddev stddev_samp stddev_pop var_pop var_samp variance median quantile_cont
    row_number rank dense_rank lead lag first_value last_value grouping grouping_id
    abs round floor ceil ceiling trunc power pow sqrt least greatest
    nullif coalesce if ifnull isnull isfinite
    date_part datepart extract date_trunc datetrunc date_diff datediff date_add
    make_date year quarter month day week dayofweek dayofmonth dayofyear
    monthname dayname last_day strftime strptime epoch to_days to_months to_years
    lower upper trim ltrim rtrim substring substr left right length char_length
    concat concat_ws replace starts_with ends_with contains prefix suffix
    regexp_matches regexp_replace like_escape ilike_escape
    + - * / // % || ~~ !~~ ~~* !~~* ~ !~ =
""".split()
)


def restrict(con):
    # Apply after loading trusted data, before parsing or executing model SQL.
    con.execute("LOAD json")
    con.execute("SET autoload_known_extensions=false")
    con.execute("SET autoinstall_known_extensions=false")
    con.execute("SET enable_external_access=false")
    con.execute("SET max_temp_directory_size='0B'")
    con.execute("SET memory_limit='1GB'")
    con.execute("SET lock_configuration=true")


def _objects(value, aliases=frozenset()):
    if isinstance(value, dict):
        # A CTE can read earlier CTEs in this scope but cannot hide an
        # unlisted table inside its own definition or an unrelated subquery.
        for entry in value.get("cte_map", {}).get("map", []):
            yield from _objects(entry["value"], aliases)
            aliases = aliases | {entry["key"].lower()}
        yield value, aliases
        for key, v in value.items():
            if key != "cte_map":
                yield from _objects(v, aliases)
    elif isinstance(value, list):
        for item in value:
            yield from _objects(item, aliases)


def validate_sql(con, sql, tables):
    if not isinstance(sql, str) or not sql.strip() or len(sql) > 60000:
        raise ValueError("Expected a single report query.")
    parsed = con.extract_statements(sql)
    if len(parsed) != 1 or parsed[0].type != duckdb.StatementType.SELECT:
        raise ValueError("Only one SELECT statement is allowed.")
    tree = json.loads(
        con.execute(
            "SELECT json_serialize_sql(?, skip_null := true, skip_empty := true)", [sql]
        ).fetchone()[0]
    )
    if tree.get("error") or len(tree.get("statements", [])) != 1:
        raise ValueError("Could not verify this SELECT.")
    names = set()
    for item, aliases in _objects(tree):
        if item.get("type") in ("TABLE_FUNCTION", "RECURSIVE_CTE_NODE", "PIVOT"):
            raise ValueError("This table operation is outside the report catalog.")
        if "function_name" in item and item["function_name"].lower() not in FUNCTIONS:
            raise ValueError(f"Unsupported SQL function {item['function_name'][:70]}.")
        if item.get("type") == "BASE_TABLE":
            path = item.get("qualified_name", {}).get("path", [])
            if len(path) != 1:
                raise ValueError("Use unqualified table names from the catalog.")
            if path[0].lower() not in aliases:
                names.add(path[0].lower())
    if not names or not names.issubset(tables):
        raise ValueError("Use only the listed report tables.")


def bounded_execute(con, sql, *, limit=2000, timeout=8, max_columns=100, params=None):
    timer = Timer(timeout, con.interrupt)
    timer.daemon = True
    timer.start()
    try:
        cursor = con.execute(sql, params)
        columns = [d[0] for d in cursor.description]
        if max_columns is not None and len(columns) > max_columns:
            raise ValueError("The result exceeded the column limit.")
        rows = cursor.fetchmany(limit + 1)
        if len(rows) > limit:
            raise ValueError(f"The result exceeded {limit} rows.")
        return rows, columns
    finally:
        timer.cancel()
        timer.join()


def mismatch(rows, expected):
    """Compare ordered row tuples. Preserve decimal exactness and duplicates."""
    if len(rows) != len(expected):
        return f"Expected {len(expected)} rows, received {len(rows)}."
    for n, (row, target) in enumerate(zip(rows, expected, strict=True), 1):
        if len(row) != len(target):
            return f"Expected {len(target)} columns, received {len(row)}."
        for j, (value, gold) in enumerate(zip(row, target, strict=True), 1):
            if (isinstance(value, float) or isinstance(gold, float)) and all(
                type(v) in (float, Decimal, int) for v in (value, gold)
            ):
                equal = math.isclose(value, gold, rel_tol=1e-10, abs_tol=1e-9)
            else:
                equal = value == gold and isinstance(value, bool) == isinstance(gold, bool)
            if not equal:
                return f"Row {n}, column {j} expected {gold!s}, received {value!s}."
    return ""
