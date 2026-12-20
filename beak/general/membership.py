"""Report on entities selected by a Boolean combination of independent events."""

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from itertools import chain, islice

from . import predicate_scope
from .algebra import InvalidPlan, Output, Plan, ident
from .choices import alternatives, ask, best, count, distinct_slots
from .literals import _QUOTED, limits
from .ranges import composite_constraints
from .report import _order_options, _possible_outputs, _sort, constraints, periods
from .schema import Edge
from .streams import Column, Stream

_SIGNAL = re.compile(
    r"\b(?:either|neither|both|without|never|no|none|not in|not exists|but not|"
    r"excluding|at least one|each of|also|any of|exists?)\b|"
    r"\b(?:who|whose|where|with|had|having|has|have|appeared|present)\b.+\b(?:and|or|but)\b",
    re.IGNORECASE,
)
_LETTERS = "ABCD"
_MEASURE = (
    r"(?:counts?|totals?|sums?|averages?|means?|medians?|min(?:imum)?s?|max(?:imum)?s?|"
    r"measures?|metrics?|aggregates?|statistics?|columns?|numbers?|figures?)"
)
_REPEAT = re.compile(
    rf"\b(?:repeat(?:s|ed|ing)?|duplicate|cop(?:y|ies) of)(?:\s+\w+){{0,4}}\s+{_MEASURE}\b|"
    rf"\b(?:insert(?:ing)?|place|placing|include|including)\s+(?:\w+\s+){{0,4}}{_MEASURE}\b"
    r"[^.;]{0,60}\b(?:after|before) (?:each|every|all|both)\b|"
    rf"\b{_MEASURE}\b(?:\s*\(\*\))?(?: of (?:the )?\w+)?"
    r"(?:\s+(?:column|value|shown|displayed|appears|is|listed)){0,3}\s+"
    r"(?:again|repeated|twice|thrice|\w+ times|after (?:each|every)|in \w+ columns)\b",
    re.IGNORECASE,
)
_MAX_WIDTH = 32
_ORDER = re.compile(r"\b(?:sort(?:ed|ing)?|order(?:ed|ing)?|ascending|descending)\b", re.IGNORECASE)


def _expressions(letters):
    """All ordered AND/OR groupings. Collapse equivalent associations."""
    if len(letters) == 1:
        yield None, letters
        return
    for i in range(1, len(letters)):
        for left, x in _expressions(letters[:i]):
            for _, y in _expressions(letters[i:]):
                for op in ("AND", "OR"):
                    if left != op:
                        yield op, f"({x} {op} {y})"


def _logic(size):
    return {f"m{i}": text for i, (_, text) in enumerate(_expressions(_LETTERS[:size]))}


@dataclass(frozen=True)
class Event:
    """One independently filtered population, linked by a complete catalog key."""

    link: Edge
    tree: tuple[Edge, ...]
    filters: tuple[str, ...]
    absent: bool

    def sql(self, entity):
        edge = self.link
        if not edge.pairs or edge.right != entity or edge.left == entity:
            raise InvalidPlan("Missing event correlation")
        if any(e.right == entity for e in self.tree):
            raise InvalidPlan("A lookup would shadow the outer entity")
        correlation = tuple(
            f"{ident(edge.left)}.{ident(a)} = {ident(entity)}.{ident(b)}" for a, b in edge.pairs
        )
        query = Stream(edge.left, self.tree, (None,), (*correlation, *self.filters))
        subquery = query.sql((Column("count"),), None)
        return ("NOT " if self.absent else "") + f"EXISTS ({subquery})"


@dataclass(frozen=True)
class Membership:
    """A Plan relation evaluated once per outer row, before aggregation."""

    entity: str
    events: tuple[Event, ...]
    logic: str
    filters: tuple[str, ...] = ()

    @property
    def tables(self):
        for event in self.events:
            yield event.link.left
            yield from (e.right for e in event.tree)

    def sql(self):
        owners = {event.link.left for event in self.events}
        if (
            len(owners) < 2
            or not 2 <= len(self.events) <= 4
            or owners.intersection(e.right for event in self.events for e in event.tree)
        ):
            raise InvalidPlan("Expected independent event sources")
        template = _logic(len(self.events)).get(self.logic)
        if not template:
            raise InvalidPlan("Unknown membership combination")
        # Substitute only in our finite templates, never in a rendered predicate.
        clauses = {
            k: event.sql(self.entity) for k, event in zip(_LETTERS, self.events, strict=False)
        }
        predicate = re.sub(r"\b[A-D]\b", lambda m: clauses[m[0]], template)
        return " AND ".join([*(f"({p})" for p in self.filters), predicate])


def _complete(outputs, positions):
    return (
        len(outputs) < len(positions) <= _MAX_WIDTH
        and set(positions) == set(range(1, len(outputs) + 1))
        and all(out.aggregate or positions.count(i) == 1 for i, out in enumerate(outputs, 1))
    )


@dataclass(frozen=True)
class _Display:
    """Expand a strict grouped result by ordinal. A grouping key cannot be copied."""

    plan: Plan
    positions: tuple[int, ...]

    @property
    def root(self):
        return self.plan.root

    @property
    def tree(self):
        return self.plan.tree

    @property
    def relations(self):
        return self.plan.relations

    def sql(self):
        p = self.plan
        width = len(self.positions)
        columns = {i: out for i, out in enumerate(p.outputs, 1)}
        if not _complete(p.outputs, self.positions) or any(not 1 <= i <= width for i, _ in p.order):
            raise InvalidPlan("Expected all dimensions once and every requested measure")
        inner = replace(p, order=(), limit=None).sql()
        names = ", ".join(f"v{i}" for i in columns)
        display = []
        for slot, source in enumerate(self.positions, 1):
            out = columns[source]
            label = out.field.column if out.field else "rows"
            if out.aggregate:
                label = f"{out.op}_{label}"
            display.append(f"src.v{source} AS {ident(f'col_{slot}_{label}')}")
        sql = f"SELECT {', '.join(display)}\nFROM ({inner}) AS src({names})"
        if p.order:
            sql += "\nORDER BY " + ", ".join(
                f"{int(i)} {'DESC' if desc else 'ASC'}" for i, desc in p.order
            )
        if p.limit is not None:
            sql += f"\nLIMIT {int(p.limit)}"
        return sql


def _after_labels(client, state, outputs, groups):
    """Recover the width from confirmed insertion points instead of counting slots."""
    if groups < 2 or len(outputs) != groups + 1:
        return
    labels = tuple(range(1, groups + 1))
    metric = groups + 1
    tasks = {
        f"after{i}": (
            (
                f"Does the request put v{metric} immediately AFTER label {i} "
                f"({outputs[i - 1].expr()})? Apply any range of labels to this position."
            ),
            {"no": "No copy here", "yes": "Insert one copy here"},
        )
        for i in labels
    }
    votes = best(ask(client, state, tasks))
    selected = tuple(i for i in labels if votes[f"after{i}"] == "yes")
    # Offer every legal suffix alongside an arbitrary, independently voted subset.
    # This avoids enumerating a power set when many labels are requested.
    subsets = dict.fromkeys([selected, *(labels[start:] for start in range(groups - 1))])
    options = {"skip": "No complete layout matches the requested copies"}
    layouts = {}
    for after in subsets:
        if len(after) < 2 or groups + len(after) > _MAX_WIDTH:
            continue
        order = tuple(col for i in labels for col in ((i, metric) if i in after else (i,)))
        key = f"layout{len(layouts)}"
        layouts[key] = order
        options[key] = (
            f"After labels {', '.join(map(str, after))} ({len(order)} columns) "
            + ", ".join(f"v{i}" for i in order)
        )
    task = (
        (
            "Which complete layout matches all requested labels and exact copies of the measure? "
            "Use the requested insertion points, ignoring the earlier width estimate."
        ),
        options,
    )
    choice = ask(client, state, {"layout": task})["layout"]["choice"]
    return layouts.get(choice)


def _display_order(client, state, outputs, groups, width):
    """Offer complete layouts first. An irregular layout can use each group key once."""
    state += "\nDistinct computed columns:\n" + "\n".join(
        f"v{i} = {out.expr()}" for i, out in enumerate(outputs, 1)
    )
    if width <= len(outputs):
        return _after_labels(client, state, outputs, groups)
    labels = list(range(1, groups + 1))
    measures = list(range(groups + 1, len(outputs) + 1))
    repeats, remainder = divmod(width - groups, len(measures))
    layouts = []
    if not remainder:
        # Include a single block at the end and evenly spaced blocks following
        # the first few labels. No column count or spacing comes from SQL text.
        for step in range(groups // (repeats - 1) + 1):
            first = groups - step * (repeats - 1)
            order = labels[:first] + measures
            for j in range(repeats - 1):
                start = first + j * step
                order += labels[start : start + step] + measures
            layouts.append(tuple(order))
        layouts.append(tuple(labels + [m for m in measures for _ in range(repeats)]))
    choices = {f"order{i}": order for i, order in enumerate(dict.fromkeys(layouts))}
    options = {"skip": "No explicit copies or these are different calculations"}
    options.update({k: ", ".join(f"v{i}" for i in order) for k, order in choices.items()})
    options["custom"] = "Another explicitly requested order of these exact columns"
    task = (
        (
            "Confirm the exact requested display order. Reuse a measure only if the same value "
            "is explicitly required in multiple output columns, never for different subsets."
        ),
        options,
    )
    selected = ask(client, state, {"display": task})["display"]["choice"]
    if selected != "custom":
        return choices.get(selected)
    slots = {
        f"slot{i}": (
            f"Which computed column appears at displayed position {i} of {width}?",
            {f"v{j}": out.expr() for j, out in enumerate(outputs, 1)},
        )
        for i in range(1, width + 1)
    }
    picked = best(ask(client, state, slots))
    order = tuple(int(picked[key][1:]) for key in slots)
    if _complete(outputs, order):
        return order
    return _after_labels(client, state, outputs, groups)


def _links(schema, tables):
    """Follow references in the catalog direction. Never use an association
    inferred solely by overlapping sets of foreign keys as an outer lookup.
    """
    links = defaultdict(list)
    for edge in schema.edges:
        if edge.left not in tables or edge.right not in tables or edge.left == edge.right:
            continue
        if not schema.is_lookup(edge) and (
            len(edge.pairs) != 1
            or schema.unique_keys.get(edge.right)
            or schema.indexed_keys.get(edge.right)
        ):
            continue
        links[edge.left, edge.right].append(edge)
    return {key: edges for key, edges in links.items() if len(edges) <= 8}


def _layout(links):
    children = defaultdict(set)
    for child, parent in links:
        children[parent].add(child)
    entities = {
        f"t{i}": t for i, t in enumerate(sorted(t for t in children if len(children[t]) >= 2))
    }
    if not entities:
        return None
    inputs = sorted(set.union(*(children[t] for t in entities.values())))
    sources = {f"e{i}": t for i, t in enumerate(inputs)}
    tasks = {
        "entity": (
            "Is the report about entities selected by the presence or absence of records from at least two independent sources? Select the outer entity table, including for grouping by its attributes.",
            {"skip": "Ordinary report, event totals, or no shared entity"}
            | {
                key: f"{t} referenced by {', '.join(sorted(children[t]))}"
                for key, t in entities.items()
            },
        )
    }
    for i, letter in enumerate(_LETTERS):
        tasks[letter] = (
            f"Which event table is tested for condition {letter} (event #{i + 1} in mention order)? Include exclusions. Treat several filters on one event as one condition. Reuse the source only for independent existence tests.",
            ({"skip": "No additional event condition"} if i >= 2 else {}) | sources,
        )
    return tasks, entities, sources


def _paths(links, start, blocked):
    """Keep whole directed roles, including for intermediate lookup tables."""
    paths = {start: ()}
    queue = [start]
    for node in queue:
        for left, right in links:
            if left == node and right not in blocked and right not in paths:
                paths[right] = (*paths[node], (left, right))
                queue.append(right)
    return paths


def _detail(scopes, links, fields, question, today, width, shape, *, groups=None):
    entity = scopes["outer"]
    blocked = set(scopes.values())
    paths = {slot: _paths(links, owner, blocked) for slot, owner in scopes.items()}
    tasks = {
        "logic": (
            "Combine the event tests in mention order, respecting parentheses. Each letter already includes its requested polarity, including NOT EXISTS. Ignore entity restrictions.",
            _logic(len(scopes) - 1),
        ),
        "distinct": (
            "Eliminate duplicate displayed rows in a detail list?",
            {"no": "Keep one row per qualifying entity", "yes": "List distinct output tuples"},
        ),
    }
    text = question.casefold()
    items = periods(question, today)
    joint = composite_constraints(fields, items, text)
    tests = {}
    for key, f in fields.items():
        options = dict.fromkeys([*joint.get(key, ()), *constraints(f, items, text)])
        if options:
            tests[key] = {f"v{i}": sql for i, sql in enumerate(islice(options, 60))}
    roles, restrictions = {}, {}
    for slot, owner in scopes.items():
        label = f"Event {slot} on {owner}" if slot != "outer" else f"Outer entities ({entity})"
        used = dict.fromkeys(pair for f in fields.values() for pair in paths[slot].get(f.table, ()))
        if slot != "outer":
            used[owner, entity] = None
            tasks[f"{slot}_mode"] = (
                f"{label}. Does this condition require or forbid a matching event? Apply any negation here, including each side of neither.",
                {"present": "EXISTS", "absent": "NOT EXISTS"},
            )
        for pair in used:
            edges = links[pair]
            if len(edges) == 1:
                continue
            key = f"{slot}_role{len(roles)}"
            roles[slot, pair] = key
            tasks[key] = (
                f"{label}. Which foreign key gives the intended role of {pair[1]} for this condition only?",
                {
                    str(i): " AND ".join(f"{e.left}.{a} = {e.right}.{b}" for a, b in e.pairs)
                    for i, e in enumerate(edges)
                },
            )
        restrictions[slot] = {}
        for k, options in tests.items():
            field = fields[k]
            if field.table not in paths[slot]:
                continue
            key = f"{slot}_where_{k}"
            restrictions[slot][key] = field.table
            prompt = (
                "Apply only restrictions on the entity or its own attributes."
                if slot == "outer"
                else "Identify positive matching records before any absence test. Include shared filters and this event's time period only."
            )
            tasks[key] = (
                f"{label}. Which restriction applies to {field.label}? {prompt}",
                {"no": "No restriction"} | options,
            )
    basis = [f for f in fields.values() if f.table in paths["outer"]]
    outputs = dict.fromkeys([*(Output(f) for f in basis), *_possible_outputs(basis, [], text)])
    expressions = {f"o{i}": out for i, out in enumerate(islice(outputs, 205))}
    labels = {k: out.expr() for k, out in expressions.items()}
    if groups is None:
        for i in range(width):
            tasks[f"out{i}"] = (
                f"Output column {i + 1} of {width} in order, including group attributes. Each qualifying entity is one row before grouping. Count entities with count(*).",
                labels,
            )
    else:
        measures = width - groups
        for i in range(width):
            prompt = (
                f"Grouping label {i + 1} of {groups}, in order of first appearance."
                if i < groups
                else f"Distinct measure {i - groups + 1} of {measures}, in order of first appearance. Ignore copies. Count entities with count(*)."
            )
            tasks[f"out{i}"] = (
                prompt,
                {k: v for k, v in labels.items() if expressions[k].aggregate == (i >= groups)},
            )
    ns = limits(question)
    tasks["limit"] = (
        "Maximum final rows, ignoring event thresholds?",
        {"no": "Unlimited", "one": "One winner"} | {k: str(n) for k, n in ns.items() if n != 1},
    )
    if groups is None:
        tasks.update(_sort_tasks(shape, width))
    return tasks, paths, roles, restrictions, expressions, ns


def _sort_tasks(shape, width):
    return {
        f"s{i}": (
            f"Final sort key #{i}, including tie breakers?",
            {"stop": "No further key"} | _order_options(width),
        )
        for i in range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1)
    }


def _display_sort(client, state, shape, positions, groups, text):
    """A requested group-key order refers to labels, not inserted measure columns."""
    tasks = _sort_tasks(shape, len(positions))
    if groups >= 2 and _ORDER.search(text):
        keys = tuple(positions.index(i) + 1 for i in range(1, groups + 1))
        sequence = ", ".join(map(str, keys))
        tasks["label_order"] = (
            (
                "Does the user explicitly request sorting on ALL grouping labels in the "
                "same order used for grouping? Exclude measures, subsets and mixed directions."
            ),
            {
                "individual": "No, follow the individual sort choices or leave unsorted",
                "asc": f"Yes, ascending by displayed columns {sequence}",
                "desc": f"Yes, descending by displayed columns {sequence}",
            },
        )
    votes = ask(client, state, tasks)
    if "label_order" in votes:
        mode = votes.pop("label_order")["choice"]
        if mode in ("asc", "desc"):
            return tuple((key, mode == "desc") for key in keys), {}
    return (), votes


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Project or group attributes of entities tested against 2–4 event streams."""
    text = _QUOTED.sub(" ", question)
    if not fields or len(fields) > 65 or not _SIGNAL.search(text):
        return
    tables = {root, *(f.table for f in fields.values()), *(e.right for tree in trees for e in tree)}
    if not 3 <= len(tables) <= 18:
        return
    links = _links(schema, tables)
    layout = _layout(links)
    if not layout or shape.get("width") == "many" or not 1 <= int(shape["width"]) <= _MAX_WIDTH:
        return
    width = int(shape["width"])
    tasks, entities, sources = layout
    state = request + "\nSchema:\n" + schema.describe(tables)
    if _REPEAT.search(text):
        tasks.update(
            repeat=(
                (
                    "Does the user explicitly want the identical aggregate value in more than one "
                    "display column? Exclude repeated events, different filters and periods."
                ),
                {"no": "Ordinary columns", "yes": "Explicit identical copies"},
            ),
            groups=("Number of distinct grouping labels displayed?", count(_MAX_WIDTH - 2)),
            measures=(
                "How many different aggregate values are displayed, counting copies once?",
                count(_MAX_WIDTH - 1, 1),
            ),
            displayed=("Total displayed columns, including all copies?", count(_MAX_WIDTH, 2)),
        )
    selected = best(ask(client, state, tasks))
    entity = entities.get(selected["entity"])
    owners = [sources[selected[k]] for k in _LETTERS if selected[k] in sources]
    if not entity or len(set(owners)) < 2 or any((t, entity) not in links for t in owners):
        return
    scopes = {"outer": entity} | dict(zip(_LETTERS, owners, strict=False))
    state += "\n" + ", ".join(f"{k} = {v}" for k, v in scopes.items())
    groups = None
    positions = None
    label_order = ()
    if selected.get("repeat") == "yes":
        groups = int(selected["groups"])
        width = groups + int(selected["measures"])
        displayed = int(selected["displayed"])
        if width >= _MAX_WIDTH or displayed > _MAX_WIDTH:
            return
    tasks, paths, roles, restrictions, expressions, ns = _detail(
        scopes, links, fields, question, today, width, shape, groups=groups
    )
    if any(not options for _, options in tasks.values()):
        return
    votes = ask(client, state, tasks)
    if groups is not None:
        for slots in (range(groups), range(groups, width)):
            votes = distinct_slots(votes, (f"out{i}" for i in slots))
        unique = tuple(expressions[votes.pop(f"out{i}")["choice"]] for i in range(width))
        if len(set(unique)) != width:
            return
        positions = _display_order(client, state, unique, groups, displayed)
        if not positions:
            return
        state += "\nFinal displayed columns:\n" + "\n".join(
            f"{i}. {unique[j - 1].expr()}" for i, j in enumerate(positions, 1)
        )
        label_order, sorting = _display_sort(client, state, shape, positions, groups, text)
        votes.update(sorting)
    original = alternatives(votes, limit=48)
    scoped = predicate_scope.variants(client, state, scopes, restrictions, fields, tasks, votes)
    calendar = predicate_scope.calendar_roles(
        client, state, schema, scopes, roles, links, restrictions, votes
    )
    initial = [(best(votes) | calendar, {"calendar": calendar})] if calendar else []
    scoped_picks = (
        (picked | calendar, changes | ({"calendar": calendar} if calendar else {}))
        for picked, changes in scoped
    )
    for chosen, changes in chain(islice(original, 1), scoped_picks, initial, original):
        selected_edges = {
            (slot, pair): links[pair][int(chosen[key])] for (slot, pair), key in roles.items()
        }

        outputs = (
            unique if positions else tuple(expressions[chosen[f"out{i}"]] for i in range(width))
        )
        outer_fields = {f.table for out in outputs for f in (out.field, out.other) if f}
        events = []
        for slot, owner in scopes.items():
            active = [k for k in restrictions[slot] if chosen[k] != "no"]
            filters = tuple(tasks[k][1][chosen[k]] for k in active)
            required = {restrictions[slot][k] for k in active}
            if slot == "outer":
                required.update(outer_fields)
            tree = tuple(
                dict.fromkeys(
                    selected_edges.get((slot, p), links[p][0])
                    for t in sorted(required)
                    for p in paths[slot][t]
                )
            )
            if slot == "outer":
                outer, predicates = tree, filters
            else:
                events.append(
                    Event(
                        selected_edges.get((slot, (owner, entity)), links[owner, entity][0]),
                        tree,
                        filters,
                        chosen[f"{slot}_mode"] == "absent",
                    )
                )
        relation = Membership(entity, tuple(events), chosen["logic"], predicates)
        plan = Plan(
            entity,
            outer,
            outputs,
            relations=(relation,),
            order=label_order or _sort(chosen, len(positions) if positions else width),
            limit=ns.get(chosen["limit"], 1 if chosen["limit"] == "one" else None),
            distinct=chosen["distinct"] == "yes" and not any(out.aggregate for out in outputs),
        )
        detail = {"membership": owners, "alternatives": changes}
        if positions:
            detail["display"] = positions
            yield _Display(plan, positions), detail
        else:
            yield plan, detail
