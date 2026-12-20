"""Compare one aggregate over two calendar intervals at a shared grain."""

import re
from dataclasses import dataclass
from datetime import date

from beak.periods import _COUNTS, _MONTH, _MONTHS

from .algebra import AGGREGATES, Field, InvalidPlan, Output, Plan, Test, numeric, temporal
from .choices import OPS, alternatives, ask
from .literals import _QUOTED, Literal, limits
from .report import Report, constraints, periods

_SIGNAL = re.compile(
    r"\b(?:compar\w*|versus|vs|between|both|either|only|but not|without|except|"
    r"intersect\w*|union|difference|delta|growth|change\w*|increase\w*|decrease\w*|"
    r"respectively|separate\w*|side.by.side|higher|lower|more|less|fewer|each year|minus|subtract\w*)\b",
    re.IGNORECASE,
)

_LAYOUTS = {
    "pair": ("First and second metrics", ("a", "b")),
    "delta": ("Only the change, second minus first", ("d",)),
    "percent": ("Only percentage change", ("p",)),
    "pair_delta": ("First metric, second metric, change", ("a", "b", "d")),
    "pair_percent": ("First metric, second metric, percentage change", ("a", "b", "p")),
    "pair_both": ("Both metrics, change and percentage change", ("a", "b", "d", "p")),
    "keys": ("Only identifiers or labels of qualifying groups", ()),
    "count": ("One total number of qualifying groups", ()),
}


_YEAR = re.compile(r"\b(?:19|20|21)\d{2}\b")
_MONTH_NUM = r"(?:0?[1-9]|1[0-2]|" + "|".join(k for k, n in _COUNTS.items() if 1 <= n <= 12) + ")"
_SEP = r"(?:,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+)"
_MONTH_LIST = re.compile(
    rf"""\b(?:
        (?P<edge>first|last|final)\s+(?P<count>{_MONTH_NUM})\s+months?
        | months?\s+(?P<start>{_MONTH_NUM})\s*(?:to|through|[-–—])\s*(?P<end>{_MONTH_NUM})
        | months?\s+(?P<numbers>{_MONTH_NUM}(?:{_SEP}{_MONTH_NUM})+)
        | (?P<names>(?:{_MONTH})(?:\.?{_SEP}(?:{_MONTH}))+)
    )\b""",
    re.IGNORECASE | re.VERBOSE,
)


def _recurring_months(question):
    """Separate a common set of calendar months from the year comparison.

    Keep offsets intact, so quoted literals survive and month counts are
    unavailable as ranking limits or unrelated numeric filter values.
    """
    masked = _QUOTED.sub(lambda m: " " * len(m[0]), question)
    if len(set(_YEAR.findall(masked))) != 2:
        return question, ()
    matches = list(_MONTH_LIST.finditer(masked))
    if len(matches) != 1:
        return question, ()
    m = matches[0]
    # A pair joined by "between ... and ..." denotes a contiguous range.
    if m["names"] and re.search(r"\bbetween\s*$", masked[: m.start()], re.IGNORECASE):
        return question, ()

    def number(s):
        return int(s) if s.isdigit() else _COUNTS[s.lower()]

    if m["names"]:
        names = re.findall(rf"\b(?:{_MONTH})\b", m["names"].lower())
        months = tuple(
            i for i, name in enumerate(_MONTHS, 1) if any(name.startswith(s[:3]) for s in names)
        )
    elif m["numbers"]:
        months = tuple(
            sorted({number(n) for n in re.findall(rf"\b{_MONTH_NUM}\b", m["numbers"].lower())})
        )
    elif m["edge"]:
        count = number(m["count"])
        start = 1 if m["edge"].lower() == "first" else 13 - count
        months = tuple(range(start, start + count))
    else:
        start, end = number(m["start"]), number(m["end"])
        months = tuple(i for i in range(1, 13) if (i - start) % 12 <= (end - start) % 12)
    return question[: m.start()] + " " + question[m.end() :], months


def _year_windows(question, spans):
    """Bind an unqualified calendar slice to each named year.

    A range and a repeated mention of its year are often both recognized by
    the period scanner. The more precise date bounds take precedence.
    """
    years = list(dict.fromkeys(int(y) for y in _YEAR.findall(question)))
    if len(years) != 2 or not all(s.start and s.end for s in spans):
        return spans
    # The scanner can emit the inclusive range plus bare endpoint years
    # repeated in the projection or sort request. Drop the redundant envelope.
    envelope = (date(min(years), 1, 1), date(max(years) + 1, 1, 1))
    if len(spans) > 1 and any((s.start, s.end) == envelope for s in spans):
        if all(_full_year(s) or (s.start, s.end) == envelope for s in spans):
            return [Literal(str(y), "period", "", date(y, 1, 1), date(y + 1, 1, 1)) for y in years]
        spans = [s for s in spans if (s.start, s.end) != envelope]
    slices = [s for s in spans if not _full_year(s)]
    if len(slices) == 2 and {s.start.year for s in slices} == set(years):
        return sorted(slices, key=lambda s: years.index(s.start.year))
    if len(slices) != 1 or re.search(r"\b(?:full|whole|complete) year\b", question, re.IGNORECASE):
        return spans
    window = slices[0]
    if (
        window.start.day != 1
        or window.end.day != 1
        or (window.end - window.start).days >= 365
        or not re.search(r"\b(?:[a-z]{3,}|q[1-4])\b", window.label, re.IGNORECASE)
        or re.search(r"\b(?:previous|last|this|current|past|prior)\b", window.label, re.IGNORECASE)
    ):
        return spans
    result = []
    for year in years:
        first = window.start.replace(year=year)
        end = window.end.replace(year=year + window.end.year - window.start.year)
        result.append(Literal(f"[{first}, {end})", "period", "", first, end))
    return result


def _pair(question, today):
    # Quoted category values can look like months or years.
    text = _QUOTED.sub(" ", question)
    items = periods(question, today)
    spans = [v for v in periods(text, today) if v.kind == "period"]
    # The shared period resolver treats "from A to B" as one interval. For a
    # change between two points, the endpoints themselves are the two periods.
    if len(spans) == 1 and re.search(
        r"\b(?:compar\w*|delta|growth|change|difference|increase\w*|decrease\w*)\b",
        text,
        re.IGNORECASE,
    ):
        split = re.sub(r"\bbetween\b", " ", text, flags=re.IGNORECASE)
        split = re.sub(r"\b(?:to|and)\b", " vs ", split, flags=re.IGNORECASE)
        spans = [v for v in periods(split, today) if v.kind == "period"]
    spans = _year_windows(text, spans)
    if len(spans) != 2 or not all(v.start and v.end for v in spans):
        return (), ()
    if (spans[0].start, spans[0].end) == (spans[1].start, spans[1].end):
        return (), ()
    a, b = spans
    if (
        a.start <= b.start and a.end >= b.end or b.start <= a.start and b.end >= a.end
    ) and not re.search(
        r"\b(?:compar\w*|versus|vs|change|share|difference|against|relative)\b", text, re.IGNORECASE
    ):
        return (), ()
    return tuple(spans), items


def _full_year(period):
    return period.start.month == period.start.day == 1 and period.end == date(
        period.start.year + 1, 1, 1
    )


def _predicate(field, period, month=None):
    if temporal(field.kind):
        return Test(field, "eq", period).sql()
    if month is not None:
        if not _month_grain(period) or not numeric(month.kind) or not numeric(field.kind):
            raise InvalidPlan("Calendar columns require complete months")
        first, end = period.start, period.end
        if end.year == first.year or (end.year == first.year + 1 and end.month == 1):
            last = end.month - 1 or 12
            return f"({field.sql} = {first.year} AND {month.sql} BETWEEN {first.month} AND {last})"
        value = f"({field.sql}, {month.sql})"
        return f"({value} >= ({first.year}, {first.month}) AND {value} < ({end.year}, {end.month}))"
    if numeric(field.kind) and _full_year(period):
        return Test(field, "eq", Literal("Year", "number", str(period.start.year))).sql()
    raise InvalidPlan("Expected a date or calendar year column")


def _month_grain(period):
    return period.start.day == period.end.day == 1


@dataclass(frozen=True)
class Comparison:
    plan: Plan
    event: Field
    periods: tuple[Literal, Literal]
    filters: tuple[str, ...]
    layout: str
    membership: str
    trend: str
    zero: bool
    sort: str
    descending: bool
    limit: int | None
    month: Field | None = None

    @property
    def root(self):
        return self.plan.root

    @property
    def tree(self):
        return self.plan.tree

    def sql(self):
        *groups, metric = self.plan.outputs
        if self.layout in {"keys", "count"} and not groups:
            raise InvalidPlan("Group membership requires an identifier")
        if len(set(groups)) != len(groups) or not metric.aggregate:
            raise InvalidPlan("Invalid group or metric")
        tests = [_predicate(self.event, span, self.month) for span in self.periods]
        slots = [("where", f"({tests[0]} OR {tests[1]})")]
        slots.extend(("where", condition) for condition in self.filters)
        keys = [f"k{i}" for i in range(len(groups))]
        names = [*keys, "a", "b"]
        outputs = [*groups, metric, metric]
        # Presence depends on rows, including a row where the measure is NULL.
        count = Output(None, "count")
        left, right = "a", "b"
        if metric != count and self.membership != "either":
            left, right = "na", "nb"
            names.extend([left, right])
            outputs.extend([count, count])
        for index in range(len(groups), len(outputs)):
            slots.append((f"o{index + 1}", tests[(index - len(groups)) % 2]))
        inner = Plan(self.root, self.tree, tuple(outputs))
        source = Report(inner, tuple(slots), False, (), self.zero).sql()
        exprs = {"a": "a", "b": "b", "d": "(b - a)", "p": "100.0 * (b - a) / nullif(a, 0)"}
        projection = [*keys, *(exprs[k] for k in _LAYOUTS[self.layout][1])]
        if self.layout == "count":
            projection = ["count(*)"]
        sql = f"SELECT {', '.join(projection)}\nFROM ({source}) AS paired({', '.join(names)})"
        membership = {
            "either": "",
            "both": f"{left} > 0 AND {right} > 0",
            "first": f"{left} > 0 AND {right} = 0",
            "second": f"{left} = 0 AND {right} > 0",
            "one": f"({left} > 0) <> ({right} > 0)",
        }[self.membership]
        trend = {"all": "", "up": "b > a", "down": "b < a", "same": "b = a"}[self.trend]
        conditions = [s for s in (membership, trend) if s]
        if conditions:
            sql += "\nWHERE " + " AND ".join(conditions)
        if keys and self.layout != "count":
            order = list(keys)
            if self.sort != "keys":
                order.insert(0, exprs[self.sort] + (" DESC" if self.descending else " ASC"))
            sql += "\nORDER BY " + ", ".join(order)
            if self.limit is not None:
                sql += f"\nLIMIT {int(self.limit)}"
        return sql


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Ask only when two concrete time spans and a comparative intention are present."""
    if not trees or not (_SIGNAL.search(question) or shape.get("set", "none") != "none"):
        return
    calendar_text, recurring = _recurring_months(question)
    spans, items = _pair(calendar_text, today)
    if not spans or (recurring and not all(map(_full_year, spans))):
        return
    cols = {k: f.label for k, f in fields.items()}
    dates = {k: (f, None) for k, f in fields.items() if temporal(f.kind)}
    for k, year in fields.items():
        if not numeric(year.kind) or "year" not in year.column.casefold():
            continue
        if all(map(_full_year, spans)) and not recurring:
            dates[k] = (year, None)
        elif all(map(_month_grain, spans)):
            for j, month in fields.items():
                if (
                    month.table == year.table
                    and month != year
                    and numeric(month.kind)
                    and "month" in month.column.casefold()
                ):
                    dates[f"{k}_{j}"] = (year, month)
    if not dates:
        return
    ns = limits(calendar_text)
    tasks = {
        "date": (
            "Which calendar fields define both periods?",
            {
                key: event.label + (" and " + month.label if month else "")
                for key, (event, month) in dates.items()
            },
        ),
        "key": (
            "First grouping or membership identifier? Ignore the date and all measures.",
            {"none": "Overall comparison"} | cols,
        ),
        "second_key": (
            "Is there a SECOND grouping field in the output?",
            {"none": "No other grouping"} | cols,
        ),
        "metric": (
            "Which field is summarized in each period?",
            {"rows": "Count all records"} | cols,
        ),
        "op": (
            "Which statistic is computed separately in each period?",
            {k: v for k, v in OPS.items() if k in AGGREGATES},
        ),
        "layout": (
            "What is requested in addition to the group labels?",
            {k: v[0] for k, v in _LAYOUTS.items()},
        ),
        "membership": (
            "Which periods must have activity for a group to qualify?",
            {
                "either": "At least one period, including both (default)",
                "both": "Require records in both",
                "first": "First only",
                "second": "Second only",
                "one": "Exactly one of the periods",
            },
        ),
        "trend": (
            "Is a direction of change REQUIRED to qualify? Ignore ranking.",
            {
                "all": "No direction filter",
                "up": "Only increases",
                "down": "Only decreases",
                "same": "Only unchanged",
            },
        ),
        "zero": (
            "Replace missing metrics with zero?",
            {"no": "Keep ordinary aggregate nulls", "yes": "Use zero"},
        ),
        "sort": (
            "Which primary sort key?",
            {
                "keys": "Group labels in order",
                "a": "First metric",
                "b": "Second metric",
                "d": "Difference",
                "p": "Percent change",
            },
        ),
        "direction": ("Primary sort direction?", {"asc": "Ascending", "desc": "Descending"}),
        "limit": (
            "Maximum number of groups to return?",
            {"none": "Unlimited", "one": "Single winner"}
            | {k: str(n) for k, n in ns.items() if n != 1},
        ),
        "tree": (
            "Which relationships supply the report?",
            {
                str(i): ", ".join(f"{e.left}.{x}={e.right}.{y}" for e in tree for x, y in e.pairs)
                or root
                for i, tree in enumerate(trees)
            },
        ),
    }
    calendar_fields = {field for pair in dates.values() for field in pair}
    for key, field in fields.items():
        if field in calendar_fields:
            continue
        options = dict.fromkeys(constraints(field, items, question.casefold()))
        if options:
            tasks["filter_" + key] = (
                f"Is {field.label} explicitly restricted in BOTH periods? Ignore time bounds, grouping and output measures.",
                {"none": "No additional condition"}
                | {f"v{i}": value for i, value in enumerate(list(options)[:75])},
            )
    state = request + "\n" + schema.describe({f.table for f in fields.values()})
    state += (
        f"\nFirst period [{spans[0].start}, {spans[0].end}), "
        f"second period [{spans[1].start}, {spans[1].end}). "
        "The same metric is calculated twice, once in each period. "
        "Use one output row per group. A change is second minus first."
    )
    if recurring:
        state += f" Both periods use only calendar months {recurring}. This restriction is already bound."
    votes = ask(client, state, tasks)
    for chosen, changes in alternatives(votes, limit=25):
        groups = tuple(
            Output(fields[chosen[k]]) for k in ("key", "second_key") if chosen[k] in fields
        )
        metric = Output(fields.get(chosen["metric"]), chosen["op"])
        if chosen["layout"] in {"keys", "count"} and chosen["trend"] == "all":
            metric = Output(None, "count")
        if not metric.field and metric.op != "count":
            continue
        filters = tuple(
            tasks[k][1][v] for k, v in chosen.items() if k.startswith("filter_") and v != "none"
        )
        plan = Plan(root, tuple(trees[int(chosen["tree"])]), (*groups, metric))
        event, month = dates[chosen["date"]]
        if recurring:
            arg = month.sql if month else f"month({event.sql})"
            filters += (f"{arg} IN ({', '.join(map(str, recurring))})",)
        yield (
            Comparison(
                plan,
                event,
                spans,
                filters,
                chosen["layout"],
                chosen["membership"],
                chosen["trend"],
                chosen["zero"] == "yes",
                chosen["sort"],
                chosen["direction"] == "desc",
                ns.get(chosen["limit"], 1 if chosen["limit"] == "one" else None),
                month,
            ),
            {"period_comparison": changes},
        )
