"""Select complete typed expressions and predicates, then attach them to a grain."""

import calendar
import re
from dataclasses import dataclass, replace
from datetime import date

from beak.periods import _PERIOD

from .algebra import (
    Field,
    InvalidPlan,
    Output,
    Plan,
    Test,
    ident,
    literal_sql,
    numeric,
    temporal,
    tie_breakers,
)
from .branches import branch_candidates
from .choices import alternatives, ask, best
from .literals import _QUOTED, Literal, filter_text, limits, literals, ranking_limits, thresholds
from .ranges import composite_constraints, extra_constraints
from .text_predicates import text_categorical_tasks, text_constraints

DIRECTIONS = {"asc": "ASC", "desc": "DESC"}


def chronology(question):
    """Return the direction of an explicit temporal superlative before tie breakers."""
    head = re.split(
        r"\(|\b(?:ties|tie[- ]?break\w*|breaking ties)\b", question, maxsplit=1, flags=re.IGNORECASE
    )[0]
    newest = re.search(r"\b(?:latest|newest|most recent(?:ly)?)\b", head, re.IGNORECASE)
    oldest = re.search(r"\b(?:earliest|oldest|least recent(?:ly)?)\b", head, re.IGNORECASE)
    if bool(newest) != bool(oldest):
        return "desc" if newest else "asc"
    return None


def periods(question, today):
    """Treat a single reporting year as a common context for unqualified subperiods."""
    question = filter_text(question)
    found = set(re.findall(r"\b(?:19|20|21)\d{2}\b", question))
    anchor = date(int(next(iter(found))), 1, 1) if len(found) == 1 else today
    items = list(literals(question, anchor).values())
    for i, word in enumerate(("first", "second", "third", "fourth"), 1):
        for kind, n in (("quarter", 3), ("half", 6)):
            if i * n > 12:
                continue
            match = re.search(
                rf"\b(?:{word}|{i}(?:st|nd|rd|th))\s+{kind}(?:\s+(?:of\s+)?(\d{{4}}))?\b",
                question,
                re.IGNORECASE,
            )
            if match:
                year = int(match[1] or anchor.year)
                end_year = year + i * n // 12
                # A half-open range needs a representable first day after the period.
                if year < date.min.year or end_year > date.max.year:
                    continue
                start = date(year, 1 + (i - 1) * n, 1)
                end = date(end_year, i * n % 12 + 1, 1)
                items.insert(0, Literal(match[0], "period", "", start, end))
    return items


def _time_tokens(text):
    """Reserve explicit date words for date predicates unless the field supports them."""
    plain = _QUOTED.sub(" ", text).casefold()
    for period in _PERIOD.finditer(plain):
        if not (
            period["intro"] or period["operator"] or period["end"] or re.search(r"\d{4}", period[0])
        ):
            continue
        for point in (period["start"], period["end"]):
            if point and (token := re.match(r"[a-z]+\d?", point)):
                yield token[0]


def constraints(field, items, text):
    """Enumerate only tests supported by the type and language in the request."""
    yield from extra_constraints(field, items, text)
    col = field.sql
    if re.search(
        r"\b(known|recorded|missing|available|unrecorded|null|non.?null|without|measured|unknown|present|filled in|provided|absent)\b",
        text,
    ):
        yield f"{col} IS NULL"
        yield f"{col} IS NOT NULL"
    if field.kind == "BOOLEAN":
        yield f"{col} = TRUE"
        yield f"{col} = FALSE"
    elif temporal(field.kind):
        ranges = []
        for item in items:
            if item.kind == "period":
                ranges.append(Test(field, "eq", item).sql())
            if item.kind == "date":
                for op in ("eq", "lt", "le", "gt", "ge"):
                    yield Test(field, op, item).sql()
        yield from ranges
        if len(ranges) >= 2 and re.search(r"\b(?:or|either|and)\b", text):
            yield "(" + " OR ".join(ranges) + ")"
        for i, month in enumerate(calendar.month_name):
            if i and re.search(r"\b" + month.casefold() + r"\b", text):
                yield f"month({col}) = {i}"
        if "weekend" in text or "weekday" in text:
            yield f"dayofweek({col}) IN (0, 6)"
            yield f"dayofweek({col}) BETWEEN 1 AND 5"
    elif numeric(field.kind):
        for op, bound in thresholds(text):
            yield Test(field, op, bound).sql()
        nums = [v for v in items if v.kind == "number"]
        if re.search(
            r"\b(zero|positive|negative|nonzero|non-zero|no|none|without|nonnegative)\b", text
        ):
            nums.insert(0, Literal("zero", "number", "0"))
        for item in nums:
            if (
                len(item.value) == 4
                and item.value.startswith(("19", "20", "21"))
                and "year" not in field.column.lower()
            ):
                continue
            for op in ("eq", "gt", "lt", "le", "ge", "ne"):
                yield Test(field, op, item).sql()
    elif field.kind == "VARCHAR":
        yield from text_constraints(field, items, text)
        reserved = set(_time_tokens(text))
        if reserved:
            reserved.difference_update(v.casefold() for v in field.terms)
            if not field.terms and re.search(
                r"(?:^|_)(?:month|quarter)(?:_?name)?$", field.column, re.IGNORECASE
            ):
                reserved.clear()
        for item in items:
            if item.kind == "text" and len(item.value) < 70:
                if not item.quoted and item.value.casefold() in reserved:
                    continue
                yield Test(field, "eq", item).sql()


def _possible_outputs(fields, focus, text):
    def add(field):
        yield Output(field)
        yield Output(field, "unique")
        yield Output(field, "count")
        if temporal(field.kind):
            for unit in ("day", "month", "quarter", "week", "year"):
                if unit in text or re.search("daily|annual", text):
                    yield Output(field, calc=unit)
                    if unit != "week":
                        yield Output(field, calc=unit + "_num")
                    if re.search(r"\b(?:span|between|elapsed|apart|difference|duration)\b", text):
                        yield Output(field, "span", unit)
        if temporal(field.kind) or numeric(field.kind):
            yield Output(field, "min")
            yield Output(field, "max")
        if numeric(field.kind):
            for op in ("avg", "sum", "median", "stddev_samp"):
                yield Output(field, op)
            if re.search(r"\b(?:spread|range|difference between)\b", text):
                yield Output(field, "spread")
            if re.search(r"\b(?:coefficient of variation|stddev|standard deviation|cv)\b", text):
                yield Output(field, "coefficient")

    yield Output(None, "count")
    for f in fields:
        yield from add(f)
    if re.search(r"days?|elapsed|duration|time between", text):
        dates = [f for f in fields if temporal(f.kind)]
        for left in dates:
            for right in dates:
                if left != right:
                    for op in ("avg", "max", "min", "raw"):
                        yield Output(left, op, "days", right)
    nums = [f for f in focus if numeric(f.kind)]
    for a in nums[:5]:
        for b in nums[:5]:
            if a == b:
                continue
            for calc in ("sub", "add", "mul", "ratio", "discount"):
                if calc in {"mul", "add"} and a.label > b.label:
                    continue
                yield Output(a, "sum", calc, b)
                if re.search("average|mean", text):
                    yield Output(a, "avg", calc, b)


def _order_options(width):
    return {
        f"{i}{d}": f"Column {i} {sql}" for i in range(1, width + 1) for d, sql in DIRECTIONS.items()
    }


def _sort(chosen, width):
    order = []
    for i in range(1, width + 1):
        key = chosen.get(f"s{i}", "stop")
        if key == "stop":
            break
        col = int(key[:-3] if key.endswith("asc") else key[:-4])
        if col not in {j for j, _ in order}:
            order.append((col, key.endswith("desc")))
    return tuple(order)


@dataclass(frozen=True)
class Report:
    plan: Plan
    filters: tuple[tuple[str, str], ...]
    preserve: bool
    rank: tuple
    zero: bool

    @property
    def root(self):
        return self.plan.root

    @property
    def tree(self):
        return self.plan.tree

    def sql(self):
        p = self.plan
        filters = {}
        for scope, test in self.filters:
            filters.setdefault(scope, []).append(test)
        proj = []
        groups = []
        for i, out in enumerate(p.outputs, 1):
            metric = " AND ".join(filters.get(f"o{i}", ()))
            col = out.expr(metric)
            if not out.aggregate:
                groups.append(str(i))
            elif self.zero and out.op in ("sum", "avg"):
                col = f"coalesce({col}, 0)"
            if col in proj:
                raise InvalidPlan("Repeated column")
            proj.append(col)
        source = ident(self.root)
        for edge in p.tree:
            conditions = " AND ".join(
                f"{ident(edge.left)}.{ident(a)}={ident(edge.right)}.{ident(b)}"
                for a, b in edge.pairs
            )
            source += (
                f"\n{'LEFT ' if self.preserve else ''}JOIN {ident(edge.right)} ON {conditions}"
            )
        sql = f"SELECT {', '.join(proj)}\nFROM {source}"
        if filters.get("where"):
            sql += "\nWHERE " + " AND ".join(filters["where"])
        if groups and (len(groups) != len(proj) or filters.get("having")):
            sql += "\nGROUP BY " + ", ".join(groups)
        having = list(filters.get("having", ()))
        if p.having:
            m, check = p.having
            having.append(check.sql(m.expr()))
        if having:
            sql += "\nHAVING " + " AND ".join(having)
        if self.rank:
            partition, sort, n = self.rank
            rules = [f"{col.sql} {'DESC' if desc else 'ASC'}" for col, desc in sort]
            used = [partition.sql, *(col.sql for col, _ in sort)]
            ordering = ", ".join([*rules, *tie_breakers(proj, p.order, used)])
            sql += f"\nQUALIFY row_number() OVER (PARTITION BY {partition.sql} ORDER BY {ordering}) <= {int(n)}"
        if p.order:
            sql += "\nORDER BY " + ", ".join(
                f"{i} {'DESC' if desc else 'ASC'}" for i, desc in p.order
            )
        if p.limit:
            sql += f"\nLIMIT {p.limit}"
        return sql


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Compose typed alternatives. No strings supplied by a model are executed."""
    width = int(shape["width"])
    if width > 9 or len(fields) > 65 or not trees:
        return
    items = periods(question, today)
    text = question.casefold()
    state = request + "\nRelations:\n" + schema.describe({f.table for f in fields.values()})
    joint = composite_constraints(fields, items, text)
    focus = {}
    for key, f in fields.items():
        focus[key] = (
            f"What role does {f.label} ({f.kind}) play in the requested projection? Exclude join-only keys.",
            {
                "none": "Not returned",
                "label": "Group or detail field to display",
                "metric": "Operand of a metric or calculation",
            },
        )
        tests = dict.fromkeys([*joint.get(key, ()), *constraints(f, items, text)])
        if tests:
            focus["p" + key] = (
                f"Does the user restrict values of {f.label} in any part of the question including conditional measures? Ignore sorting, output formatting, group thresholds and joins. Never infer unrequested restrictions.",
                {"none": "No restriction on this field"}
                | {f"v{i}": v for i, v in enumerate(list(tests)[:90])},
            )
    focus["layout"] = (
        "Choose the structure of the final report.",
        {
            "groups": "Group keys and one or more metrics",
            "row": "List individual rows",
            "rank": "Choose the best or worst individual row(s) WITHIN each group",
            "total": "Overall totals or single result",
        },
    )
    lists, queries = text_categorical_tasks(fields, question)
    first = ask(client, state, focus | queries)
    a = best(first)
    ranked = sorted(fields, key=lambda k: first[k]["probabilities"]["none"])
    basis = [fields[k] for k in ranked[:12]]
    operands = [fields[k] for k in ranked if a[k] == "metric"][:5]
    exprs = {f"e{i}": e for i, e in enumerate(_possible_outputs(basis, operands, text)) if i < 205}
    labels = {k: e.expr() for k, e in exprs.items()}
    hints = [fields[k].label + " (" + a[k] + ")" for k in ranked if a[k] != "none"]
    state += "\nPotential fields: " + ", ".join(hints)
    slots = {}
    for i in range(1, width + 1):
        slots[f"o{i}"] = (
            f"Select the exact SQL expression for final output column #{i} of {width}. Include labels in the requested order. Default labels before metrics. Restrictions are applied separately.",
            labels,
        )
    if a["layout"] == "rank" and shape.get("include_ties"):
        # The dedicated extrema strategy supports tied ranks.
        return
    ns = (
        ranking_limits(question, shape.get("row_limit"))
        if a["layout"] == "rank"
        else limits(question)
    )
    slots["limit"] = (
        "Choose the requested count limit for ranking. Ignore dates, filters and grouping thresholds.",
        {"no": "No maximum", "one": "Single extreme or winner"}
        | {k: f"Limit to {n}" for k, n in ns.items() if n != 1},
    )
    if len(trees) > 1:
        slots["tree"] = (
            "Choose join path and event roles.",
            {
                str(i): ", ".join(
                    f"{e.left}.{x} -> {e.right}.{y}" for e in tree for x, y in e.pairs
                )
                for i, tree in enumerate(trees)
            },
        )
    if a["layout"] == "rank":
        cols = {k: f.label for k, f in fields.items()}
        slots["part"] = (
            "For which grouping column does ranking restart? Use the displayed grouping column.",
            cols,
        )
        for i in range(1, 4):
            slots[f"r{i}"] = (
                f"Which field and direction form criterion #{i} of the WITHIN-group ordering? Include tie breakers. Different from the final displayed order.",
                {"stop": "No further ranking criterion"}
                | {
                    key + d: v + " " + vdir
                    for key, v in cols.items()
                    for d, vdir in DIRECTIONS.items()
                },
            )
    second = ask(client, state, slots)
    b = best(second)
    outputs = [exprs[b[f"o{i}"]] for i in range(1, width + 1)]
    names = {f"o{i}": f"{i}. {out.expr()}" for i, out in enumerate(outputs, 1)}
    review = state + "\nProposed SELECT positions: " + ", ".join(names.values())
    details = {}
    predicates = {}
    categories = {k: (group, fields[a[k]]) for k, group in lists.items() if a[k] in fields}
    metrics = {k: name for k, name in names.items() if outputs[int(k[1:]) - 1].aggregate}
    for key, (group, field) in categories.items():
        details[key] = group.scopes(field, metrics)
    for k, f in fields.items():
        pk = "p" + k
        if pk in a and a[pk] != "none":
            predicates[pk] = focus[pk][1][a[pk]]
            details[pk] = (
                f"Which records must satisfy {predicates[pk]}? Ignore a predicate that isn't needed. Use a conditional aggregate when preserving groups with zero matches.",
                {"no": "Not requested or wrong restriction", "where": "All rows before grouping"}
                | {
                    key: "Only measure " + name
                    for key, name in names.items()
                    if outputs[int(key[1:]) - 1].aggregate
                },
            )
    # A field may be filtered globally and again within individual metrics.
    local = {}
    for key in ranked:
        field = fields[key]
        if field.kind == "VARCHAR":
            continue
        for test in constraints(field, items, text):
            if test not in predicates.values() and " OR " not in test:
                if not (" IS " in test or " = " in test or "dayofweek" in test or "DATE " in test):
                    continue
                local.setdefault(test, None)
    if re.search(r"days? (?:after|before|apart)|difference in days", text):
        dates = [f for f in basis if temporal(f.kind)]
        for start in dates:
            for stop in dates:
                if start == stop:
                    continue
                for v in items:
                    if v.kind == "number" and len(v.value) < 4:
                        for cmp in (">", ">=", "<", "<=", "="):
                            local[
                                f"date_diff('day', {start.sql}, {stop.sql}) {cmp} {literal_sql(v)}"
                            ] = None
    local = {f"x{i}": test for i, test in enumerate(list(local)[:180])}
    globals_ = ", ".join(predicates.values())
    if local:
        for i, out in enumerate(outputs, 1):
            if out.aggregate:
                details[f"local{i}"] = (
                    f"Besides the possible global constraints {globals_}, is there another FILTER condition specific to output {names[f'o{i}']}? Choose only if explicitly required. Handle subperiods, conditional counts and constraints for individual metrics.",
                    {"none": "No further condition"} | local,
                )
    for i in range(1, min(width, max(int(shape["sorts"]), 2)) + 1):
        details[f"s{i}"] = (
            f"Which column and direction is final sort key #{i}, including tie breakers? Ignore within-group ranking. Default chronology for dates, descending measure then ascending labels otherwise.",
            {"stop": "No more sort keys"} | _order_options(width),
        )
    details["zero"] = (
        "Should missing metrics be returned as 0?",
        {"no": "Ordinary aggregation", "yes": "Include missing as zero"},
    )
    details["keep"] = (
        "Which rows to retain at joins?",
        {"inner": "Matching rows only", "left": "Include entities with zero matches"},
    )
    third = ask(client, review, details)
    for chosen, changes in alternatives(second | third, limit=30):
        try:
            out = tuple(exprs[chosen[f"o{i}"]] for i in range(1, width + 1))
            # Only an accepted category selection supersedes the single-value
            # predicate. Rejected proposals retain their original fallback.
            grouped = {field for key, (_, field) in categories.items() if chosen[key] != "no"}
            filters = tuple(
                (chosen[k], test)
                for k, test in predicates.items()
                if chosen[k] != "no" and fields[k[1:]] not in grouped
            )
            filters += tuple(
                (f"o{i}", local[chosen[f"local{i}"]])
                for i in range(1, width + 1)
                if chosen.get(f"local{i}", "none") != "none"
            )
            filters += tuple(
                group.predicate(field, chosen[key])
                for key, (group, field) in categories.items()
                if chosen[key] != "no"
            )
            preserve = chosen["keep"] == "left"
            order = _sort(chosen, width)
            limit = ns.get(chosen["limit"], 1 if chosen["limit"] == "one" else None)
            rank = ()
            if "part" in chosen:
                rules = []
                for i in range(1, 4):
                    code = chosen[f"r{i}"]
                    if code == "stop":
                        break
                    col = fields[code[:-4] if code.endswith("desc") else code[:-3]]
                    if col not in {f for f, _ in rules}:
                        rules.append((col, code.endswith("desc")))
                if direction := chronology(question):
                    dates = [o.field for o in out if o.field and temporal(o.field.kind)]
                    if len(dates) == 1:
                        rules = [(dates[0], direction == "desc")] + [
                            rule for rule in rules if rule[0] != dates[0]
                        ]
                if not rules:
                    continue
                rank = (fields[chosen["part"]], tuple(rules), limit or 1)
                limit = None
            tree = tuple(trees[int(chosen.get("tree", "0"))])
            plan = Plan(
                root, tree, out, order=order, limit=limit, join="left" if preserve else "inner"
            )
            if not filters and not rank:
                yield from branch_candidates(schema, plan, changes, zero=chosen["zero"] == "yes")
            if preserve and tree and out[0].field and not out[0].aggregate and not rank:
                # Keep the displayed entities as the left side, even when the first proposal began at the fact.
                anchor = out[0].field.table
                participants = {root, *(e.right for e in tree)}
                for keep_tree in schema.trees(anchor, participants, limit=1):
                    leaf = keep_tree[-1]
                    child = Field(
                        leaf.right, leaf.pairs[0][1], schema.tables[leaf.right][leaf.pairs[0][1]]
                    )
                    measured = tuple(
                        replace(o, field=child) if o.op == "count" and not o.field else o
                        for o in out
                    )
                    preserved = replace(plan, root=anchor, tree=tuple(keep_tree), outputs=measured)
                    by_metric = tuple(
                        (
                            scope if scope != "where" or ident(anchor) + "." in test else f"o{j}",
                            test,
                        )
                        for scope, test in filters
                        for j in (
                            [0]
                            if scope != "where" or ident(anchor) + "." in test
                            else [i for i, m in enumerate(measured, 1) if m.aggregate]
                        )
                    )
                    yield (
                        Report(preserved, by_metric, True, (), chosen["zero"] == "yes"),
                        {"preserved": anchor},
                    )
            yield (
                Report(plan, filters, preserve, rank, chosen["zero"] == "yes"),
                {"expression_search": changes},
            )
        except InvalidPlan:
            continue
