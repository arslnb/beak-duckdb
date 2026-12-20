"""Build the browser catalog from the same visible relations as the planner."""

from pathlib import Path

import duckdb

from .general.algebra import numeric, temporal
from .general.schema import Schema, _columns

# Keys refer to physical columns by index, including composite declarations.
# Match Schema.from_connection's visibility and let temporary names win.
_METADATA = """
        WITH keys AS (
            SELECT database_oid, schema_oid, table_oid,
                   unnest(constraint_column_indexes) + 1 AS column_index,
                   CASE constraint_type WHEN 'PRIMARY KEY' THEN 3
                                        WHEN 'FOREIGN KEY' THEN 2 ELSE 1 END AS priority
            FROM duckdb_constraints()
            WHERE constraint_type IN ('PRIMARY KEY', 'FOREIGN KEY', 'UNIQUE')
        )
        SELECT c.table_name, c.column_name, c.is_nullable,
               t.table_oid IS NULL AS is_view, t.estimated_size, max(k.priority)
        FROM duckdb_columns() c
        LEFT JOIN duckdb_tables() t USING (database_oid, schema_oid, table_oid)
        LEFT JOIN keys k USING (database_oid, schema_oid, table_oid, column_index)
        WHERE NOT c.internal AND (
            (c.database_name = current_database() AND c.schema_name = current_schema())
            OR c.database_name = 'temp')
        GROUP BY c.database_name, c.table_name, c.column_name, c.is_nullable,
                 t.table_oid, t.estimated_size
        ORDER BY c.database_name = 'temp'
"""
_KEYS = {3: "Primary key", 2: "Foreign key", 1: "Unique key"}


def _role(kind, key, linked, marker):
    if key:
        return _KEYS[key]
    if linked:
        return "Join key"
    if marker:
        return "Identifier"
    if not kind.endswith("]"):
        if kind == "INTERVAL":
            return "Duration"
        if kind == "TIME" or kind.startswith(("TIME ", "TIME_")):
            return "Time"
        if temporal(kind):
            return "Date"
        if numeric(kind):
            return "Measure"
    return "Dimension"


def catalog(con: duckdb.DuckDBPyConnection, schema: Schema, database) -> dict:
    """Read only metadata. Views have no row estimate. Preview counts are exact."""
    metadata, columns = {}, {}
    for table, column, nullable, view, size, key in con.execute(_METADATA).fetchall():
        if table in schema.tables:
            metadata[table] = ("view" if view else "table", size)
            columns[table, column] = nullable, key

    links, linked = [], set()
    for edge in schema.edges:
        if not edge.pairs or not all(
            a in schema.tables.get(edge.left, {}) and b in schema.tables.get(edge.right, {})
            for a, b in edge.pairs
        ):
            continue
        links.append(
            {
                "left": edge.left,
                "right": edge.right,
                "pairs": [list(pair) for pair in edge.pairs],
                "score": edge.score,
            }
        )
        for a, b in edge.pairs:
            linked.update(((edge.left, a), (edge.right, b)))

    datasets = {}
    for table, types in schema.tables.items():
        kind, size = metadata.get(table, ("table", None))
        details = []
        for col in _columns(table, types):
            ref = (table, col.name)
            nullable, key = columns.get(ref, (None, None))
            dtype = types[col.name]
            details.append(
                {
                    "name": col.name,
                    "type": dtype,
                    "nullable": nullable,
                    "role": _role(dtype, key, ref in linked, col.marker),
                }
            )
        datasets[table] = {
            "name": table,
            "kind": kind,
            "rows": size,
            "rows_estimated": size is not None,
            "fields": {},
            "columns": details,
        }

    name = Path(str(database).replace("\\", "/")).name if database else ""
    return {
        "database": name if name and name != ":memory:" else "In memory",
        "datasets": datasets,
        "links": links,
        "metrics": {},
    }
