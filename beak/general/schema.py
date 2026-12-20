"""Catalog-only relationship discovery and bounded join tree enumeration."""

from __future__ import annotations

import heapq
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import combinations, count

import duckdb

# DuckDB expands an enum's entire vocabulary in data_type, including inside
# STRUCT, MAP and list types. A label may contain parentheses or doubled quotes.
_ENUM_START = re.compile(r"\bENUM\s*\(\s*(?=')", re.IGNORECASE)
_LABEL = r"'(?:[^']++|'')*+'"
_ENUM = re.compile(_ENUM_START.pattern + rf"{_LABEL}(?:\s*,\s*{_LABEL})*+\s*\)", re.IGNORECASE)


def _metadata_type(kind):
    if not _ENUM_START.search(kind):
        return kind
    result = _ENUM.sub("ENUM", kind)
    # If a declaration is incomplete, never publish the remaining labels.
    return "UNKNOWN" if _ENUM_START.search(result) else result


@dataclass(frozen=True)
class Edge:
    left: str
    right: str
    pairs: tuple[tuple[str, str], ...]
    score: float

    def reverse(self) -> Edge:
        return Edge(self.right, self.left, tuple((b, a) for a, b in self.pairs), self.score)


def _words(name):
    return re.findall(r"[a-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower())


def _entity(name):
    words = _words(name)
    # Structural affixes in dimensional models don't usually occur in the keys.
    bare = [w for w in words if w not in {"dim", "dimension", "fact", "tbl", "table"}]
    noun = "".join(bare or words)
    if noun.endswith("ies"):
        return noun[:-3] + "y"
    if noun.endswith("s") and not noun.endswith(("ss", "us", "is")):
        return noun[:-1]
    return noun


def _affinity(stem, entity, *, role=True):
    if not stem or not entity:
        return 0
    if stem == entity:
        return 0.95
    if role and stem.endswith(entity) and len(entity) > 2:  # role-qualified reference
        return 0.87
    if len(stem) >= 3 and entity.startswith(stem):
        return 0.81
    if len(stem) >= 3 and (entity[:1] + re.sub("[aeiou]", "", entity[1:])).startswith(stem):
        return 0.78
    return 0


def _type_group(sql_type):
    if re.fullmatch(r"U?(TINY|SMALL|BIG|HUGE)?INT(EGER)?|DECIMAL\(\d+,0\)", sql_type):
        return "integer"
    return sql_type


@dataclass(frozen=True)
class _Column:
    name: str
    kind: str
    stem: str
    marker: str
    tail: str


def _columns(table, types):
    names = {name: _words(name) for name in types}
    entity = _entity(table)
    initials = "".join(w[0] for w in _words(table))
    # Many schemas namespace every attribute with a short table alias.
    prefixes = Counter(words[0] for words in names.values() if len(words) > 1)
    result = []
    for name, words in names.items():
        if (
            len(words) > 1
            and (len(words) > 2 or prefixes[words[0]] >= 2)
            and len(words[0]) <= 3
            and prefixes[words[0]] > len(types) / 2
            and words[0] != entity
            and (len(words[0]) <= 2 or words[0] == initials or entity.startswith(words[0]))
        ):
            words = words[1:]
        marker = ""
        if words and words[-1] in {
            "id",
            "key",
            "sk",
            "pk",
            "fk",
            "uuid",
            "guid",
            "code",
            "number",
            "no",
            "identifier",
        }:
            marker = words[-1]
            words = words[:-1]
        elif words and (match := re.fullmatch(r"(.+?)(key|id)", words[-1])):
            words = [*words[:-1], match[1]]
            marker = match[2]
        tail = words[-1] if len(words) > 1 else ""
        result.append(_Column(name, _type_group(types[name]), "".join(words), marker, tail))
    return result


def _match(source, target, entity):
    if source.kind != target.kind or not source.stem:
        return 0
    if target.stem and source.stem == target.stem and source.marker == target.marker:
        return 0.96
    if not source.marker or (
        target.marker in {"code", "number", "no"} and target.marker != source.marker
    ):
        return 0
    if target.stem and source.stem.endswith(target.stem) and len(target.stem) > 2:
        return 0.91 if source.marker == target.marker else 0.77
    if target.marker:
        affinity = _affinity(source.stem, entity) or 0.9 * _affinity(source.tail, entity)
        return affinity * (1 if source.marker == target.marker else 0.82)
    return 0


def _keys(columns, unique):
    entities = {t: _entity(t) for t in columns}
    for table, cols in columns.items():
        if unique[table]:
            by_name = {c.name: c for c in cols}
            for key in unique[table]:
                yield table, [by_name[n] for n in key]
            continue
        for c in cols:
            if not c.marker:
                continue
            if not c.stem:
                if c.marker in {"id", "key", "sk", "pk", "uuid", "guid"}:
                    yield table, [c]
                continue
            # A prefix abbreviation is weak evidence if another table is a
            # better named owner, or if this table combines multiple entities.
            affinity = _affinity(c.stem, entities[table], role=False)
            if not affinity:
                continue
            if affinity < 0.95 and any(
                _affinity(c.stem, name, role=False) > affinity for name in entities.values()
            ):
                continue
            if any(
                other.marker and other.stem and c.stem + other.stem == entities[table]
                for other in cols
            ):
                continue
            yield table, [c]


def _references(sources, key, entity):
    # Composite keys are all-or-nothing. Never turn an individual component
    # into a second, less constrained join.
    matches = []
    for target in key:
        options = [
            (score, (s.name, target.name)) for s in sources if (score := _match(s, target, entity))
        ]
        if not options:
            return
        if len(key) == 1:
            for score, pair in options:
                yield score, (pair,)
            return
        matches.append(max(options))
    if len({pair[0] for _, pair in matches}) == len(key):
        yield min(score for score, _ in matches), tuple(pair for _, pair in matches)


def _compound_keys(columns, unique):
    """Recover shortened compound owner names conservatively.

    A dimensional table sometimes prefixes every attribute with the same
    namespace, then calls its key only by the final noun. Require the leading
    column to be a compatible key and the reference alias to have one owner.
    """
    aliases = defaultdict(set)
    for t, cols in columns.items():
        words = [w for w in _words(t) if w not in {"dim", "fact", "tbl", "table", "dimension"}]
        if len(words) < 2 or not cols or unique[t]:
            continue
        key = cols[0]
        if key.marker not in {"id", "sk", "key", "fk", "pk"} or not key.stem:
            continue
        tail = _entity(words[-1])
        prefix = "".join(w[0] for w in words[:-1])
        if not (tail.startswith(key.stem) or key.stem == _entity(t)):
            continue
        for n in range(3, len(tail) + 1):
            for stem in (tail[:n], prefix + tail[:n], "".join(words[:-1]) + tail[:n]):
                aliases[stem, key.kind, key.marker].add((t, key.name))
    for t, cols in columns.items():
        if unique[t]:
            continue
        for col in cols:
            if not col.stem or not col.marker:
                continue
            for alias in [col.stem, col.tail]:
                candidates = aliases.get((alias, col.kind, col.marker), ())
                if len(candidates) == 1:
                    ((owner, key),) = candidates
                    if t != owner:
                        yield Edge(t, owner, ((col.name, key),), 0.84)
                    break


def _infer(tables, unique, declared):
    columns = {t: _columns(t, types) for t, types in tables.items()}
    known = {(e.left, a) for e in declared for a, _ in e.pairs}
    sources = {t: [s for s in cols if (t, s.name) not in known] for t, cols in columns.items()}
    owners = set()
    best = {}
    for right, key in _keys(columns, unique):
        owners.add(right)
        for left, cols in sources.items():
            if left == right:
                continue
            for score, pairs in _references(cols, key, _entity(right)):
                # Prefer exactly matching key suffixes when both natural
                # and surrogate keys are available on the same relation.
                slot = left, right, tuple(a for a, _ in pairs)
                if not unique[right]:
                    score *= 0.93
                if slot not in best or score > best[slot].score:
                    best[slot] = Edge(left, right, pairs, score)

    for edge in _compound_keys(columns, unique):
        if (edge.left, edge.pairs[0][0]) in known:
            continue
        slot = edge.left, edge.right, (edge.pairs[0][0],)
        if slot not in best:
            best[slot] = edge
    edges = []
    seen = set()
    linked = set()
    for edge in sorted([*declared, *best.values()], key=lambda e: -e.score):
        if (edge.left, edge.right, edge.pairs) in seen:
            continue
        seen.add((edge.right, edge.left, edge.reverse().pairs))
        linked.add(frozenset((edge.left, edge.right)))
        edges.append(edge)

    # A keyless association can be identified by a combination of references.
    # Require several matching key stems to avoid joining facts on one shared FK.
    key_names = {
        t: {(c.stem, c.marker, c.kind): c.name for c in cols if c.marker and c.stem}
        for t, cols in columns.items()
    }
    for left, right in combinations(columns, 2):
        if left in owners and right in owners:
            continue
        if frozenset((left, right)) in linked:
            continue
        if any(len(key) > 1 for t in (left, right) for key in unique[t]):
            continue
        a, b = key_names[left], key_names[right]
        # A shared collection of foreign keys does not establish the
        # grain of two measurement tables. A named association can still
        # carry attributes when its name explicitly combines the keys.
        if (
            a.keys() == b.keys()
            and all(any(not c.marker for c in columns[t]) for t in (left, right))
            and not (
                len(a) == 2
                and any(
                    _entity(t) == x + y
                    for t in (left, right)
                    for x, _, _ in a
                    for y, _, _ in b
                    if x != y
                )
            )
        ):
            continue
        # Require coverage of the full candidate key on the association.
        # Two measurements can easily have several dimensions in common.
        if (left not in owners and a.keys() <= b.keys()) or (
            right not in owners and b.keys() <= a.keys()
        ):
            pairs = tuple((column, b[k]) for k, column in a.items() if k in b)
            if len(pairs) >= 2:
                edges.append(Edge(left, right, pairs, 0.67))
    return sorted(edges, key=lambda e: -e.score)


@dataclass
class Schema:
    tables: dict[str, dict[str, str]]
    edges: list[Edge]
    terms: dict[tuple[str, str], tuple[str, ...]] = field(default_factory=dict, repr=False)
    unique_keys: dict[str, tuple[tuple[str, ...], ...]] = field(default_factory=dict, repr=False)
    indexed_keys: dict[str, tuple[tuple[str, ...], ...]] = field(default_factory=dict, repr=False)

    def __post_init__(self):
        # Sanitize once, before building either schema descriptions or typed
        # field choices. Preserve the caller's mapping and physical identifiers.
        self.tables = {
            t: {c: _metadata_type(kind) for c, kind in columns.items()}
            for t, columns in self.tables.items()
        }

    def is_lookup(self, edge):
        """Check the entire target key, including every part of a composite."""
        target = {b for _, b in edge.pairs}
        return any(
            key and set(key) <= target
            for mapping in (self.unique_keys, self.indexed_keys)
            for key in mapping.get(edge.right, ())
        )

    def _index_lookups(self, con, limit=250_000):
        """Confirm inferred lookup keys on a complete, bounded local snapshot.

        A prefix can disprove uniqueness but cannot prove it. Larger targets,
        missing values and empty tables give no evidence. Never retain key values.
        """
        from .algebra import ident

        self.indexed_keys.clear()
        targets = dict.fromkeys(
            (e.right, tuple(b for _, b in e.pairs))
            for e in self.edges
            if e.pairs and not self.is_lookup(e)
        )
        for table, columns in targets:
            keys = ", ".join(map(ident, columns))
            present = " AND ".join(f"{ident(c)} IS NOT NULL" for c in columns)
            try:
                n, complete, distinct = con.execute(
                    f"SELECT count(*), count(*) FILTER (WHERE {present}), "
                    f"count(DISTINCT ({keys})) FROM "
                    f"(SELECT {keys} FROM {ident(table)} LIMIT ?)",
                    [limit + 1],
                ).fetchone()
            except duckdb.Error:
                continue
            if 0 < n <= limit and n == complete == distinct:
                self.indexed_keys[table] = (*self.indexed_keys.get(table, ()), columns)

    def index_categories(self, con):
        """Opt-in local snapshot of lookup uniqueness and small text vocabularies."""

        def ident(name):
            return '"' + name.replace('"', '""') + '"'

        self._index_lookups(con)
        self.terms.clear()
        for table, cols in self.tables.items():
            for col, kind in cols.items():
                if kind != "VARCHAR":
                    continue
                key = ident(col)
                labels = con.execute(
                    f"SELECT DISTINCT {key} FROM (SELECT {key} FROM {ident(table)} LIMIT 5000) WHERE {key} IS NOT NULL LIMIT 101"
                ).fetchall()
                if 0 < len(labels) <= 100 and all(0 < len(label) <= 64 for (label,) in labels):
                    self.terms[table, col] = tuple(sorted(label for (label,) in labels))
        return self

    @classmethod
    def from_connection(cls, con) -> Schema:
        """Inspect names and types visible in the current schema, including temporary views."""
        tables = {}
        catalogs = {}
        for db, table, col, kind in con.execute("""
            SELECT database_name, table_name, column_name, data_type
            FROM duckdb_columns()
            WHERE NOT internal AND (
                (database_name = current_database() AND schema_name = current_schema())
                OR database_name = 'temp')
            ORDER BY table_name, database_name = 'temp' DESC, column_index
        """).fetchall():
            if catalogs.setdefault(table, db) == db:
                tables.setdefault(table, {})[col] = kind
        names = {t.casefold(): t for t in tables}
        unique = defaultdict(list)
        declared = []
        for db, table, kind, cols, ref, targets in con.execute("""
            SELECT database_name, table_name, constraint_type, constraint_column_names,
                   referenced_table, referenced_column_names
            FROM duckdb_constraints()
            WHERE constraint_type IN ('PRIMARY KEY','UNIQUE','FOREIGN KEY')
              AND (schema_name = current_schema() OR database_name = 'temp')
            ORDER BY table_name, constraint_index
        """).fetchall():
            if catalogs.get(table) != db:
                continue
            canonical = {c.casefold(): c for c in tables[table]}
            cols = [canonical[c.casefold()] for c in cols]
            if kind != "FOREIGN KEY":
                unique[table].append(cols)
            elif (right := names.get(ref.casefold())) and right != table and catalogs[right] == db:
                other = {c.casefold(): c for c in tables[right]}
                pairs = tuple((a, other[b.casefold()]) for a, b in zip(cols, targets, strict=True))
                declared.append(Edge(table, right, pairs, 1.0))
        keys = {table: tuple(map(tuple, cols)) for table, cols in unique.items() if cols}
        return cls(tables, _infer(tables, unique, declared), unique_keys=keys)

    def describe(self, tables=None) -> str:
        selected = self.tables if tables is None else set(tables)
        lines = [
            f"{t}(" + ", ".join(f"{c} {kind}" for c, kind in columns.items()) + ")"
            for t, columns in self.tables.items()
            if t in selected
        ]
        for e in self.edges:
            if e.left in selected and e.right in selected:
                lines.append(" AND ".join(f"{e.left}.{a}={e.right}.{b}" for a, b in e.pairs))
        return "\n".join(lines)

    def trees(self, root: str, tables: set[str], limit=3) -> list[list[Edge]]:
        """Grow a tree by shortest paths, then seek alternatives by omitting used edges."""
        if root not in self.tables or not set(tables).issubset(self.tables) or limit <= 0:
            return []
        graph = defaultdict(list)
        for i, e in enumerate(self.edges):
            graph[e.left].append((i, e))
            graph[e.right].append((i, e.reverse()))
        seq = count()

        def edge_cost(edge):
            # A small preference for a direct lookup can settle a close
            # name match. It cannot outweigh a full extra hop.
            return 1 / edge.score + (0 if edge.left == root else 0.08)

        def grow(excluded):
            joined = {root}
            tree = []
            while not joined.issuperset(tables):
                # When equally plausible lookups exist on both the event
                # and a dimension, prefer the event's own role. Reaching a
                # dimension first should never make its name a tiebreaker.
                seed = [root, *sorted(joined - {root})]
                queue = [(0, next(seq), name, []) for name in seed]
                visited = set()
                while queue:
                    cost, _, t, path = heapq.heappop(queue)
                    if t in visited:
                        continue
                    visited.add(t)
                    if t in tables and t not in joined:
                        joined.update(e.right for _, e in path)
                        tree.extend(path)
                        break
                    for i, e in graph[t]:
                        if i not in excluded and e.right not in visited:
                            heapq.heappush(
                                queue, (cost + edge_cost(e), next(seq), e.right, path + [(i, e)])
                            )
                else:
                    return None
            return tree

        results = []
        candidates = []
        seen = set()

        def offer(excluded):
            tree = grow(excluded)
            if tree is None:
                return
            key = frozenset(i for i, _ in tree)
            if key not in seen:
                seen.add(key)
                heapq.heappush(
                    candidates, (sum(edge_cost(e) for _, e in tree), next(seq), tree, excluded)
                )

        offer(frozenset())
        while candidates and len(results) < limit:
            _, _, tree, excluded = heapq.heappop(candidates)
            results.append([e for _, e in tree])
            if len(results) < limit:
                for i, edge in tree:
                    offer(excluded | {i})
                    # Several roles on one owner can otherwise consume the
                    # entire menu before a second source is even considered.
                    family = {j for j, e in graph[edge.left] if e.right == edge.right}
                    if len(family) > 1:
                        offer(excluded | family)
        return results
