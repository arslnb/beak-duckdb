"""Rebuild a row filter as shared restrictions AND a union of conjunctions."""

import re
from dataclasses import replace
from itertools import islice, pairwise

from .algebra import InvalidPlan, Plan, Test, literal_sql, numeric
from .choices import alternatives, ask, best
from .filters import _Clause, _grounded, _tasks
from .literals import _ISO, _QUOTED, Literal, _numbers, limits
from .report import Report, _order_options, _possible_outputs, _sort
from .report_filters import category_lists

_OR = re.compile(r"\b(?:or|either|(?:one|any) of|alternatives?|combinations?)\b")
_MULTIPLE = re.compile(r"\b(?:and|between|plus|also|combinations?)\b|[,;()]|\bwith\b.+\bwith\b")
_ROLES = {
    "skip": "No row restriction",
    "common": "One shared restriction, required for every alternative",
    "branch": "A condition within one or more alternatives, possibly different each time",
    "both": "A shared restriction and additional branch-specific tests of the same field",
}


def _intervals(text):
    """Keep each explicit interval intact even when its field is named only once."""
    clean = _ISO.sub(" ", _QUOTED.sub(" ", text))
    clean = re.sub(r"(?<=\d)[-–—](?=\d)", " to ", clean)
    for (a, x), (b, y) in pairwise(_numbers(clean)):
        link = clean[a.end() : b.start()].strip()
        if link not in {"to", "through", "-", "–", "—"} and not (
            link == "and" and re.search(r"\bbetween\s*$", clean[: a.start()])
        ):
            continue
        if x > y or bool(a["percent"]) != bool(b["percent"]):
            continue
        if 1900 <= x <= y < 2200:
            continue
        try:
            lo, hi = (literal_sql(Literal("Number", "number", format(n, "f"))) for n in (x, y))
        except InvalidPlan:
            continue
        yield f"BETWEEN {lo} AND {hi}"


def _menus(fields, question, plan, today):
    # Reuse the grounded filter vocabulary, including typed temporal windows,
    # text patterns, local code hypotheses and comparisons from the bound plan.
    tasks, _ = _tasks(fields, question, plan, today)
    text = question.casefold()
    intervals = tuple(islice(_intervals(text), 12))
    lists = tuple(islice(category_lists(question), 8))
    quoted = [m[m.lastindex] for m in _QUOTED.finditer(question)]
    quoted_words = {word.casefold() for word in quoted}
    menus = {}
    for name, (_, options) in tasks.items():
        field = fields.get(name[6:]) if name.startswith("where_") else None
        choices = {}
        if field and field.kind == "VARCHAR":
            for group in lists:
                # A quoted value followed by the next field name is not a
                # list of categories merely because they share a comma.
                styles = {name.casefold() in quoted_words for name in group.names}
                if len(group.names) > 1 and len(styles) == 1:
                    choices[group.predicate(field, "where")[1]] = None
            for word in quoted[:24]:
                if 0 < len(word) < 70 and "\x00" not in word:
                    value = Literal(word, "text", word, quoted=True)
                    choices[Test(field, "eq", value).sql()] = None
        if field and numeric(field.kind):
            choices.update(dict.fromkeys(f"{field.sql} {interval}" for interval in intervals))
        choices.update(dict.fromkeys(v for k, v in options.items() if k != "skip"))
        menus[name] = (
            field.label if field else "comparison of calendar years",
            {"skip": "No condition here"}
            | {f"p{i}": sql for i, sql in enumerate(islice(choices, 60))},
        )
    return menus


def _clause(common, groups):
    """Reject dropped alternatives and factor identical tests out of every arm."""
    shared = dict.fromkeys(common)
    if not 2 <= len(groups) <= 4 or not any(len(g) > 1 for g in groups):
        return None
    shared.update(dict.fromkeys(p for p in groups[0] if all(p in group for group in groups[1:])))
    branches = [dict.fromkeys(p for p in group if p not in shared) for group in groups]
    if any(not group for group in branches):
        return None
    if any(
        a.keys() <= b.keys()
        for i, a in enumerate(branches)
        for j, b in enumerate(branches)
        if i != j
    ):
        return None
    arms = tuple(" AND ".join(f"({p})" for p in group) for group in branches)
    return _Clause((" AND ".join([*(f"({p})" for p in shared), _Clause(arms).sql()]),))


def _selections(votes, details, scopes):
    for chosen, changes in alternatives(votes, limit=48):
        shared, *groups = [
            [details[key][1][chosen[key]] for key in slots if chosen[key] != "skip"]
            for slots in scopes
        ]
        # The first pass finds possible fields, not mandatory predicates.
        # Several fields may describe one restriction (e.g. a date and its
        # foreign key). Accept a concrete choice without requiring every
        # representation, but do not lose the entire common condition.
        if scopes[0] and not shared:
            continue
        if clause := _clause(shared, groups):
            yield chosen, changes, clause


def _preserve(base, question):
    plan = base.plan if isinstance(base, Report) else base
    if not isinstance(plan, Plan) or plan.join == "anti" or plan.set_op or plan.relations:
        return None
    fixed = tuple(t for t in plan.tests if t.scope != "where")
    if any(
        not _grounded(t, question.casefold())
        or t.sql() != replace(t, field=replace(t.field, terms=())).sql()
        for t in fixed
    ):
        return None
    return plan


def _attach(base, clause):
    if isinstance(base, Report):
        fixed = tuple((k, test) for k, test in base.filters if k != "where")
        return replace(base, filters=(*fixed, ("where", clause.sql())))
    fixed = tuple(t for t in base.tests if t.scope != "where")
    return replace(base, tests=fixed, relations=(clause,))


def _projection(tasks, fields, layout, shape, question):
    """A compact typed fallback when a large filter count bypassed the native plan."""
    width = int(shape["width"])
    basis = [f for k, f in fields.items() if layout["use_" + k] != "skip"]
    measures = [f for k, f in fields.items() if layout["use_" + k] == "measure"]
    outputs = {
        f"o{i}": out
        for i, out in enumerate(
            islice(_possible_outputs(basis[:12], measures, question.casefold()), 205)
        )
    }
    labels = {k: o.expr() for k, o in outputs.items()}
    for i in range(width):
        tasks[f"out{i}"] = (
            f"Final output {i + 1} of {width}, in order, including grouping columns?",
            labels,
        )
    for i in range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1):
        tasks[f"s{i}"] = (
            f"Final sort key #{i} including tie breakers?",
            {"stop": "No further keys"} | _order_options(width),
        )
    ns = limits(question)
    tasks["limit"] = (
        "Requested row limit after grouping? Ignore numeric conditions.",
        {"no": "Unlimited", "one": "One winner"} | {k: str(n) for k, n in ns.items() if n != 1},
    )
    return outputs, ns


def candidates(client, schema, root, trees, fields, request, question, shape, today, base=None):
    """Retain bound columns, ordering, metric filters and grouping while repairing WHERE."""
    plain = _QUOTED.sub(" ", question).casefold()
    if not _OR.search(plain) or not _MULTIPLE.search(plain):
        return
    if base is not None:
        plan = _preserve(base, question)
        if plan is None:
            return
    else:
        if (
            not trees
            or not 1 <= int(shape["width"]) <= 10
            or shape.get("set", "none") != "none"
            or shape.get("window", "none") != "none"
            or shape.get("having") == "yes"
            or shape.get("join") == "anti"
        ):
            return
        plan = Plan(root, tuple(trees[0]), ())
    tables = {plan.root, *(e.right for e in plan.tree)}
    fields = {k: f for k, f in fields.items() if f.table in tables}
    if not 2 <= len(fields) <= 65:
        return
    try:
        menus = _menus(fields, question, plan, today)
    except InvalidPlan:
        return
    if len(menus) < 2:
        return
    state = request + "\nSchema:\n" + schema.describe(tables)
    tasks = {
        "branches": (
            "How many alternative groups of row restrictions are requested in mention order? Count groups joined by OR, each requiring its own combination of tests. At least one group must contain multiple conditions. Ignore common filters, category lists on one field, and independent measures.",
            {
                "skip": "No such alternative groups or more than four",
                "2": "Two",
                "3": "Three",
                "4": "Four",
            },
        )
    }
    if base is None:
        for k, f in fields.items():
            tasks["use_" + k] = (
                f"Is {f.label} an input to the final output? Ignore fields used only in filters.",
                {
                    "skip": "Not displayed",
                    "label": "Grouping label or detail",
                    "measure": "Measure operand",
                },
            )
    else:
        state += "\nBound projection: " + ", ".join(
            plan.window_sql() if plan.window and plan.window_slot == i else out.expr()
            for i, out in enumerate(plan.outputs, 1)
        )
    for k, (label, _) in menus.items():
        tasks[k] = (
            f"How is {label} restricted before aggregation? Ignore metric filters, sorting and join keys.",
            _ROLES,
        )
    layout = best(ask(client, state, tasks))
    if layout["branches"] == "skip":
        return
    count = int(layout["branches"])
    active = {k for k in menus if layout[k] != "skip"}
    # Bound actual predicate slots rather than charging every field for the
    # worst case of one common and four branch-specific choices.
    local = sum(layout[k] in {"branch", "both"} for k in active)
    shared = sum(layout[k] in {"common", "both"} for k in active)
    if local < 2 or shared + count * local > 80:
        return
    details = {}
    scopes = [[] for _ in range(count + 1)]
    for k, (label, choices) in menus.items():
        if k not in active:
            continue
        for i, slots in enumerate(scopes):
            if layout[k] not in {"both", "common" if i == 0 else "branch"}:
                continue
            target = (
                "Shared by every alternative"
                if not i
                else f"Only in alternative #{i} of {count} in mention order, excluding shared conditions"
            )
            key = f"g{i}_{k}"
            slots.append(key)
            details[key] = (
                f"{target}. Which row restriction applies to {label}? Choose none if absent here. Keep complete ranges and category lists together.",
                choices,
            )
    if base is None:
        expressions, ns = _projection(details, fields, layout, shape, question)
    state += f"\n{count} alternative groups, with every condition inside one group required."
    votes = ask(client, state, details)
    for chosen, changes, clause in _selections(votes, details, scopes):
        current = base
        if current is None:
            width = int(shape["width"])
            outputs = tuple(expressions[chosen[f"out{i}"]] for i in range(width))
            current = replace(
                plan,
                outputs=outputs,
                order=_sort(chosen, width),
                limit=ns.get(chosen["limit"], 1 if chosen["limit"] == "one" else None),
                join="left" if shape.get("join") == "left" else "inner",
                distinct=shape.get("distinct") == "yes",
                zero=shape.get("zero", False),
            )
        yield _attach(current, clause), {"bundles": count, "alternatives": changes}
