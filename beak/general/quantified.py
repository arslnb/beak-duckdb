"""Entity membership using independently scoped, correlated existence tests."""

import re
from dataclasses import dataclass

from .algebra import Field, InvalidPlan, ident
from .choices import alternatives, ask, best
from .report import constraints, periods
from .schema import Edge

_SIGNAL = re.compile(
    r"\b(?:both|either|neither|never|none|without|any|no|only|always|exclusively|"
    r"but (?:not|no)|at least one|not exists|all (?:of|their|its|the)|"
    r"every|some but|not all)\b"
    r"|\b(?:all|every)\b.+\b(?:have|had|has|are|were|satisfy|meet|exceed|above|below)\b",
    re.IGNORECASE,
)
_MODES = {
    "skip": "Ordinary report, not a test of group membership",
    "any": "At least one record satisfies A",
    "none": "No matching records, or none satisfying A",
    "both": "Must have A and B, possibly on different records",
    "either": "At least one of A or B",
    "neither": "No A and no B",
    "without": "At least one A but no B",
    "all": "At least one record and every record satisfies A",
    "vacuous": "Every record satisfies A, explicitly include empty groups",
    "some": "Some but not all records satisfy A",
}
_PAIR = {"both", "either", "without", "neither"}


def _source(anchor, tree, required):
    """Reorient the chosen tree and keep only branches used by a witness."""
    paths = {anchor: ()}
    while not required.issubset(paths):
        previous = len(paths)
        for edge in tree:
            if edge.right in paths:
                edge = edge.reverse()
            if edge.left in paths and edge.right not in paths:
                paths[edge.right] = (*paths[edge.left], edge)
        if len(paths) == previous:
            raise InvalidPlan("Disconnected witness")
    source = ident(anchor)
    for edge in dict.fromkeys(e for table in sorted(required) for e in paths[table]):
        keys = " AND ".join(
            f"{ident(edge.left)}.{ident(a)} = {ident(edge.right)}.{ident(b)}" for a, b in edge.pairs
        )
        source += f" JOIN {ident(edge.right)} ON {keys}"
    return source


@dataclass(frozen=True)
class Quantified:
    root: str
    tree: tuple[Edge, ...]
    keys: tuple[Field, ...]
    outputs: tuple[Field, ...]
    mode: str
    witness: str | None
    second_witness: str | None
    predicates: dict[str, tuple[Field, str]]
    descending: bool

    def sql(self):
        anchor = self.keys[0].table
        columns = list(dict.fromkeys((*self.keys, *self.outputs)))
        if any(f.table != anchor for f in columns) or len(self.outputs) != len(set(self.outputs)):
            raise InvalidPlan("Expected identifiers and labels from the entity table")
        alias = "_entities"
        while alias.casefold() in {self.root.casefold(), *(e.right.casefold() for e in self.tree)}:
            alias += "_"
        domain = [f"{f.sql} IS NOT NULL" for f in self.keys]
        if "entity" in self.predicates:
            field, test = self.predicates["entity"]
            if field.table != anchor:
                raise InvalidPlan("Unbound entity filter")
            domain.append(test)
        source = f"SELECT DISTINCT {', '.join(f.sql for f in columns)} FROM {ident(anchor)}"
        source += " WHERE " + " AND ".join(domain)
        aliases = {f: f"k{i}" for i, f in enumerate(columns)}

        def exists(slot, *, require=None, negate=False):
            witness = self.witness if slot == "a" else self.second_witness
            tables = {witness} if witness else set()
            tests = [f"{f.sql} = {alias}.{aliases[f]}" for f in self.keys]
            if "population" in self.predicates:
                field, condition = self.predicates["population"]
                tables.add(field.table)
                tests.append(condition)
            if slot in self.predicates:
                field, condition = self.predicates[slot]
                tables.add(field.table)
                if require is not None:
                    tests.append(condition if require else f"({condition}) IS NOT TRUE")
            elif self.mode in {"all", "vacuous", "some"}:
                raise InvalidPlan("Missing quantified condition")
            elif not tables or (self.mode in _PAIR and not witness):
                raise InvalidPlan("Missing witness population")
            relation = _source(anchor, self.tree, tables)
            prefix = "NOT " if negate else ""
            return f"{prefix}EXISTS (SELECT 1 FROM {relation} WHERE {' AND '.join(tests)})"

        condition = exists("a", require=True, negate=self.mode in {"none", "neither"})
        if self.mode in _PAIR:
            other = exists("b", require=True, negate=self.mode in {"without", "neither"})
            condition += (" OR " if self.mode == "either" else " AND ") + other
        elif self.mode in {"all", "vacuous", "some"}:
            # Unknown is not a successful universal test. Test non-emptiness
            # separately so the caller explicitly chooses vacuous truth.
            violation = exists("a", require=False, negate=self.mode != "some")
            if self.mode == "all":
                condition = exists("a")
            condition = violation if self.mode == "vacuous" else condition + " AND " + violation
        projection = ", ".join(aliases[f] for f in self.outputs) or "count(*)"
        names = ", ".join(aliases.values())
        sql = f"SELECT {projection}\nFROM ({source}) AS {alias}({names})\nWHERE {condition}"
        if self.outputs:
            order = list(dict.fromkeys((*self.outputs, *self.keys)))
            sql += "\nORDER BY " + ", ".join(
                aliases[f] + (" DESC" if i == 0 and self.descending else "")
                for i, f in enumerate(order)
            )
        return sql


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Offer bounded group tests without accepting any model-supplied SQL."""
    if not trees or not fields or not _SIGNAL.search(question):
        return
    width = int(shape["width"])
    if width < 1 or width > 5:
        return
    cols = {k: f.label for k, f in fields.items()}
    tables = {f"t{i}": t for i, t in enumerate(sorted({root, *(e.right for e in trees[0])}))}
    items = periods(question, today)
    predicates = {
        k: list(dict.fromkeys(constraints(f, items, question.casefold())))[:90]
        for k, f in fields.items()
    }
    testable = {k: cols[k] for k in cols if predicates[k]}
    tasks = {
        "mode": (
            "Which test determines qualifying entities? A and B are positive conditions, in mention order.",
            _MODES,
        ),
        "key": (
            "What identifier defines the entity being tested? Use its parent table for absent records.",
            cols,
        ),
        "key2": (
            "Is the entity identified by a second key as well?",
            {"none": "Single key"} | cols,
        ),
        "witness": (
            "What records are tested by A? Use automatic if the tested columns alone identify the records.",
            {"auto": "Use the condition fields"} | tables,
        ),
        "witness_b": (
            "For a separate condition B, which records are tested? Use automatic if there is no second test or its fields identify the records.",
            {"auto": "Use the condition fields"} | tables,
        ),
        "direction": (
            "Direction of the first displayed column?",
            {"asc": "Ascending", "desc": "Descending"},
        ),
        "tree": (
            "Which relationship roles are used?",
            {
                str(i): ", ".join(f"{e.left}.{a}={e.right}.{b}" for e in tree for a, b in e.pairs)
                or root
                for i, tree in enumerate(trees)
            },
        ),
    }
    for i in range(width):
        options = cols if width > 1 else cols | {"count": "Count qualifying entities"}
        tasks[f"out{i}"] = (f"Displayed entity field #{i + 1} in output order?", options)
    for slot, prompt in {
        "a": "Which field is tested by A? For unfiltered existence use none.",
        "b": "Which field is tested by B, if there are two independent conditions?",
        "population": "Is there a separate restriction shared by all tested records, such as a time interval? Exclude A and B.",
        "entity": "Is there a separate restriction on the entities themselves, independent of related records?",
    }.items():
        tasks[slot] = (prompt, {"none": "No condition"} | testable)
    state = request + "\n" + schema.describe(tables.values())
    first = ask(client, state, tasks)
    picked = best(first)
    if picked["mode"] == "skip":
        return
    filters = {}
    for slot in ("a", "b", "population", "entity"):
        key = picked[slot]
        if key != "none" and (slot != "b" or picked["mode"] in _PAIR):
            filters[slot] = (
                f"Select the positive condition for {slot} on {cols[key]}. The quantifier applies exclusions separately.",
                {f"v{i}": test for i, test in enumerate(predicates[key])},
            )
    votes = ask(client, state + "\nMembership: " + _MODES[picked["mode"]], filters)
    fixed = {"a", "b", "population", "entity", "mode"}
    votes.update({k: v for k, v in first.items() if k not in fixed})
    for chosen, changes in alternatives(votes, limit=24):
        keys = tuple(
            dict.fromkeys(fields[chosen[k]] for k in ("key", "key2") if chosen[k] in fields)
        )
        outputs = tuple(
            fields[chosen[f"out{i}"]] for i in range(width) if chosen[f"out{i}"] in fields
        )
        tests = {k: (fields[picked[k]], filters[k][1][chosen[k]]) for k in filters}
        yield (
            Quantified(
                root,
                tuple(trees[int(chosen["tree"])]),
                keys,
                outputs,
                picked["mode"],
                tables.get(chosen["witness"]),
                tables.get(chosen["witness_b"]),
                tests,
                chosen["direction"] == "desc",
            ),
            {"quantified": picked["mode"], "alternatives": changes},
        )
