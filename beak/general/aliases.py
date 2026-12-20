"""Find unordered pairs of entities linked by an equal attribute or shared records."""

import re
from dataclasses import dataclass, replace

from .algebra import InvalidPlan, Output, Plan, ident
from .choices import alternatives, ask
from .literals import limits

_SIGNAL = re.compile(
    r"\b(?:pairs?|pairings?|in common|co[- ]?occur\w*|overlap\w*|"
    r"share(?:d|s)? (?:the same|a|an|at least|more than|\d+)|"
    r"(?:have|with|having|of|in|on|at|from) (?:the )?(?:same|equal|identical|matching)|"
    r"(?:which|what|who|list|find)\b[^?.!]{0,100}\btogether)\b",
    re.IGNORECASE,
)
_LAYOUTS = {
    "names": "Only the two entity labels",
    "value": "Two labels followed by the matching attribute or group",
    "group": "Matching attribute or group first, followed by the two labels",
    "overlap": "Two labels followed by number of distinct shared records",
    "total": "One total count of qualifying pairs",
}


@dataclass(frozen=True)
class Pairs:
    """The source projects an entity label and shared key, optionally a unique ID."""

    source: Plan
    layout: str
    minimum: int = 1
    sort: int = 1
    descending: bool = False
    limit: int | None = None

    @property
    def root(self):
        return self.source.root

    @property
    def tree(self):
        return self.source.tree

    def sql(self):
        if (
            self.layout not in _LAYOUTS
            or self.minimum < 1
            or (self.limit is not None and self.limit < 1)
        ):
            raise InvalidPlan("Invalid pair layout or minimum")
        columns = ["label", "shared"]
        ordered = "a.label < b.label"
        keys = "a.label, b.label"
        if len(self.source.outputs) == 3:
            columns.append("entity")
            # Tie-break non-unique labels by ID, preserving pairs of different
            # entities with the same display label.
            ordered = "(a.label < b.label OR (a.label = b.label AND a.entity < b.entity))"
            keys += ", a.entity, b.entity"
        elif len(self.source.outputs) != 2:
            raise InvalidPlan("Expected entity and common key")
        # Avoid shadowing an actual table when naming the common relation.
        tables = {self.root.casefold(), *(edge.right.casefold() for edge in self.tree)}
        alias = "memberships"
        while alias in tables:
            alias += "_"
        relation = ident(alias)
        # A duplicated association must contribute exactly one occurrence.
        source = replace(self.source, distinct=True)
        sql = f"WITH {relation}({', '.join(columns)}) AS (\n{source.sql()}\n)\n"
        projection = ["a.label AS member_a", "b.label AS member_b"]
        if self.layout == "value":
            projection.append("a.shared")
        elif self.layout == "group":
            projection.insert(0, "a.shared")
        elif self.layout == "overlap":
            projection.append("count(*) AS overlap_count")
        links = (
            f"SELECT {', '.join(projection)}\nFROM {relation} a JOIN {relation} b "
            f"ON a.shared = b.shared AND {ordered}"
        )
        if self.layout in {"value", "group"}:
            if self.minimum > 1:
                links += f"\nQUALIFY count(*) OVER (PARTITION BY {keys}) >= {int(self.minimum)}"
        else:
            links += f"\nGROUP BY {keys}"
            if self.minimum > 1:
                links += f"\nHAVING count(*) >= {int(self.minimum)}"
        if self.layout == "total":
            return sql + f"SELECT count(*) FROM ({links}) AS matches"
        positions = list(range(1, len(projection) + 1))
        if self.sort not in positions:
            raise InvalidPlan("Invalid primary sort key")
        positions.remove(self.sort)
        order = [str(int(self.sort)) + (" DESC" if self.descending else ""), *map(str, positions)]
        sql += links + "\nORDER BY " + ", ".join(order)
        if self.limit is not None:
            sql += f"\nLIMIT {int(self.limit)}"
        return sql


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Bind two roles of a single relation. The model chooses catalog keys only."""
    if not trees or len(fields) < 2 or not _SIGNAL.search(question):
        return
    cols = {k: field.label for k, field in fields.items()}
    numbers = limits(question)
    counts = {key: str(n) for key, n in numbers.items()}
    tasks = {
        "entity": ("Which single field is shown twice, once for each member of the pair?", cols),
        "shared": (
            "What one matching attribute or common record identifier connects the two members? For co-occurrences use the key of the shared event.",
            cols,
        ),
        "identity": (
            "Must different entities with identical labels be distinguished by another identifier?",
            {"label": "The displayed value identifies a member"} | cols,
        ),
        "layout": ("Which columns does the user want, in order?", _LAYOUTS),
        "minimum": (
            "Minimum number of shared records per pair? Ignore limits on how many pairs to return.",
            {"none": "One match is sufficient"} | counts,
        ),
        "strict": (
            "Does the overlap have to be strictly greater than the stated threshold?",
            {"no": "No, at least or unspecified", "yes": "Yes, strictly more than"},
        ),
        "sort": (
            "Primary sort key by final output position? Tie breaks follow the remaining output order.",
            {"1": "First column (default)", "2": "Second column", "3": "Third column"},
        ),
        "direction": ("Primary sort direction?", {"asc": "Ascending", "desc": "Descending"}),
        "limit": (
            "Maximum number of pairs to return? Ignore thresholds on shared records.",
            {"none": "Unlimited", "one": "Single winner"} | counts,
        ),
        "tree": (
            "Which relationships connect the entity to the matching value?",
            {
                str(i): ", ".join(f"{e.left}.{a}={e.right}.{b}" for e in tree for a, b in e.pairs)
                or root
                for i, tree in enumerate(trees)
            },
        ),
    }
    votes = ask(client, request + "\n" + schema.describe({f.table for f in fields.values()}), tasks)
    for chosen, changes in alternatives(votes, limit=24):
        label, shared = fields[chosen["entity"]], fields[chosen["shared"]]
        if label == shared:
            continue
        identity = fields.get(chosen["identity"])
        outputs = [Output(label), Output(shared)]
        if identity and identity.table == label.table and identity not in {label, shared}:
            outputs.append(Output(identity))
        source = Plan(root, tuple(trees[int(chosen["tree"])]), tuple(outputs))
        threshold = numbers.get(chosen["minimum"])
        minimum = threshold + int(chosen["strict"] == "yes") if threshold else 1
        yield (
            Pairs(
                source,
                chosen["layout"],
                minimum,
                int(chosen["sort"]),
                chosen["direction"] == "desc",
                numbers.get(chosen["limit"], 1 if chosen["limit"] == "one" else None),
            ),
            {"pairs": changes},
        )
