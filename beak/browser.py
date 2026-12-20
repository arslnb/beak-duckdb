"""Read a bounded local preview of a relation in the planner's schema."""

import math

import duckdb

from .general.algebra import ident
from .general.schema import Schema
from .query import bounded_execute

PAGE_SIZE = 8
MAX_CELL_CHARS = 4096
PARAMETERS = {"dataset", "sort", "direction", "offset", "q"}
_PLAIN = {
    "BOOLEAN",
    "TINYINT",
    "SMALLINT",
    "INTEGER",
    "BIGINT",
    "HUGEINT",
    "UTINYINT",
    "USMALLINT",
    "UINTEGER",
    "UBIGINT",
    "UHUGEINT",
    "FLOAT",
    "DOUBLE",
}


def _cell(value):
    # Preserve large identifiers exactly in JavaScript and emit only valid JSON.
    if isinstance(value, int) and abs(value) >= 2**53:
        return str(value)
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, str) and len(value) > MAX_CELL_CHARS:
        return value[:MAX_CELL_CHARS] + "…"
    return value


def preview(con: duckdb.DuckDBPyConnection, schema: Schema, params: dict[str, list[str]]) -> dict:
    """Accept parse_qs parameters. Only catalog identifiers enter SQL as names."""
    if (
        not isinstance(params, dict)
        or params.keys() - PARAMETERS
        or any(
            not isinstance(v, list) or len(v) != 1 or not isinstance(v[0], str)
            for v in params.values()
        )
    ):
        raise ValueError("Invalid preview parameters.")
    values = {k: v[0] for k, v in params.items()}
    table = values.get("dataset")
    columns = schema.tables.get(table)
    if not columns:
        raise ValueError("Unknown preview dataset.")
    sort = values.get("sort", next(iter(columns)))
    direction = values.get("direction", "asc")
    offset = values.get("offset", "0")
    search = values.get("q", "")
    if sort not in columns or direction not in {"asc", "desc"}:
        raise ValueError("Invalid preview sort.")
    if not offset.isascii() or not offset.isdecimal() or len(offset) > 18 or len(search) > 120:
        raise ValueError("Invalid preview range or search.")
    offset = int(offset)

    refs = {c: "src." + ident(c) for c in columns}
    source = f"FROM {ident(table)} AS src"
    bindings = {}
    if search:
        bindings["q"] = search
        source += " WHERE " + " OR ".join(
            f"contains(lower(CAST({ref} AS VARCHAR)), lower($q))" for ref in refs.values()
        )
    counts, _ = bounded_execute(con, f"SELECT count(*) {source}", params=bindings, limit=1)
    total = counts[0][0]
    rows = []
    if offset < total:
        # Render nested, binary and high precision types inside DuckDB. The
        # preview truncates large cells only after filtering and native sorting.
        projection = ", ".join(
            ref if columns[c] in _PLAIN else f"left(CAST({ref} AS VARCHAR), {MAX_CELL_CHARS + 1})"
            for c, ref in refs.items()
        )
        order = [f"{refs[sort]} {direction} NULLS LAST"]
        order.extend(f"{ref} ASC NULLS LAST" for c, ref in refs.items() if c != sort)
        page, _ = bounded_execute(
            con,
            f"SELECT {projection} {source} ORDER BY {', '.join(order)} LIMIT $limit OFFSET $offset",
            params={**bindings, "limit": PAGE_SIZE, "offset": offset},
            limit=PAGE_SIZE,
            max_columns=None,
        )
        rows = [[_cell(v) for v in row] for row in page]
    return {
        "dataset": table,
        "rows": rows,
        "total": total,
        "limit": PAGE_SIZE,
        "offset": offset,
        "sort": sort,
        "direction": direction,
        "q": search,
    }
