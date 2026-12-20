"""Match event records on explicit keys while keeping each lookup role local."""

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from itertools import combinations, product
from math import prod

from . import event_links, roles
from .algebra import InvalidPlan, Output, Plan, numeric, temporal
from .choices import OPS, TIME, alternatives, ask, best, count
from .formulas import _SIGNAL, Formula, Measure
from .literals import _QUOTED, limits
from .ranges import composite_constraints
from .report import Report, _order_options, _sort, constraints, periods
from .schema import Edge, _columns, _words
from .streams import _paths

_STATS = {k: v for k, v in OPS.items() if k != "raw"} | {
    "rows": "Count all matching combinations, COUNT(*)",
    "count": "Count non-null values of X",
    "spread": "Range, maximum minus minimum",
    "coefficient": "Coefficient of variation",
}
_FORMULAS = {
    "plain": "Single field X",
    "add": "X + Y per matched record",
    "sub": "X - Y per matched record",
    "mul": "X * Y per matched record",
    "div": "X / Y per matched record",
    "days": "Days between the dates Y and X",
    "difference": "Aggregate of X minus aggregate of Y",
    "ratio": "Aggregate of X divided by aggregate of Y",
    "percent": "Aggregate of X as a percentage of aggregate of Y",
}


@dataclass(frozen=True)
class Match:
    report: Report
    aliases: dict[str, str]

    @property
    def root(self):
        return self.report.root

    @property
    def tree(self):
        # The binder creates physical tables, including shared lookups only once.
        def physical(name):
            return self.aliases.get(name, name)

        return tuple(
            replace(e, left=physical(e.left), right=physical(e.right)) for e in self.report.tree
        )

    def sql(self):
        return roles._rewrite(self.aliases)(self.report.sql())


_CHAIN = re.compile(
    r"\s*(?:,?\s+and|,)\s+(?:then\s+)?(?:to|with)\s+(?P<target>[^.;?!]{1,100}?)"
    r"\s+(?:on|by|using|via)\s+(?P<keys>.+)",
    re.IGNORECASE,
)


def _coordinated(schema, selected, text, link):
    """Two explicitly named key lists can join different facts to the same anchor."""
    if event_links._NEGATED.search(text[: link.start()]):
        return
    if re.search(r"\b(?:no|not|never|without|or|except|avoid)\b", link["tables"], re.IGNORECASE):
        return
    phrase = event_links._STOP.split(text[link.end() :], maxsplit=1)[0]
    continuation = _CHAIN.search(phrase)
    if not continuation or re.search(
        r"\b(?:not|or|except|without)\b|[<>.=]", phrase, re.IGNORECASE
    ):
        return
    # Only match named event sources or ask about alternative bindings
    # among the selected facts. Never silently drop a requested key.
    named = event_links._mentioned(link["tables"], schema.tables)
    last = event_links._mentioned(continuation["target"], schema.tables)
    if not named or len(named) > 2 or not last or len(last) != 1:
        return
    if len(set(named + last)) != len(named) + 1 or not set(named + last) <= selected:
        return
    anchor = named[0]
    others = named[1:] or sorted(selected - {anchor, last[0]})
    groups = [phrase[: continuation.start()], continuation["keys"]]
    columns = {t: _columns(t, schema.tables[t]) for t in selected}
    for middle in others:
        options = []
        for raw, target in zip(groups, (middle, last[0]), strict=True):
            keys = event_links._SPLIT.split(raw.strip(" ,()"))
            if not 1 <= len(keys) <= 5:
                return
            pairs = []
            for key in keys:
                key = re.sub(
                    r"^(?:(?:the|same|shared|their|common)\s+)+", "", key, flags=re.IGNORECASE
                )
                words = _words(key)
                if not words:
                    return
                noun = (
                    words[-2]
                    if len(words) > 1 and words[-1] in {"key", "id", "number", "code"}
                    else words[-1]
                )

                def components(table, key=key, noun=noun):
                    direct = event_links._matches(key, columns[table])
                    if direct:
                        return direct
                    # A role-qualified key on one side can correspond to an
                    # unqualified one on the other, e.g. approved_by_unit_id.
                    return [
                        c
                        for c in columns[table]
                        if c.marker and noun in (c.stem, c.tail) and len(noun) >= 3
                    ]

                pairs.append(
                    [
                        (a.name, b.name)
                        for a in components(anchor)
                        for b in components(target)
                        if a.kind == b.kind
                        and event_links._marker(a.marker) == event_links._marker(b.marker)
                    ]
                )
            if any(not p or len(p) > 8 for p in pairs) or prod(map(len, pairs)) > 16:
                break
            options.append(
                [
                    Edge(anchor, target, eqs, 1.0)
                    for eqs in product(*pairs)
                    if all(len(set(side)) == len(keys) for side in zip(*eqs, strict=True))
                ]
            )
        if len(options) == 2:
            yield from product(*options)


def _edges(schema, selected, text):
    """Reuse explicit composite keys. Also permit one named key or implicit source names."""
    links = list(event_links._LINK.finditer(text))
    if not 1 <= len(links) <= 2:
        return
    if len(links) == 1 and _CHAIN.search(
        event_links._STOP.split(text[links[0].end() :], maxsplit=1)[0]
    ):
        yield from _coordinated(schema, selected, text, links[0])
        return
    clauses = list(event_links._requests(text, schema.tables, links))
    if len(clauses) == len(links):
        if any(set(names) - selected for names, _ in clauses):
            return
        choices = [list(event_links._joins(schema, names, keys)) for names, keys in clauses]
        if any(len(options) > 8 for options in choices):
            return
        for option in product(*choices):
            edges = tuple(e for group in option for e in group)
            tree = event_links._orient(edges[0].left, edges)
            if tree and len(tree) <= 2:
                yield tuple(tree)
        return
    if len(links) != 1:
        return
    link = links[0]
    if event_links._NEGATED.search(text[: link.start()]) or re.search(
        r"\b(?:no|or|not|without|except|excluding|avoid|group|sort|order)\b",
        link["tables"],
        re.IGNORECASE,
    ):
        return
    phrase = event_links._STOP.split(text[link.end() :], maxsplit=1)[0].strip(" ,()")
    if len(phrase) > 240 or re.search(
        r"\b(?:or|either|not|except)\b|[.<>=]", phrase, re.IGNORECASE
    ):
        return
    keys = [
        re.sub(
            r"^(?:(?:both|the|their|same|shared|matching|common)\s+)+", "", k, flags=re.IGNORECASE
        )
        for k in event_links._SPLIT.split(phrase)
    ]
    names = event_links._mentioned(link["tables"], schema.tables)
    members = [s for s in event_links._SPLIT.split(link["tables"]) if s.strip()]
    if (
        names is None
        or len(members) > max(1, len(names))
        or len(names) > 3
        or set(names) - selected
        or not 1 <= len(keys) <= 5
        or not all(keys)
    ):
        return
    if len(names) >= 2:
        yield from event_links._joins(schema, names, keys)
    elif len(keys) >= 2:
        for pair in combinations(sorted(selected), 2):
            if set(names) <= set(pair):
                yield from event_links._joins(schema, pair, keys)


def _describe(edges):
    return " AND ".join(f"{e.left}.{a}={e.right}.{b}" for e in edges for a, b in e.pairs)


def _roles(client, state, schema, owners, selected):
    # Only catalog-backed, many-to-one lookups can extend the event match.
    lookups = replace(schema, edges=[e for e in schema.edges if schema.is_lookup(e)])
    groups = defaultdict(list)
    for e in lookups.edges:
        if e.left in selected and e.right in selected and e.right not in owners:
            groups[e.left, e.right].append(e)
    tasks, options, scopes = {}, {}, {}
    for owner in owners:
        reachable = {owner}
        pending = [owner]
        while pending:
            source = pending.pop()
            for (left, right), edges in groups.items():
                if left != source:
                    continue
                if right not in reachable:
                    reachable.add(right)
                    pending.append(right)
                if len(edges) > 1:
                    slot = f"role{len(tasks)}"
                    scopes[slot] = owner
                    options[slot] = {f"e{i}": e for i, e in enumerate(edges)}
                    tasks[slot] = (
                        f"For the {owner} event, which lookup role connects {left} to {right} for this event's own restrictions or displayed fields?",
                        {k: _describe([e]) for k, e in options[slot].items()},
                    )
    chosen = best(ask(client, state, tasks))
    reserved = {t.casefold() for t in schema.tables}
    aliases, paths = {}, {}
    for owner in owners:
        preferred = [v[chosen[k]] for k, v in options.items() if scopes[k] == owner]
        local = _paths(lookups, owner, owners, selected, preferred)
        names = {owner: owner}
        for table in sorted(set(local) - {owner}):
            name = owner + "__" + table
            while name.casefold() in reserved:
                name += "_"
            reserved.add(name.casefold())
            aliases[name] = table
            names[table] = name
        for table, path in local.items():
            paths[owner, table] = (
                names[table],
                tuple(replace(e, left=names[e.left], right=names[e.right]) for e in path),
            )
    return aliases, paths


def _slots(client, state, width):
    """Ask once per axis for a repeated block such as three statistics of four measures."""
    if width >= 4:
        tasks = {
            "layout": (
                "How are the requested output columns organized?",
                {
                    "list": "Explicitly listed outputs, possibly different operations per field",
                    "field": "Repeat the same ordered statistics for each field, one field at a time",
                    "stat": "Repeat the same ordered fields for each statistic, one statistic at a time",
                },
            ),
            "groups": ("How many leading entity or grouping labels?", count(6)),
            "measures": ("In a repeated block how many different measures?", count(8, 1)),
            "stats": ("How many statistics are requested for EACH measure?", count(8, 1)),
        }
        answer = best(ask(client, state, tasks))
        n, m, s = (int(answer[k]) for k in ("groups", "measures", "stats"))
        if answer["layout"] != "list" and 2 <= m * s <= 32 - n:
            keys = [(f"x{i}", None, f"Grouping label {i + 1} of {n}") for i in range(n)]
            pairs = [(i, j) for i in range(m) for j in range(s)]
            if answer["layout"] == "stat":
                pairs.sort(key=lambda p: p[1])
            return keys + [
                (f"x{n + i}", f"stat{j}", f"Measure {i + 1} of {m}, statistic {j + 1} of {s}")
                for i, j in pairs
            ]
    return [(f"x{i}", f"op{i}", f"Output column {i + 1} of {width}") for i in range(width)]


def _output(x, op, fields, chosen):
    if op == "rows":
        return Output(None, "count")
    a = fields[chosen[x]]
    calc = chosen.get("calc_" + x, "plain")
    if calc == "plain":
        grain = chosen.get("time_" + x, "plain") if op == "raw" else "plain"
        if grain != "plain" and not temporal(a.kind):
            raise InvalidPlan("Calendar grouping requires a date")
        if op not in {"raw", "count", "unique", "min", "max"} and not numeric(a.kind):
            raise InvalidPlan("Statistic requires a number")
        return Output(a, op, grain)
    b = fields[chosen["y_" + x]]
    if a == b or op in {"spread", "coefficient"}:
        raise InvalidPlan("Invalid operands for matched calculation")
    if calc == "days":
        if not (temporal(a.kind) and temporal(b.kind)):
            raise InvalidPlan("Date operands required")
    elif not (numeric(a.kind) and numeric(b.kind)):
        raise InvalidPlan("Numeric operands required")
    if calc in {"ratio", "percent", "difference"}:
        kind = "difference" if calc == "difference" else "ratio"
        return Formula(kind, Measure(a, op), Measure(b, op), percent=calc == "percent")
    return Output(a, op, calc, b)


def _parallel(client, state, owners, slots, local, choice):
    """Offer one shared measurement axis across the matched events."""
    labels, block = [], {}
    for x, op, label in slots:
        if not op or choice[op] == "raw":
            if block:
                return
            labels.append((x, op, label))
        else:
            block.setdefault(x, []).append((op, label))
    if len(block) < len(owners) or len(block) > len(owners) + 1:
        return
    operations = [tuple(choice[o] for o, _ in values) for values in block.values()]
    if len(set(operations)) != 1 or set(operations[0]) & {"rows", "unique"}:
        return
    menus = {
        t: {k: f.label for k, f in local.items() if f.table == t and numeric(f.kind)}
        for t in owners
    }
    if any(not menu for menu in menus.values()):
        return
    state += "\nMatched event order: " + ", ".join(owners)
    tasks = {
        "axis": (
            "Does the report request the same set of statistics on one corresponding numeric field of each matched event, in that order?",
            {"no": "No or different ordering", "yes": "One shared measurement per event"},
        )
    }
    for i, table in enumerate(owners):
        tasks[f"measure{i}"] = (
            f"Which single quantity from {table} is measured alongside the equivalent quantity from the other events?",
            menus[table],
        )
    answer = best(ask(client, state, tasks))
    if answer["axis"] != "yes":
        return
    fixed = {}
    keep = list(block)[: len(owners)]
    for i, x in enumerate(keep):
        fixed[x] = answer[f"measure{i}"]
        fixed["calc_" + x] = "plain"
    return [s for s in slots if s in labels or s[0] in keep], fixed


def _compact(slots, fields, chosen):
    """Reconcile a redundant output slot with the chosen field and operation."""
    seen = set()
    for x, op, slot in slots:
        fn = chosen.get(op, "raw")
        column = fields[chosen[x]]
        calc = chosen.get("calc_" + x, "plain")
        if fn == "rows":
            if fn not in seen:
                seen.add(fn)
                yield x, op, slot
            continue
        if calc != "plain" or chosen.get("time_" + x, "plain") != "plain":
            yield x, op, slot
            continue
        # A repeated label occupying a numeric slot cannot be a valid measure.
        if (column, fn) in seen or (
            fn not in {"raw", "rows", "min", "max", "unique", "count"}
            and (column, "raw") in seen
            and not numeric(column.kind)
        ):
            continue
        seen.add((column, fn))
        yield x, op, slot


def _single_period(local, chosen, tasks, text):
    """Offer one precise interval per role instead of intersecting redundant calendars."""
    if re.search(
        r"\b(?:fiscal|fy|sequences?|weekdays?|weekends?|holidays?|days? of|"
        r"each (?:year|month|quarter)|every (?:year|month|quarter))\b",
        text,
    ):
        return
    dates = set()
    for k, f in local.items():
        key = "where_" + k
        if temporal(f.kind) and chosen.get(key, "no") != "no":
            clause = tasks[key][1][chosen[key]]
            if ">= DATE " in clause and "< DATE " in clause:
                dates.add(f.table)
    for k, f in local.items():
        key = "where_" + k
        if f.table not in dates or not numeric(f.kind) or chosen.get(key, "no") == "no":
            continue
        # A day, month or quarter condition may narrow a broader interval.
        # Offer simplification only for year and fiscal-calendar duplicates.
        words = _words(f.column)
        if words and (words[-1] == "year" or "fy" in words or "fiscal" in words):
            yield key


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Join two or three independent events, with no equality inferred from shared lookups."""
    selected = {f.table for f in fields.values()} | {
        root,
        *(e.right for tree in trees for e in tree),
    }
    width = int(shape["width"])
    if not 2 <= len(selected) <= 14 or not 1 <= width <= 32 or shape.get("join") == "anti":
        return
    matches = {}
    for tree in _edges(schema, selected, _QUOTED.sub("?", question)):
        matches[f"m{len(matches)}"] = tree
        if len(matches) > 12:
            return
    if not matches:
        return
    state = request + "\n" + schema.describe(selected)
    prompt = (
        "Which complete set of explicit equalities matches the requested event records? Decline ambiguous or incomplete matches.",
        {"none": "No explicit event match"} | {k: _describe(t) for k, t in matches.items()},
    )
    key = best(ask(client, state, {"match": prompt}))["match"]
    if key == "none":
        return
    edges = matches[key]
    state += "\nMatched events: " + _describe(edges)
    owners = [edges[0].left, *(e.right for e in edges)]
    aliases, paths = _roles(client, state, schema, owners, selected)
    slots = _slots(client, state, width)
    width = len(slots)
    local, needed = {}, {}
    for i, owner in enumerate(owners):
        for k, f in fields.items():
            if (owner, f.table) in paths:
                name, path = paths[owner, f.table]
                local[f"b{i}_{k}"] = replace(f, table=name)
                needed[name] = path
    if not local or len(local) > 150:
        return
    labels = {k: f.label for k, f in local.items()}
    items, text = periods(question, today), question.casefold()
    joint = composite_constraints(local, items, text)
    tasks = {}
    for k, f in local.items():
        tests = list(dict.fromkeys([*joint.get(k, ()), *constraints(f, items, text)]))[:60]
        if tests:
            tasks["where_" + k] = (
                f"What restriction applies specifically to {f.label}? Never transfer a date or attribute condition from another event.",
                {"no": "None"} | {f"v{i}": sql for i, sql in enumerate(tests)},
            )
    for x, op, slot in slots:
        if op and op not in tasks:
            repeated = op.startswith("stat")
            desc = f"Statistic #{int(op[4:]) + 1} applied to every measure" if repeated else slot
            tasks[op] = (desc + ". Which operation?", _STATS if repeated else OPS | _STATS)
        if x not in tasks:
            desc = slot.split(", statistic")[0]
            tasks[x] = (
                desc + ". Which field X? Use the requested event's own lookup role.",
                labels,
            )
            if op and (_SIGNAL.search(text) or re.search(r"\b(?:days|elapsed|duration)\b", text)):
                tasks["calc_" + x] = (
                    desc + ". Which calculation? Use X alone for simple statistics.",
                    _FORMULAS,
                )
                tasks["y_" + x] = (desc + ". Second operand Y if applicable?", labels)
            if any(temporal(f.kind) for f in local.values()) and not (op or "").startswith("stat"):
                tasks["time_" + x] = (desc + ". Which date grain if this displays a date?", TIME)
    for j in range(1, min(width, max(3, int(shape.get("sorts", 0)))) + 1):
        tasks[f"s{j}"] = (
            f"Which is final sort key #{j} including tie breakers?",
            {"stop": "No further key"} | _order_options(width),
        )
    ns = limits(question)
    tasks["limit"] = (
        "Maximum output rows?",
        {"no": "Unlimited", "one": "One winner"} | {k: str(v) for k, v in ns.items() if v != 1},
    )
    state += "\nLookup roles:\n" + "\n".join(_describe(path) for path in needed.values() if path)
    votes = ask(client, state, tasks)
    parallel = _parallel(client, state, owners, slots, local, best(votes))
    for choice, changes in alternatives(votes, limit=48):
        variants = []
        if parallel:
            kept, fixed = parallel
            variants.append((kept, choice | fixed, {"shared_axis": True}))
        reduced = tuple(_compact(slots, local, choice))
        if reduced and len(reduced) < len(slots):
            variants.append((reduced, choice, {"compact": True}))
        variants.append((slots, choice, {}))
        for current, candidate, metadata in variants:
            # Retain the full restriction set on every projection. A calendar
            # shortcut is a separate option requiring independent verification.
            redundant = tuple(_single_period(local, candidate, tasks, text))
            for simplify in (False, True) if redundant else (False,):
                chosen = candidate | ({k: "no" for k in redundant} if simplify else {})
                edits = {**changes, **metadata, "one_interval": simplify}
                yield from _emit(
                    slots, current, local, chosen, owners, tasks, needed, ns, edges, aliases, edits
                )


def _emit(original, slots, local, chosen, owners, tasks, needed, ns, edges, aliases, changes):
    try:
        outputs = tuple(_output(x, chosen.get(op, "raw"), local, chosen) for x, op, _ in slots)
    except InvalidPlan:
        return
    used = set()
    filters = []
    for x, op, _ in slots:
        if chosen.get(op) == "rows":
            continue
        used.add(local[chosen[x]].table)
        if chosen.get("calc_" + x, "plain") != "plain":
            used.add(local[chosen["y_" + x]].table)
    for k, f in local.items():
        slot = "where_" + k
        if chosen.get(slot, "no") != "no":
            used.add(f.table)
            filters.append(("where", "(" + tasks[slot][1][chosen[slot]] + ")"))
    tree = edges + tuple(dict.fromkeys(e for t in sorted(used) for e in needed[t]))
    limit = ns.get(chosen["limit"], 1 if chosen["limit"] == "one" else None)
    positions = {slot: i for i, slot in enumerate(slots, 1)}
    order = []
    for old, descending in _sort(chosen, len(original)):
        slot = original[old - 1]
        new = positions.get(slot)
        if new is None:
            x, op, _ = slot
            try:
                duplicate = _output(x, chosen.get(op, "raw"), local, chosen)
            except InvalidPlan:
                continue
            if duplicate in outputs:
                new = outputs.index(duplicate) + 1
        if new and new not in dict(order):
            order.append((new, descending))
    plan = Plan(
        owners[0],
        tree,
        outputs,
        order=tuple(order),
        limit=limit,
    )
    report = Report(plan, tuple(filters), False, (), False)
    yield Match(report, aliases), {"event_match": _describe(edges), "choices": changes}
