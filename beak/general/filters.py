"""Rebuild compound row filters while retaining a previously bound projection."""

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from itertools import combinations, islice

from .algebra import Field, InvalidPlan, Plan, Test, string, temporal
from .choices import alternatives, ask, best
from .literals import _QUOTED
from .ranges import _calendar, composite_constraints
from .report import constraints, periods
from .report_filters import category_lists

_OR = re.compile(r"\b(?:or|either|any of|at least one of)\b")
_YEAR = re.compile(r"\b(same|different) (?:calendar )?years?\b")
_RESTRICT = re.compile(
    r"[=<>]|\b(?:where|with|without|whose|is|are|in|during|from|between|over|under|"
    r"after|before|above|below|except|excluding|not|both|either|at least|at most)\b"
)


@dataclass(frozen=True)
class _Clause:
    """A disjunction of compiler-generated tests on tables already in the plan."""

    tests: tuple[str, ...]
    tables = ()

    def sql(self):
        if len(self.tests) == 1:
            return f"({self.tests[0]})"
        return "(" + " OR ".join(f"({test})" for test in self.tests) + ")"


def _year_expr(field):
    if temporal(field.kind):
        return f"year({field.sql})"
    role = _calendar(field)
    if role and role[1] == "year":
        return field.sql
    return None


def _grounded(test, text):
    if isinstance(test.value, Field) or test.value.kind != "text":
        return True
    word = re.escape(test.value.value.casefold())
    return bool(re.search(r"(?<!\w)" + word + r"(?!\w)", text))


def _codes(field, items, text):
    """Use an opt-in local vocabulary to check initial or abbreviation hypotheses.

    Render the abbreviation from the user's words even in SQL sent for verification.
    Never expose unrelated labels, invent a dictionary, or abbreviate a quoted value.
    """
    if field.kind != "VARCHAR" or len(field.terms) < 2:
        return
    codes = {s.lower() for s in field.terms}
    width = len(next(iter(codes)))
    if (
        len(codes) < 2
        or not 1 <= width <= 3
        or any(len(s) != width or not s.isalpha() for s in codes)
    ):
        return
    negative = re.search(r"\b(?:not|except|excluding|without|other than)\b", text)
    expressions = {}
    for item in items:
        if item.kind != "text" or item.quoted or not width < len(item.value) < 70:
            continue
        words = item.value.split()
        if not all(w.isalpha() for w in words):
            continue
        if len(words) == 1 and item.value[:width].lower() in codes:
            expression = f"left(lower({string(item.value)}), {width})"
        elif len(words) == width and "".join(w[0] for w in words).lower() in codes:
            expression = " || ".join(f"left(lower({string(w)}), 1)" for w in words)
        else:
            continue
        expressions[item.value.casefold()] = expression
    for group in category_lists(text):
        if len(group.names) < 2 or not all(n in expressions for n in group.names):
            continue
        values = ", ".join(expressions[n] for n in group.names)
        for op in ("IN", "NOT IN") if negative else ("IN",):
            yield f"lower({field.sql}) {op} ({values})"
    for expression in expressions.values():
        for op in ("=", "<>") if negative else ("=",):
            yield f"lower({field.sql}) {op} ({expression})"


def _layouts(keys):
    """The default is AND. Offer a disjunction or two disjoint disjunctions."""
    yield tuple((k,) for k in keys)
    for size in range(len(keys), 1, -1):
        for group in combinations(keys, size):
            rest = [k for k in keys if k not in group]
            yield (group, *((k,) for k in rest))
            if len(rest) >= 2:
                for n in range(2, len(rest) + 1):
                    for other in combinations(rest, n):
                        if group < other:
                            yield (group, other, *((k,) for k in rest if k not in other))


def _reconcile(client, state, tasks, votes, fields, items):
    """Check the combined restriction set for drift across similar field names."""
    selected = {k: tasks[k][1][v["choice"]] for k, v in votes.items() if v["choice"] != "skip"}
    if not 1 <= len(selected) <= 14:
        return
    for k, sql in selected.items():
        if not k.startswith("where_"):
            continue
        field = fields[k[6:]]
        if field.kind != "VARCHAR":
            continue
        clean = replace(field, terms=())
        for value in items:
            if value.kind != "text" or value.quoted or sql != Test(clean, "eq", value).sql():
                continue
            grounded = None
            if field.admits_initial(value):
                grounded = Test(field, "eq", replace(value, kind="initial")).sql()
            elif "-" in value.value:
                # Only send a component that the user supplied verbatim.
                name = field.canonical(value.value)
                if name in value.value.split("-"):
                    grounded = Test(clean, "eq", replace(value, value=name)).sql()
            if grounded:
                selected[k] = grounded
                break
    if len(selected) < 4 and all(tasks[k][1][votes[k]["choice"]] == v for k, v in selected.items()):
        return
    checks = {}
    state += "\nProposed filters:\n" + "\n".join(f"{k}: {sql}" for k, sql in selected.items())
    for k, sql in selected.items():
        opts = {"keep": "Keep this condition", "skip": "Remove, redundant or unrequested"}
        if tasks[k][1][votes[k]["choice"]] != sql:
            opts["literal"] = "Use original spelling instead of the locally supported encoding"
            state += f"\n{k} uses an encoding supported by the local column sample."
        checks["check_" + k] = (
            f"Is {k} specifically required given the other proposed filters? Remove similar but irrelevant fields. For a calendar period keep a single date interval or the matching year/month components. Only use a fiscal calendar if requested.",
            opts,
        )
    reviewed = ask(client, state, checks)
    # Per-field votes can each discard the same restriction as redundant.
    # Keep one supported encoding if *every* representation was dropped.
    evidence = defaultdict(list)
    for k, sql in selected.items():
        if not k.startswith("where_"):
            continue
        field = fields[k[6:]]
        if temporal(field.kind) and ("DATE '" in sql or sql.startswith("month(")):
            evidence["period"].append(k)
        if field.kind == "VARCHAR" and field.terms:
            for item in items:
                if (
                    item.kind == "text"
                    and any(t.casefold() == item.value.casefold() for t in field.terms)
                    and Test(field, "eq", item).sql() == sql
                ):
                    evidence[("label", item.value)].append(k)
    protected = set()
    for keys in evidence.values():
        if len(keys) == 1:
            k = keys[0]
            if votes[k]["probabilities"][votes[k]["choice"]] >= 0.65:
                protected.add(k)
    for check, v in reviewed.items():
        k = check.removeprefix("check_")
        if v["choice"] == "skip" and k not in protected:
            votes[k] = {"choice": "skip", "probabilities": {"skip": 1.0}}
        elif v["choice"] == "keep" and "literal" in checks[check][1]:
            tasks[k][1]["grounded"] = selected[k]
            votes[k] = {"choice": "grounded", "probabilities": {"grounded": 1.0}}


def _grouping(client, state, tasks, chosen):
    active = [k for k in tasks if chosen[k] != "skip"]
    if not 2 <= len(active) <= 6:
        return {}, {}
    names = {k: f"P{i}" for i, k in enumerate(active, 1)}
    state += "\nProposed row conditions:\n" + "\n".join(
        f"{names[k]} = {tasks[k][1][chosen[k]]}" for k in active
    )
    layouts = {f"g{i}": groups for i, groups in enumerate(_layouts(active))}
    options = {
        key: " AND ".join("(" + " OR ".join(names[k] for k in group) + ")" for group in groups)
        for key, groups in layouts.items()
    }
    vote = ask(
        client,
        state,
        {
            "logic": (
                "Which conditions must hold together on each row? Put alternatives across fields in the same OR group. A shared restriction must hold for every alternative.",
                options,
            )
        },
    )
    return layouts, vote


def _tasks(fields, question, base, today):
    plain = _QUOTED.sub(" ", question).casefold()
    old = defaultdict(list)
    for test in base.tests:
        if test.scope == "where":
            old[test.field].append(test)
    years = [expr for f in fields.values() if (expr := _year_expr(f))]
    same = _YEAR.search(plain)
    repeated = len(years) > 1 and re.search(r"\b(?:19|20|21)\d\d\b", plain)
    disjunction = _OR.search(plain)
    multi = re.search(r"\b(?:and|both|also)\b|(?<!\d)[,;]", plain)
    evidence = old or _RESTRICT.search(plain) or _QUOTED.search(question)
    indexed = any(f.kind == "VARCHAR" and f.terms for f in fields.values())
    if not (
        (len(years) > 1 and same)
        or (repeated and multi)
        or (disjunction and sum(f.kind == "BOOLEAN" for f in fields.values()) >= 2)
        or (evidence and (disjunction or multi or len(old) > 1 or indexed))
    ):
        return {}, False
    items, text = periods(question, today), question.casefold()
    joint = composite_constraints(fields, items, text)
    tasks = {}
    has_code = False
    for k, field in fields.items():
        # Canonicalization may expand a user word into a stored label. All
        # options in this pass use only literal spellings from the question.
        clean = replace(field, terms=())
        offers = {}
        previous = old.get(field)
        if previous and all(_grounded(t, text) for t in previous):
            union = base.combine == "or" or (
                base.combine == "values" and all(t.op == "eq" for t in previous)
            )
            parts = [replace(t, field=clean).sql() for t in previous]
            join = " OR " if union else " AND "
            offers[parts[0] if len(parts) == 1 else join.join(f"({s})" for s in parts)] = None
        for code in islice(_codes(field, items, plain), 12):
            offers[code] = None
            has_code = True
        offers.update(dict.fromkeys(joint.get(k, ())))
        offers.update(dict.fromkeys(constraints(clean, items, text)))
        if offers:
            tasks["where_" + k] = (
                f"Which exact row restriction applies to {field.label} ({field.kind})? Include a single year or value on multiple fields when requested. Include alternatives even when another field could satisfy the same condition. Ignore output values, metric-only filters, sorting and join keys.",
                {"skip": "No requested row restriction"}
                | {f"v{i}": opt for i, opt in enumerate(islice(offers, 42))},
            )
    if same and len(years) > 1:
        op = "=" if same[1] == "same" else "<>"
        tasks["calendar"] = (
            "Which pair of events must have matching or differing calendar years on the same row?",
            {"skip": "No calendar comparison"}
            | {
                f"y{i}": f"{a} {op} {b}"
                for i, (a, b) in enumerate(islice(combinations(years, 2), 60))
            },
        )
    if (
        not has_code
        and "calendar" not in tasks
        and (len(tasks) < 2 or not (multi or disjunction or len(old) > 1))
    ):
        return {}, False
    return tasks, bool(disjunction)


def candidates(client, fields, request, question, base, today):
    """Repair WHERE separately from metric conditions, HAVING and ordering."""
    if not isinstance(base, Plan) or base.set_op or base.relations or base.join == "anti":
        return
    tables = {base.root, *(e.right for e in base.tree)}
    fields = {k: f for k, f in fields.items() if f.table in tables}
    if not fields or len(fields) > 55:
        return
    fixed = tuple(t for t in base.tests if t.scope != "where")
    # Do not change a conditional measure or reveal an implicit catalog expansion
    # while asking the verifier to review the regenerated SQL.
    if any(
        not _grounded(t, question.casefold())
        or t.sql() != replace(t, field=replace(t.field, terms=())).sql()
        for t in fixed
    ):
        return
    try:
        tasks, disjunction = _tasks(fields, question, base, today)
    except InvalidPlan:
        return
    if not tasks:
        return
    outputs = [
        base.window_sql() if base.window and base.window_slot == i else out.expr()
        for i, out in enumerate(base.outputs, 1)
    ]
    state = request + "\nBound outputs: " + ", ".join(outputs)
    state += "\nFields: " + ", ".join(f"{f.label} ({f.kind})" for f in fields.values())
    votes = ask(client, state, tasks)
    _reconcile(client, state, tasks, votes, fields, periods(question, today))
    first = best(votes)
    layouts = {}
    if disjunction:
        if sum(v != "skip" for v in first.values()) > 6:
            return
        layouts, logic = _grouping(client, state, tasks, first)
        votes.update(logic)
    original = base.sql()
    for chosen, changes in alternatives(votes, limit=24):
        active = {k: tasks[k][1][chosen[k]] for k in tasks if chosen[k] != "skip"}
        if not active or (disjunction and len(active) > 1 and not layouts):
            continue
        groups = layouts.get(chosen.get("logic"), tuple((k,) for k in active))
        if {k for group in groups for k in group} != active.keys():
            continue
        clauses = tuple(_Clause(tuple(active[k] for k in group)) for group in groups)
        revised = replace(base, tests=fixed, relations=clauses)
        if revised.sql() != original:
            yield revised, {"filter_repair": changes}
