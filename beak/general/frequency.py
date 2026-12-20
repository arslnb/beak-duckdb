"""Count qualifying records per entity, then count entities at each observed size."""

import re
from dataclasses import dataclass

from .algebra import Field, InvalidPlan, Output, Plan
from .branches import _paths
from .choices import alternatives, ask, best
from .literals import _QUOTED, limits
from .ranges import composite_constraints
from .report import DIRECTIONS, Report, _sort, constraints, periods
from .text_predicates import text_constraints

_COUNT = re.compile(r"\b(?:counts?|number(?:s)? of|how many)\b")
_DISTRIBUTION = re.compile(
    r"\b(?:distributions?|frequency (?:table|of (?:each )?(?:\w+ )?counts?))\b"
)
_RECOUNT = re.compile(
    r"\b(?:that many|that (?:same )?(?:count|number)|same (?:count|number)|"
    r"(?:by|each|every) (?:the |their )?(?:distinct |possible |different )?number of|"
    r"by how many|(?:by|with each|for each distinct) (?:the |their )?(?:\w+ )?counts?|"
    r"for each (?:\w+ )?count(?=\s*[,.:]|\s+how many|$))\b"
)
_BIN = re.compile(r"\b(?:bins?|buckets?|intervals?) (?:of |(?:of )?width )([1-9]\d{0,5})\b")
_EXCLUDE = re.compile(r"\b(?:except|exclud\w*|ignor\w*|omit\w*|without|skip\w*|filter out)\b")


def _relevant(text):
    if re.search(r"\bhistograms?\b", text):
        return True
    if _DISTRIBUTION.search(text) and (_COUNT.search(text) or re.search(r"\bper\b", text)):
        return True
    return len(_COUNT.findall(text)) >= 2 and _RECOUNT.search(text)


@dataclass(frozen=True)
class Frequency:
    inner: Report
    outputs: tuple[Field | str, ...]
    include_zero: bool
    order: tuple
    limit: int | None
    step: int = 1

    @property
    def root(self):
        return self.inner.root

    @property
    def tree(self):
        return self.inner.tree

    def sql(self):
        if not self.outputs or len(set(self.outputs)) != len(self.outputs):
            raise InvalidPlan("Repeated histogram column")
        if "size" not in self.outputs or not set(self.outputs).intersection(
            {"frequency", "fraction", "percent"}
        ):
            raise InvalidPlan("A histogram needs a count and its frequency")
        *keys, metric = self.inner.plan.outputs
        if metric.op not in ("count", "unique") or any(o.aggregate for o in keys):
            raise InvalidPlan("Expected a count per entity")
        names = {o.field: f"k{i}" for i, o in enumerate(keys)}
        labels = [c for c in self.outputs if isinstance(c, Field)]
        if not set(labels) < names.keys():
            raise InvalidPlan("Missing unprojected entity key")
        if type(self.step) is not int or not 1 <= self.step <= 999999:
            raise InvalidPlan("Invalid bin width")
        size = "n" if self.step == 1 else f"(n // {self.step}) * {self.step}"
        partition = "PARTITION BY " + ", ".join(names[c] for c in labels) if labels else ""
        ratio = f"count(*) / nullif(sum(count(*)) OVER ({partition}), 0)"
        expressions = names | {
            "size": size,
            "frequency": "count(*)",
            "fraction": ratio,
            "percent": f"100.0 * {ratio}",
        }
        if not set(self.outputs) <= expressions.keys():
            raise InvalidPlan("Unknown histogram output")
        names_list = ", ".join([*names.values(), "n"])
        sql = f"SELECT {', '.join(expressions[c] for c in self.outputs)}\nFROM (\n{self.inner.sql()}\n) AS entity_counts({names_list})"
        if not self.include_zero:
            sql += "\nWHERE n > 0"
        sql += "\nGROUP BY " + ", ".join(
            str(i) for i, c in enumerate(self.outputs, 1) if c == "size" or c in names
        )
        if self.order:
            sql += "\nORDER BY " + ", ".join(
                f"{int(i)} {'DESC' if desc else 'ASC'}" for i, desc in self.order
            )
        if self.limit:
            sql += f"\nLIMIT {int(self.limit)}"
        return sql


def _identities(schema, tables, fields):
    # Grouping by a descriptive attribute can merge distinct entities. Offer
    # entire declared or indexed keys, including components omitted by pruning.
    choices = {}
    for table in sorted(tables):
        known = (*schema.unique_keys.get(table, ()), *schema.indexed_keys.get(table, ()))
        for key in known:
            if key:
                choices[tuple(Field(table, c, schema.tables[table][c]) for c in key)] = None
    for edge in schema.edges:
        if edge.left in tables and len(edge.pairs) > 1:
            choices[
                tuple(Field(edge.left, c, schema.tables[edge.left][c]) for c, _ in edge.pairs)
            ] = None
    # A log alone may only provide an entity attribute or FK.
    for field in fields.values():
        choices[(field,)] = None
    return {f"e{i}": key for i, key in enumerate(choices) if i < 90}


def _conditions(fields, items, text):
    joint = composite_constraints(fields, items, text)
    for k, field in fields.items():
        tests = {}
        if _EXCLUDE.search(text):
            # In "exclude records whose ... contains A then B", the negation
            # applies to the whole ordered pattern, not to either token.
            for sql in text_constraints(field, items, text):
                if not sql.startswith("NOT "):
                    tests[f"NOT ({sql})"] = None
        tests.update(dict.fromkeys([*joint.get(k, ()), *constraints(field, items, text)]))
        if tests:
            yield (
                "filter_" + k,
                (
                    f"Which predicate must {field.label} satisfy to be included? For exclusions choose the condition that RETAINS wanted records. Ignore bin counts and sorting.",
                    {"none": "No restriction"}
                    | {f"v{i}": v for i, v in enumerate(tests) if i < 60},
                ),
            )


def _counts(schema, base, keys, source, groups, measure, restrictions, keep):
    anchor = keys[0].table
    if set(keys) <= set(groups):
        raise InvalidPlan("Entity identity cannot also be a histogram label")
    event = _paths(schema, base, source)
    entity = _paths(schema, base, anchor)
    if anchor not in event or any(g.table not in entity for g in groups):
        raise InvalidPlan("Event and labels must identify the same entity")
    # Start at the entity even if the first proposal began on the event side.
    spine = event[anchor]
    edges = [e.reverse() for e in reversed(spine)]
    for col in groups:
        edges.extend(entity[col.table])
    if measure.field:
        if measure.field.table not in event or (spine and measure.field.table in entity):
            raise InvalidPlan("Count event values, not parent attributes")
        edges.extend(e for e in event[measure.field.table] if e not in spine)
    if spine:
        # A successful join guarantees a non-null FK on the actual event.
        # COUNT(*) would also count an unmatched left-join placeholder.
        column = spine[0].pairs[0][0]
        child = Field(source, column, schema.tables[source][column])
        if not measure.field:
            measure = Output(child, "count")
    cols = tuple(Output(k) for k in dict.fromkeys((*keys, *groups))) + (measure,)
    filters = [("where", f"{key.sql} IS NOT NULL") for key in keys]
    if spine and measure.field.table != source:
        # A surviving intermediate lookup is not evidence of an actual event.
        # Count its attribute only when a terminal record also joined.
        filters.append((f"o{len(cols)}", f"{child.sql} IS NOT NULL"))
    for field, test in restrictions:
        if spine and field.table in entity:
            edges.extend(entity[field.table])
            filters.append(("where", test))
        elif field.table in event:
            edges.extend(e for e in event[field.table] if e not in spine)
            filters.append((f"o{len(cols)}", test))
        else:
            raise InvalidPlan("Unreachable predicate")
    tree = tuple(dict.fromkeys(edges))
    if len({anchor, *(e.right for e in tree)}) != len(tree) + 1:
        raise InvalidPlan("Conflicting lookup paths")
    return Report(Plan(anchor, tree, cols), tuple(filters), keep, (), False)


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    text = question.casefold()
    if not trees or not fields or len(fields) > 60 or not _relevant(_QUOTED.sub(" ", text)):
        return
    if shape["width"] == "many" or not 2 <= int(shape["width"]) <= 6:
        return
    width = int(shape["width"])
    tables = {root, *(e.right for tree in trees for e in tree)}
    entities = _identities(schema, tables, fields)
    sources = {f"t{i}": t for i, t in enumerate(sorted(tables))}
    measures = {"rows": Output(None, "count")} | {
        f"{op}_{k}": Output(f, op) for k, f in fields.items() for op in ("count", "unique")
    }
    tasks = {
        "entity": (
            "Which identifier contributes ONE entity to the outer frequency? Choose its complete parent key to include zero entries. Ignore extra grouping labels.",
            {"none": "No histogram of counts required"}
            | {k: ", ".join(f.label for f in key) for k, key in entities.items()},
        ),
        "source": ("Which records are counted for ONE entity?", sources),
        "measure": (
            "What is the INNER count? Use all matching rows unless a distinct or non-null field is explicitly requested.",
            {k: v.expr() for k, v in measures.items()},
        ),
        "keep": (
            "Include entities with no qualifying records, including those whose records were all excluded?",
            {"no": "Positive counts only", "yes": "Keep a zero bin"},
        ),
        "tree": (
            "Choose the relationship roles.",
            {
                str(i): ", ".join(f"{e.left}.{a}={e.right}.{b}" for e in tree for a, b in e.pairs)
                or root
                for i, tree in enumerate(trees)
            },
        ),
    }
    if match := _BIN.search(text):
        tasks["bin"] = (
            "How are observed counts grouped?",
            {
                "exact": "Exact observed counts",
                "width": f"Lower edge of width {match[1]} bins starting at zero",
            },
        )
    tasks.update(_conditions(fields, periods(question, today), text))
    menu = {
        "size": "Number of qualifying events per entity, or its bin",
        "frequency": "Number of entities with that count",
        "fraction": "Fraction of entities in that bin",
        "percent": "Percentage of entities in that bin",
    } | {k: f.label for k, f in fields.items()}
    for i in range(1, width + 1):
        tasks[f"out{i}"] = (
            f"Output column {i} of {width}. Include separate grouping labels, not the hidden entity ID.",
            menu,
        )
    ns = limits(question)
    tasks["limit"] = (
        "Maximum final bins to return? Ignore event counts and bin widths.",
        {"none": "No limit"} | {k: str(n) for k, n in ns.items()},
    )
    state = request + "\n" + schema.describe(tables)
    votes = ask(client, state, tasks)
    first = best(votes)
    if first["entity"] == "none":
        return
    sorting = {
        f"{i}{d}": f"{i}. {menu[first[f'out{i}']]} {direction}"
        for i in range(1, width + 1)
        for d, direction in DIRECTIONS.items()
    }
    votes.update(
        ask(
            client,
            state,
            {
                f"s{i}": (
                    f"Sort key #{i} of the frequency table, including tie breakers?",
                    {"stop": "No further sort"} | sorting,
                )
                for i in range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1)
            },
        )
    )
    for picked, changes in alternatives(votes, limit=32):
        if picked["entity"] == "none":
            continue
        out = tuple(fields.get(k, k) for k in (picked[f"out{i}"] for i in range(1, width + 1)))
        # A positional head sometimes predicts the same statistic twice.
        # A histogram can expose it once if the result still has both axes.
        distinct = tuple(dict.fromkeys(out))
        positions = {i: distinct.index(c) + 1 for i, c in enumerate(out, 1)}
        order = {}
        for pos, desc in _sort(picked, width):
            order.setdefault(positions[pos], desc)
        out = distinct
        groups = tuple(c for c in out if isinstance(c, Field))
        restrictions = [
            (fields[k[7:]], tasks[k][1][v])
            for k, v in picked.items()
            if k.startswith("filter_") and v != "none"
        ]
        base = Plan(root, tuple(trees[int(picked["tree"])]), ())
        keep = picked["keep"] == "yes"
        try:
            inner = _counts(
                schema,
                base,
                entities[picked["entity"]],
                sources[picked["source"]],
                groups,
                measures[picked["measure"]],
                restrictions,
                keep,
            )
        except InvalidPlan:
            continue
        yield (
            Frequency(
                inner,
                out,
                keep,
                tuple(order.items()),
                ns.get(picked["limit"]),
                int(match[1]) if picked.get("bin") == "width" else 1,
            ),
            {"frequency": changes},
        )
