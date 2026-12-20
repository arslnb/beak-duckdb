"""Request-local composite event joins. Never install these as lookup edges."""

import re
from itertools import product
from math import prod

from .choices import ask
from .literals import _QUOTED
from .schema import Edge, _columns, _entity, _words

_LINK = re.compile(
    r"\b(?:match(?:ing|ed)?|join(?:ing|ed)?|link(?:ing|ed)?|pair(?:ing|ed)?)\b"
    r"(?P<tables>[^.;?!\n]{0,180}?)\b(?:on|by|using|via)\b\s+",
    re.IGNORECASE,
)
_NEGATED = re.compile(r"\b(?:not|never|without|avoid|\w+n['’]t)\s+$", re.IGNORECASE)
_STOP = re.compile(
    r"[;?!\n]|\.(?!\w)|\b(?:then|where|sort(?:ed)? by|order(?:ed)? by|group(?:ed)? by)\b|"
    r"(?:,|\band\b)\s*(?:return|show|display|report|filter|keeping|keep|excluding|limit|only when)\b",
    re.IGNORECASE,
)
_SPLIT = re.compile(r"\s*(?:,\s*(?:and\b)?|[+&]|\band\b)\s*", re.IGNORECASE)
_MAX_OPTIONS = 8


def _mentioned(phrase, tables):
    """Match whole singular or plural table names, preferring longer names."""
    words = _words(phrase)
    named = {}
    for name in tables:
        named.setdefault(_entity(name), []).append(name)
    result = []
    i = 0
    while i < len(words):
        for stop in range(min(len(words), i + 6), i, -1):
            names = named.get(_entity(" ".join(words[i:stop])))
            if names:
                if len(names) != 1:
                    return None
                result.append(names[0])
                i = stop
                break
        else:
            i += 1
    return list(dict.fromkeys(result))


def _requests(text, tables, links):
    for i, link in enumerate(links):
        before = text[: link.start()]
        if _NEGATED.search(before) or re.search(
            r"\b(?:no|or|not|without|except|excluding)\b|"
            r"\b(?:order|group|sort|filter|rank)(?:ed|ing)?\s*$",
            link["tables"],
            re.IGNORECASE,
        ):
            return
        names = _mentioned(link["tables"], tables)
        if names is None:
            return
        # Do not silently shorten an explicit list if one member is unknown.
        members = [s for s in _SPLIT.split(link["tables"]) if s.strip()]
        if len(members) > len(names) and len(members) > 1:
            return
        if len(names) < 2 and i == 0:
            # "For A and B, match on ..." or "A matched with B on ..."
            previous = _mentioned(re.split(r"[.;?!\n]", before)[-1][-180:], tables)
            if names and (not previous or len(previous) != 1 or previous == names):
                return
            names = (previous or []) + names
        if not 2 <= len(names) <= 3:
            return
        end = links[i + 1].start() if i + 1 < len(links) else len(text)
        tail = text[link.end() : end]
        phrase = _STOP.split(tail, maxsplit=1)[0]
        if i + 1 < len(links) or re.match(r"\w", tail[len(phrase) :]):
            phrase = re.sub(r"\band\s*$", "", phrase, flags=re.IGNORECASE)
        phrase = phrase.strip(" ,()")
        if len(phrase) > 240 or re.search(
            r"\b(?:or|either|not|except)\b|[.<>=]", phrase, re.IGNORECASE
        ):
            return
        parts = _SPLIT.split(phrase)
        if not 2 <= len(parts) <= 5:
            return
        keys = []
        for part in parts:
            part = re.sub(
                r"^(?:(?:both|the|their|same|shared|matching|common)\s+)+",
                "",
                part.strip(),
                flags=re.IGNORECASE,
            )
            if not _words(part):
                return
            keys.append(part)
        yield names, keys


def _marker(word):
    if word in {"key", "id", "identifier", "sk", "pk", "fk"}:
        return "id"
    return "number" if word in {"number", "no", "num"} else word


def _matches(key, columns):
    # Prefer an exact catalog spelling. Otherwise allow a common table
    # namespace prefix and an unstated key marker (e.g. noun vs noun_id).
    raw = "".join(_words(key))
    exact = [col for col in columns if "".join(_words(col.name)) == raw]
    if exact:
        return exact
    [wanted] = _columns("", {key: ""})
    return [
        col
        for col in columns
        if col.stem
        and col.stem == wanted.stem
        and (not wanted.marker or _marker(wanted.marker) == _marker(col.marker))
    ]


def _joins(schema, tables, keys):
    columns = [_columns(t, schema.tables[t]) for t in tables]
    candidates = []
    for key in keys:
        choices = [_matches(key, cols) for cols in columns]
        if not all(choices) or any(len(group) > _MAX_OPTIONS for group in choices):
            return
        mappings = [
            tuple(c.name for c in group)
            for group in product(*choices)
            if len({c.kind for c in group}) == 1
            and len({_marker(c.marker) for c in group if c.marker}) <= 1
        ]
        if not mappings or len(mappings) > _MAX_OPTIONS:
            return
        candidates.append(mappings)
    if prod(map(len, candidates)) > _MAX_OPTIONS**2:
        return
    for mapping in product(*candidates):
        # Every requested component must use a distinct column on every side.
        if any(len(set(side)) != len(keys) for side in zip(*mapping, strict=True)):
            continue
        yield tuple(
            Edge(tables[0], t, tuple((row[0], row[i]) for row in mapping), 1.0)
            for i, t in enumerate(tables[1:], 1)
        )


def _orient(root, edges):
    """Visit one side of each equality before referring to it in a JOIN."""
    reached = {root}
    remaining = list(edges)
    tree = []
    while remaining:
        for edge in remaining:
            if (edge.left in reached) != (edge.right in reached):
                remaining.remove(edge)
                step = edge if edge.left in reached else edge.reverse()
                reached.add(step.right)
                tree.append(step)
                break
        else:
            return None
    return tree


def _extend(schema, selected, root, edges):
    """Attach selected lookups without replacing a required event equality."""
    joined = {t for e in edges for t in (e.left, e.right)}
    if len(joined) > 3 or len(edges) != len(joined) - 1:
        return
    extra = []
    while joined != selected:
        paths = {}
        for edge in schema.edges:
            if edge.left in joined and edge.right in selected - joined and schema.is_lookup(edge):
                paths.setdefault(edge.right, []).append(edge)
        if not paths:
            return
        table = min(paths)
        extra.append(list(dict.fromkeys(paths[table])))
        if prod(map(len, extra)) > _MAX_OPTIONS:
            return
        joined.add(table)
    for links in product(*extra):
        tree = _orient(root, (*edges, *links))
        if tree:
            yield tree


def additional(client, schema, selected, root, request, question):
    """Return only supplemental trees. The caller retains ordinary catalog paths."""
    selected = set(selected)
    if not 2 <= len(selected) <= 9 or root not in selected or not selected <= schema.tables.keys():
        return []
    text = _QUOTED.sub("?", question)
    links = list(_LINK.finditer(text))
    if not 1 <= len(links) <= 2:
        return []
    clauses = list(_requests(text, schema.tables, links))
    if len(clauses) != len(links) or any(set(names) - selected for names, _ in clauses):
        return []
    choices = []
    for names, keys in clauses:
        possibilities = []
        for edges in _joins(schema, names, keys):
            possibilities.append(edges)
            if len(possibilities) > _MAX_OPTIONS:
                return []
        if not possibilities:
            return []
        choices.append(possibilities)
    offered = {}
    for combination in product(*choices):
        edges = tuple(edge for group in combination for edge in group)
        for tree in _extend(schema, selected, root, edges):
            offered[tuple(tree)] = tree
            if len(offered) > _MAX_OPTIONS:
                return []
    if len(offered) <= 1:
        return list(offered.values())
    options = {f"p{i}": tree for i, tree in enumerate(offered.values())}
    descriptions = {
        k: " AND ".join(f"{e.left}.{a}={e.right}.{b}" for e in tree for a, b in e.pairs)
        for k, tree in options.items()
    }
    task = (
        "Which complete set of equalities matches the requested records? Decline if the named roles or composite keys are ambiguous.",
        {"none": "No clear match"} | descriptions,
    )
    vote = ask(client, request, {"event_link": task})["event_link"]["choice"]
    return [options[vote]] if vote in options else []
