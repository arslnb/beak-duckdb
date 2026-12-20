"""Distinct membership across independently filtered, possibly disconnected sources."""

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from itertools import product
from math import prod

from .algebra import InvalidPlan, ident
from .choices import alternatives, ask, best, count
from .literals import _QUOTED, limits
from .ranges import composite_constraints
from .report import _order_options, _sort, constraints, periods
from .schema import _columns
from .streams import Column, Stream, _branch, _family, _paths

_SIGNAL = re.compile(
    r"\b(?:both|either|neither|but not|only in|without|not in|except|excluding|"
    r"union|intersect\w*|overlap\w*|common (?:to|between|among)|exclusive\w*|"
    r"shared (?:by|between|among)|across|"
    r"(?:exactly|at least|all|any) (?:one|two|three|four|[1-4])(?: of)?)\b",
    re.IGNORECASE,
)
_LETTERS = "abcd"


def _rules(letters):
    """Finite predicates over presence flags. Unspecified branches are unconstrained."""
    rules = {}
    for roles in product(("include", "exclude", "ignore"), repeat=len(letters)):
        by_letter = dict(zip(letters, roles, strict=True))
        positive = "".join(c for c in letters if by_letter[c] == "include")
        negative = "".join(c for c in letters if by_letter[c] == "exclude")
        if not positive:
            continue
        for op in ("all", "any") if len(positive) > 1 else ("all",):
            sep = " AND " if op == "all" else " OR "
            code = op + "_" + positive
            label = sep.join(positive).upper()
            test = "(" + sep.join(f"in_{c}" for c in positive) + ")"
            if not negative:
                rules[code] = label, test
                continue
            for suffix, join in (("except", " OR "), ("except_all", " AND ")):
                if suffix == "except_all" and len(negative) == 1:
                    continue
                rules[f"{code}_{suffix}_{negative}"] = (
                    f"({label}) excluding ({join.join(negative).upper()})",
                    test + " AND NOT (" + join.join(f"in_{c}" for c in negative) + ")",
                )
    for n in range(1, len(letters)):
        rules[f"exact{n}"] = f"Present in exactly {n} cohorts", f"memberships = {n}"
        if n > 1:
            rules[f"min{n}"] = f"Present in at least {n} cohorts", f"memberships >= {n}"
    return rules


@dataclass(frozen=True)
class SetPlan:
    """One row per composite key before any membership filters or counts."""

    relations: tuple[Stream, ...]
    outputs: tuple[str, ...]
    membership: str | None = None
    order: tuple[tuple[int, bool], ...] = ()
    limit: int | None = None
    keep_nulls: bool = False

    @property
    def root(self):
        return self.relations[0].root

    @property
    def tree(self):
        return ()

    def sql(self):
        if not 2 <= len(self.relations) <= 4 or len(set(self.relations)) != len(self.relations):
            raise InvalidPlan("Expected two to four independent cohorts")
        width = len(self.relations[0].values)
        if not 1 <= width <= 6 or any(
            len(s.values) != width or len(set(s.values)) != width for s in self.relations
        ):
            raise InvalidPlan("Unaligned cohort identities")
        for aligned in zip(*(s.values for s in self.relations), strict=True):
            if None in aligned or len({_family(f.kind) for f in aligned}) != 1:
                raise InvalidPlan("Incompatible identity columns")
        letters = _LETTERS[: len(self.relations)]
        rules = _rules(letters)
        keys = [f"k{i + 1}" for i in range(width)]
        if not self.outputs or len(set(self.outputs)) != len(self.outputs):
            raise InvalidPlan("Repeated or missing projection")
        if any(k not in keys and k not in rules for k in self.outputs):
            raise InvalidPlan("Unknown membership predicate")
        groups = [k for k in self.outputs if k in keys]
        if self.membership is not None:
            if self.membership not in rules or groups != keys:
                raise InvalidPlan("List the complete key of a selected cohort")
        elif len(groups) == len(self.outputs):
            raise InvalidPlan("Missing count")
        # Source tags survive UNION ALL. Grouping once here collapses repeats
        # including duplicates within a single cohort or its lookup path.
        columns = (Column("raw"),) * width
        union = "\nUNION ALL\n".join(s.sql(columns, i) for i, s in enumerate(self.relations))
        names = ", ".join(keys)
        flags = [
            f"count(*) FILTER (WHERE branch = {i}) > 0 AS in_{c}" for i, c in enumerate(letters)
        ]
        sql = f"WITH membership AS (\nSELECT {names}, {', '.join(flags)}, count(DISTINCT branch) AS memberships"
        sql += f"\nFROM (\n{union}\n) AS cohorts({names}, branch)"
        if not self.keep_nulls:
            sql += "\nWHERE " + " AND ".join(f"{k} IS NOT NULL" for k in keys)
        sql += f"\nGROUP BY {names}\n)"
        select = [
            k if k in keys else f"count(*) FILTER (WHERE {rules[k][1]})" for k in self.outputs
        ]
        sql += "\nSELECT " + ", ".join(select) + "\nFROM membership"
        if self.membership:
            sql += "\nWHERE " + rules[self.membership][1]
        elif groups:
            sql += "\nGROUP BY " + ", ".join(groups)
        if self.order:
            sql += "\nORDER BY " + ", ".join(
                f"{int(i)} {'DESC' if d else 'ASC'}" for i, d in self.order
            )
        if self.limit is not None:
            sql += f"\nLIMIT {int(self.limit)}"
        return sql


def _outline(tables):
    tasks = {
        "mode": (
            "Is the report about membership of distinct identities across two to four cohorts?",
            {
                "skip": "No, ordinary event totals, joins or unrelated filters",
                "list": "List distinct matching identities",
                "counts": "Count matching identities, possibly grouped or multiple counts side by side",
            },
        ),
        "keys": (
            "How many aligned fields form the distinct identity, including any displayed grouping dimensions? Ignore count columns.",
            count(6, 1),
        ),
        "nulls": (
            "Do missing identifiers form a valid key?",
            {"no": "Exclude incomplete identities", "yes": "Keep NULL as a distinct value"},
        ),
    }
    sources = {f"t{i}": t for i, t in enumerate(tables)}
    for i, c in enumerate(_LETTERS, 1):
        tasks[c] = (
            f"Which event table defines cohort {c.upper()}, number {i} in mention order? Reuse a table for separate filters or periods. Include exclusions as positive cohorts.",
            ({"skip": f"No cohort #{i}"} if i > 2 else {}) | sources,
        )
    return tasks, sources


def _role_options(schema, owners, allowed):
    """Select an entire bundle of foreign keys to one shared lookup at once."""
    roles = defaultdict(lambda: defaultdict(list))
    for edge in schema.edges:
        if edge.left in owners and edge.right in allowed and edge.right not in owners:
            roles[edge.right][edge.left].append(edge)
    stems = {
        (owner, col.name): col.stem or col.name
        for owner in owners
        for col in _columns(owner, schema.tables[owner])
    }
    for table, links in sorted(roles.items()):
        if len(links) != len(owners):
            continue
        repeated = [t for t in owners if len(links[t]) > 1]
        if not repeated or any(len(links[t]) > 8 for t in repeated):
            continue
        # With several repeated roles, prefer matching FK names (ignoring
        # table namespaces and key suffixes) over a Cartesian role search.
        by_name = defaultdict(lambda: defaultdict(list))
        for owner in repeated:
            for edge in links[owner]:
                name = tuple((stems[owner, a], b) for a, b in edge.pairs)
                by_name[name][owner].append(edge)
        bundles = []
        for group in by_name.values():
            if all(len(group[t]) == 1 for t in repeated):
                bundles.append(tuple((group[t] or links[t])[0] for t in owners))
        used = {edge for bundle in bundles for edge in bundle}
        remaining = [[edge for edge in links[t] if edge not in used] for t in owners]
        if any(remaining):
            # Matching one role by name must not hide other roles whose
            # labels differ between sources. Keep their choice joint too.
            other = [edges or links[t] for t, edges in zip(owners, remaining, strict=True)]
            if len(bundles) + prod(map(len, other)) > 16:
                continue
            bundles.extend(product(*other))
        yield table, {f"r{i}": edges for i, edges in enumerate(bundles)}


def _aligned_paths(schema, owners, allowed, tree, nkeys, tasks):
    """Make repeated roles reachable without letting one preferred join tree
    silently choose unrelated roles on different sources.
    """
    roles = {}
    if 2 <= nkeys <= 4 and len(set(owners)) == len(owners):
        for table, bundles in _role_options(schema, owners, allowed):
            key = f"role{len(roles)}"
            roles[key] = bundles
            tasks[key] = (
                f"Which set of foreign keys identifies the requested role of {table} across ALL cohorts? Use the same role for its filters and its displayed attributes.",
                {
                    code: ", ".join(
                        f"{e.left}.{a} = {e.right}.{b}" for e in edges for a, b in e.pairs
                    )
                    for code, edges in bundles.items()
                },
            )
    # Each option has the same endpoints. Build the path once, then switch
    # whole edges, including every component of composite foreign keys.
    seeds = [e for choices in roles.values() for e in choices["r0"]]
    pairs = {frozenset((e.left, e.right)) for e in seeds}
    preferred = seeds + [e for e in tree if frozenset((e.left, e.right)) not in pairs]
    paths = {t: _paths(schema, t, owners, allowed, preferred) for t in owners}
    return paths, roles


def _shared(tasks, paths, fields, nkeys, owners):
    """Bind an identical lookup expression or predicate once across cohorts.

    The independent slots remain available for local fields, or when a
    condition is explicitly different between sources.
    """
    if not 2 <= nkeys <= 4 or len(set(owners)) != len(owners):
        return {}
    common = set.intersection(*(set(p) for p in paths.values()))
    labels = {k: f.label for k, f in fields.items() if f.table in common}
    if not labels:
        return {}
    dependencies = {}
    for j in range(nkeys):
        key = f"shared{j}"
        tasks[key] = (
            f"Which single shared lookup attribute forms identity component {j + 1} of {nkeys} in EVERY cohort? Follow the requested tuple order, group labels first. Use the named attribute rather than its foreign key.",
            {"separate": "Source-specific fields or no shared lookup for this component"} | labels,
        )
        for i in range(len(owners)):
            dependencies[f"field{i}_{j}"] = (key, {"separate"})
    for k, label in labels.items():
        if f"where0_{k}" not in tasks:
            continue
        key = f"shared_where_{k}"
        tasks[key] = (
            f"Which restriction on {label} applies to every cohort, including excluded cohorts? Use separate only when the filters differ across sources.",
            {"separate": "Different restrictions per cohort"} | tasks[f"where0_{k}"][1],
        )
        for i in range(len(owners)):
            dependencies[f"where{i}_{k}"] = (key, {"separate"})
    return dependencies


def _remove_echo(stream, question):
    """Do not repeat a lookup's numeric interval on its linking identifier."""
    if re.search(r"\b(?:ids?|identifiers?|keys?|both fields)\b", question, re.IGNORECASE):
        return stream
    omit = set()
    for edge in stream.tree:
        for left, right in edge.pairs:
            fk = f"{ident(edge.left)}.{ident(left)}"
            prefix = ident(edge.right) + "."
            primary = prefix + ident(right)
            for test in stream.where:
                if not test.startswith(fk + " BETWEEN "):
                    continue
                interval = test[len(fk) :]
                if not re.fullmatch(r" BETWEEN -?\d+ AND -?\d+", interval):
                    continue
                if any(
                    other.startswith(prefix)
                    and not other.startswith(primary + " ")
                    and other.endswith(interval)
                    for other in stream.where
                ):
                    omit.add(test)
    return replace(stream, where=tuple(c for c in stream.where if c not in omit))


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Offer a distinct-key set report without requiring a join across branches."""
    if shape.get("set", "none") not in {"union", "intersect", "except"} and not _SIGNAL.search(
        question
    ):
        return
    tables = sorted({f.table for f in fields.values()})
    if not 1 <= len(tables) <= 16 or len(fields) > 65 or not 1 <= int(shape["width"]) <= 12:
        return
    width = int(shape["width"])
    allowed = {root, *tables, *(e.right for tree in trees for e in tree)}
    state = request + "\nSchema:\n" + schema.describe(allowed)
    outline, sources = _outline(tables)
    layout = best(ask(client, state, outline))
    listing = layout["mode"] == "list"
    if layout["mode"] == "skip" or (listing and width > 6):
        return
    owners = [sources[layout[c]] for c in _LETTERS if layout[c] in sources]
    if 1 < len(set(owners)) < len(owners):
        repeat = ask(
            client,
            state + "\nProvisional inputs: " + ", ".join(owners),
            {
                "repeat": (
                    "Does this question need distinct, separately filtered cohorts from the SAME table? A reference to the same source twice is insufficient.",
                    {
                        "no": "Each event source contributes once",
                        "yes": "Multiple differently filtered cohorts of one source",
                    },
                )
            },
        )
        if repeat["repeat"]["choice"] == "no":
            owners = list(dict.fromkeys(owners))
    letters = _LETTERS[: len(owners)]
    nkeys = width if listing else int(layout["keys"])
    # DISTINCT tuples and SQL set operations compare NULLs as equal. A
    # COUNT(DISTINCT scalar), by contrast, omits missing values.
    plain = _QUOTED.sub(" ", question).casefold()
    keep_nulls = layout["nulls"] == "yes"
    if (
        nkeys > 1
        and re.search(r"\b(?:distinct|unique) (?:combinations?|tuples?|pairs?|rows?)\b", plain)
        and not re.search(
            r"\b(?:nulls?|missing|known|complete|incomplete|present|nonempty|valid|provided)\b",
            plain,
        )
    ):
        keep_nulls = True
    state += "\nCohorts in mention order: " + ", ".join(
        f"{c.upper()} = {t}" for c, t in zip(letters, owners, strict=True)
    )
    tasks = {}
    paths, roles = _aligned_paths(schema, owners, allowed, trees[0] if trees else (), nkeys, tasks)
    items, text = periods(question, today), question.casefold()
    joint = composite_constraints(fields, items, text)
    for i, owner in enumerate(owners):
        cohort = f"Cohort {letters[i].upper()} ({owner})"
        available = {k: f for k, f in fields.items() if f.table in paths[owner]}
        for j in range(nkeys):
            tasks[f"field{i}_{j}"] = (
                f"{cohort}. Aligned key field {j + 1} of {nkeys}? Use requested order, with displayed group keys first for grouped counts.",
                {k: f.label for k, f in available.items()},
            )
        for k, f in available.items():
            options = dict.fromkeys([*joint.get(k, ()), *constraints(f, items, text)])
            if options:
                tasks[f"where{i}_{k}"] = (
                    f"{cohort}. Which restriction defines these records on {f.label}? Apply shared constraints too. Exclusion of whole cohorts is handled separately.",
                    {"no": "None"} | {f"v{j}": v for j, v in enumerate(list(options)[:60])},
                )
    dependencies = _shared(tasks, paths, fields, nkeys, owners)
    labels = {k: v[0] for k, v in _rules(letters).items()}
    if listing:
        tasks["match"] = ("Which membership condition selects the requested identities?", labels)
    else:
        labels.update(
            {f"k{j + 1}": f"Group label from identity field {j + 1}" for j in range(nkeys)}
        )
        for i in range(width):
            tasks[f"out{i}"] = (
                f"Output {i + 1} of {width}: which distinct membership count or group label?",
                labels,
            )
    ns = limits(question)
    tasks["limit"] = (
        "How many final rows? Ignore membership counts and filters.",
        {"no": "Unlimited"} | {k: str(v) for k, v in ns.items()},
    )
    for i in range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1):
        tasks[f"s{i}"] = (
            f"Final sort key #{i} including tie breakers?",
            {"stop": "No further key"} | _order_options(width),
        )
    votes = ask(client, state, tasks)
    columns = (Column("raw"),) * nkeys
    for chosen, changes in alternatives(votes, limit=40, dependencies=dependencies):
        for child, (parent, active) in dependencies.items():
            if chosen[parent] not in active:
                chosen[child] = chosen[parent]
        branches = tuple(
            _branch(i, t, columns, paths[t], fields, tasks, {}, chosen)
            for i, t in enumerate(owners)
        )
        if roles:
            selected = {
                (e.left, e.right): e for key, bundles in roles.items() for e in bundles[chosen[key]]
            }
            branches = tuple(
                replace(s, tree=tuple(selected.get((e.left, e.right), e) for e in s.tree))
                for s in branches
            )
        branches = tuple(_remove_echo(branch, question) for branch in branches)
        outputs = tuple(f"k{i + 1}" if listing else chosen[f"out{i}"] for i in range(width))
        yield (
            SetPlan(
                branches,
                outputs,
                chosen.get("match"),
                _sort(chosen, width),
                ns.get(chosen["limit"]),
                keep_nulls,
            ),
            {"sets": owners, "choices": changes},
        )
