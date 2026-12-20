"""Filter a report using independent existence tests at a shared entity grain."""

import re
from itertools import islice, permutations

from .algebra import Field, InvalidPlan, Plan, Test, numeric, temporal
from .branches import _paths
from .choices import alternatives, ask, best
from .literals import _QUOTED, Literal, limits
from .relations import Related
from .report import DIRECTIONS, _possible_outputs, _sort, periods
from .schema import _columns, _words

_SIGNAL = re.compile(
    r"\b(?:both|neither|without|never|none|no|but not|not in|at least one|"
    r"and also|each of|any .+ and|have .+ and|had .+ and|with .+ and (?:a|an|at least))\b",
    re.IGNORECASE,
)
_PEER = re.compile(
    r"\b(?:another|different|other|more than (?:one|1)|at least (?:two|2) distinct)\b"
)


def _keys(schema, tables, fields, *, lookup_only=False):
    """Offer whole composite identities, including keys used only for joins."""
    choices = {}
    composite = set()
    if lookup_only:
        for table in sorted(tables):
            for columns in schema.unique_keys.get(table, ()):
                if len(columns) > 1:
                    key = tuple(Field(table, c, schema.tables[table][c]) for c in columns)
                    choices[key] = None
                    composite.update(key)
    for edge in schema.edges:
        # A heuristic association between two event tables does not
        # establish a composite identity for either individual event.
        if lookup_only and not schema.is_lookup(edge):
            continue
        if not lookup_only and not {edge.left, edge.right} <= tables:
            continue
        for side in (edge, edge.reverse()):
            if side.right not in tables:
                continue
            key = tuple(Field(side.right, b, schema.tables[side.right][b]) for _, b in side.pairs)
            choices[key] = None
            if len(key) > 1:
                composite.update(key)
    for field in fields.values():
        if field not in composite:
            choices[(field,)] = None
    return {f"k{i}": key for i, key in enumerate(choices)}


def _identifiers(schema, table, text):
    """Unambiguous identifier names explicitly mentioned in the question."""
    names = {}
    words = set(_words(text))
    for col in _columns(table, schema.tables[table]):
        if not col.marker or len(col.stem) < 3:
            continue
        if not words.intersection((col.stem, col.stem + "s")):
            continue
        key = (col.stem, col.marker, col.kind)
        # Ambiguity must not be resolved by the schema's column order.
        names[key] = (
            None if key in names else Field(table, col.name, schema.tables[table][col.name])
        )
    return names


def _correlations(schema, keys, scopes, paths, slot, text):
    """Complete key equalities for one event. Keep other event sources out of the join."""
    main, source = scopes["main"], scopes[slot]
    for key in keys.values():
        table = key[0].table
        if table not in paths["main"] or table not in paths[slot]:
            continue
        if main != source and not any(
            set(cols) == {f.column for f in key}
            for index in (schema.unique_keys, schema.indexed_keys)
            for cols in index.get(table, ())
        ):
            continue
        yield tuple((f, f, "eq") for f in key)
    if main == source:
        return
    # Some identifiers name a shared population without a separate parent
    # table. Offer only explicitly named, type-matched identifiers, never
    # fragments of declared composite identities or foreign keys.
    allowed = {k[0] for k in keys.values() if len(k) == 1}
    other = _identifiers(schema, source, text)
    for name, left in _identifiers(schema, main, text).items():
        right = other.get(name)
        if left not in allowed or right not in allowed:
            continue
        if any(
            any(len(key) > 1 and f.column in key for key in schema.unique_keys.get(f.table, ()))
            or any(
                e.left == f.table and schema.is_lookup(e) and any(a == f.column for a, _ in e.pairs)
                for e in schema.edges
            )
            for f in (left, right)
        ):
            continue
        yield ((left, right, "eq"),)


def _witness_tasks(schema, scopes, paths, keys, fields, text, tasks):
    """Ask separately what ties each witness to an outer row and what must differ."""
    menus = {}
    for slot, source in scopes.items():
        if slot == "main":
            continue
        options = dict.fromkeys(_correlations(schema, keys, scopes, paths, slot, text))
        if not options or len(options) > 96:
            return
        menus[slot] = {f"join{i}": link for i, link in enumerate(options)}
        label = f"Condition #{slot[1:]} ({source})"
        tasks["link_" + slot] = (
            (
                f"{label}. Which identity must match the outer {scopes['main']} row? "
                "Match the requested group, not necessarily the individual record."
            ),
            {"skip": "No clear identity"}
            | {
                k: " AND ".join(f"{a.label} = {b.label}" for a, b, _ in link)
                for k, link in menus[slot].items()
            },
        )
        if source == scopes["main"]:
            tasks["different_" + slot] = (
                (
                    f"{label}. Does the other row explicitly need a different attribute "
                    "within the matching group? Include a different participant if required."
                ),
                {"skip": "No difference required"}
                | {k: f.label for k, f in fields.items() if f.table == source},
            )
    return menus


def _timing(scopes, fields, text, tasks):
    """A row-local time comparison can be shared or limited to one witness."""
    if not re.search(r"\b(?:before|after|earlier|later)\b", text):
        return {}
    owner = scopes["main"]
    clocks = [f for f in fields.values() if f.table == owner and temporal(f.kind)]
    if not 2 <= len(clocks) <= 7:
        return {}
    pairs = {f"pair{i}": Test(a, "gt", b) for i, (a, b) in enumerate(permutations(clocks, 2))}
    for slot, source in scopes.items():
        if source != owner:
            continue
        tasks["time_" + slot] = (
            f"Which date comparison is required on the same {source} row in {slot} only?",
            {"skip": "No comparison between fields"} | {k: t.sql() for k, t in pairs.items()},
        )
    return pairs


def _tests(field, items, text):
    for item in items:
        if item.kind == "period" and temporal(field.kind):
            ops = ("eq",)
        elif item.kind == "date" and temporal(field.kind):
            ops = ("eq", "ge", "lt", "gt", "le")
        elif (item.kind, field.kind) in {("text", "VARCHAR"), ("bool", "BOOLEAN")}:
            ops = ("eq",)
        elif item.kind == "null" and re.search(r"\b(?:missing|unknown|null|known)\b", text):
            ops = ("eq", "ne")
        elif item.kind == "number" and numeric(field.kind):
            if re.fullmatch(r"(?:19|20|21)\d\d", item.value) and "year" not in field.column.lower():
                continue
            ops = ("eq", "ge", "gt", "lt", "le")
        else:
            continue
        for op in ops:
            test = Test(field, op, item)
            try:
                yield test.sql(), test
            except InvalidPlan:
                continue


def _subtree(paths, required):
    if not required <= paths.keys():
        raise InvalidPlan("Cannot reach a required field without changing the grain")
    return tuple(dict.fromkeys(e for t in sorted(required) for e in paths[t]))


def _layout(tables, keys, trees, peer):
    sources = {f"t{i}": t for i, t in enumerate(sorted(tables))}
    events = {
        mode + key: f"{phrase} matching row in {table}"
        for key, table in sources.items()
        for mode, phrase in (("yes", "At least one"), ("no", "No"))
    }
    tasks = {}
    if not peer:
        tasks["key"] = (
            "What entity identifier must be shared between the main rows and every independent existence test? Use the shared parent identifier if available.",
            {k: ", ".join(f.label for f in key) for k, key in keys.items()},
        )
    tasks |= {
        "main": (
            "Which records are counted, summed or listed in the final report before any grouping? Exclude records that only determine eligibility.",
            sources,
        ),
        "tree": (
            "Which relationship paths connect the tables?",
            {
                str(i): ", ".join(f"{e.left}.{a}={e.right}.{b}" for e in tree for a, b in e.pairs)
                or next(iter(tables))
                for i, tree in enumerate(trees)
            },
        ),
    }
    hint = (
        " Include a different participant within the same group as a separate condition on the main table."
        if peer
        else ""
    )
    for i in range(1, 4):
        tasks[f"w{i}"] = (
            f"Independent existence condition #{i} in mention order. Select skip unless there are at least {i} independent existence tests. Which event table and polarity? Separate required categories or periods on the same table count separately. Ignore ordinary filters on the displayed records.{hint}",
            {"skip": f"No independent condition #{i}"} | events,
        )
    return tasks, sources


def _details(fields, paths, items, text, width, ns):
    tasks, tests = {}, {}
    for key, field in fields.items():
        opts = dict(islice(_tests(field, items, text), 55))
        if not opts:
            continue
        tests[key] = {f"v{i}": test for i, test in enumerate(opts.values())}
        choices = {"skip": "No restriction"} | {f"v{i}": sql for i, sql in enumerate(opts)}
        for scope, reachable in paths.items():
            if field.table not in reachable:
                continue
            prompt = (
                "Main rows only. Ignore restrictions that only determine eligibility."
                if scope == "main"
                else f"Only for existence condition #{scope[1:]}, which positive event is tested? Absence is applied separately. Include any shared restriction."
            )
            tasks[scope + "_" + key] = (f"{prompt} Restrict {field.label}?", choices)
    basis = [f for f in fields.values() if f.table in paths["main"]]
    expressions = {
        f"e{i}": e for i, e in enumerate(islice(_possible_outputs(basis, [], text), 205))
    }
    labels = {k: e.expr() for k, e in expressions.items()}
    for i in range(1, width + 1):
        tasks[f"o{i}"] = (f"Final output column #{i} of {width}, in requested order?", labels)
    tasks["limit"] = (
        "Limit on the final report?",
        {"skip": "Unlimited", "one": "One winner"} | {k: str(n) for k, n in ns.items() if n != 1},
    )
    tasks["unique"] = (
        "Eliminate duplicate rows in a detail list?",
        {"no": "Keep all records", "yes": "Return distinct rows"},
    )
    return tasks, tests, expressions


def _independent(related):
    """Keep only independent checks on each population, or reject a contradiction."""
    keep = dict.fromkeys(related)
    for broader, narrower in permutations(related, 2):
        if (
            broader.root != narrower.root
            or not set(broader.links) <= set(narrower.links)
            or not set(broader.tree) <= set(narrower.tree)
            or not set(broader.tests) <= set(narrower.tests)
        ):
            continue
        if broader.mode == "absent" and narrower.mode == "present":
            return ()
        if broader.mode == narrower.mode and broader != narrower:
            # A matching row with extra conditions implies the broader existence.
            # For an absence test the implication reverses.
            keep.pop(broader if broader.mode == "present" else narrower, None)
    return tuple(keep)


def _review_scopes(client, state, text, main, witnesses, tests, paths):
    """Check the scope of a copied filter once, after the event links are known."""
    groups = {}
    for slot, source, links, mode, checks in witnesses:
        groups.setdefault((source, links, mode), []).append((slot, checks))
    if not any(op == "ne" for _, links, _ in groups for _, _, op in links):
        return
    if sum(len(checks) for *_, checks in witnesses) + len(main) > 32:
        return
    tasks, edits = {}, {}
    for (source, links, mode), group in groups.items():
        slot = group[0][0]
        overlap = [t for t in main if any(t in checks for _, checks in group)]
        if not overlap and len(group) == 1:
            continue
        binding = ", ".join(
            f"outer {a.label} {'=' if op == 'eq' else '<>'} other {b.label}" for a, b, op in links
        )
        restrictions = " AND ".join(
            " + ".join(t.sql() for t in checks) or "any matching row" for _, checks in group
        )
        label = "Require" if mode == "present" else "Forbid"
        options = {"keep": f"Keep the proposed {label.lower()} conditions: {restrictions}"}
        options["all"] = f"{label} any match in the entire group, even outside the main filters"
        variants = {"all": [(mode, ())]}
        if (
            mode == "present"
            and any(op == "ne" for _, _, op in links)
            and re.search(r"\b(?:only|sole|alone|exclusively)\b", text)
        ):
            for test in overlap:
                if test.field.table != source:
                    continue
                key = f"only{len(variants)}"
                options[key] = (
                    f"Require another member, but forbid another member satisfying {test.sql()}"
                )
                variants[key] = [("present", ()), ("absent", (test,))]
        key = "review_" + slot
        tasks[key] = (
            f"What eligibility test applies to {source} under {binding}? Ignore conditions describing only the displayed rows. Keep the proposal if unsure.",
            options,
        )
        edits[key] = (group, variants)
    if not edits:
        return
    # A label assigned only to the other rows may describe the main
    # population instead. Offer its existing typed comparisons, not new values.
    labels = dict.fromkeys(
        t.value
        for *_, checks in witnesses
        for t in checks
        if isinstance(t.value, Literal)
        and t.value.kind == "text"
        and all(other.value != t.value for other in main)
    )
    additions = {}
    for i, value in enumerate(islice(labels, 2)):
        candidates = [
            t
            for options in tests.values()
            for t in options.values()
            if t.value == value and t.field.table in paths["main"]
        ]
        if 1 <= len(candidates) <= 24:
            name = f"include{i}"
            additions[name] = {f"c{j}": t for j, t in enumerate(candidates)}
            tasks[name] = (
                f"Does the main population itself need a restriction for {value.label}? Select its precise attribute only when explicitly requested.",
                {"skip": "No addition"} | {k: t.sql() for k, t in additions[name].items()},
            )
    state += "\nProvisional main filters: " + " AND ".join(t.sql() for t in main)
    votes = ask(client, state, tasks)
    picked = {k: v["choice"] for k, v in votes.items() if v["probabilities"][v["choice"]] >= 0.65}
    rewritten = []
    changed = {}
    for slot, source, links, mode, checks in witnesses:
        if slot in changed:
            continue
        name = "review_" + slot
        if name in edits and picked.get(name) in edits[name][1]:
            group, variants = edits[name]
            changed.update({s: picked[name] for s, _ in group})
            for how, filters in variants[picked[name]]:
                rewritten.append((slot, source, links, how, filters))
        else:
            rewritten.append((slot, source, links, mode, checks))
    if changed and len(rewritten) <= 3:
        extra = tuple(opts[picked[k]] for k, opts in additions.items() if picked.get(k) in opts)
        yield main + extra, rewritten, {"scope_review": changed}


def candidates(client, schema, root, trees, fields, request, question, shape, today):
    """Require two or three independently filtered events, including anti-joins."""
    text = question.casefold()
    plain = _QUOTED.sub(" ", text)
    peer = bool(_PEER.search(plain))
    if not trees or not fields or len(fields) > 55 or not (_SIGNAL.search(question) or peer):
        return
    width = int(shape["width"])
    if not 1 <= width <= 8:
        return
    tables = {root, *(e.right for tree in trees for e in tree)}
    keys = _keys(schema, tables, fields, lookup_only=peer)
    tasks, sources = _layout(tables, keys, trees, peer)
    state = request + "\n" + schema.describe(tables)
    layout = best(ask(client, state, tasks))
    if "skip" in (layout["w1"], layout["w2"]):
        return
    tree = tuple(trees[int(layout["tree"])])
    base = Plan(root, tree, ())
    scopes = {"main": sources[layout["main"]]}
    for slot in ("w1", "w2", "w3"):
        if layout[slot] != "skip":
            scopes[slot] = sources[layout[slot].removeprefix("yes").removeprefix("no")]
    # Every population has its own event grain. Walking into a sibling event
    # table would multiply rows or leak restrictions across existence tests.
    paths = {slot: _paths(schema, base, source) for slot, source in scopes.items()}
    if peer:
        paths = {
            slot: {
                t: path for t, path in reachable.items() if all(schema.is_lookup(e) for e in path)
            }
            for slot, reachable in paths.items()
        }
    else:
        ids = keys[layout["key"]]
        if any(ids[0].table not in reachable for reachable in paths.values()):
            return
    items = periods(question, today)
    if re.search(r"\b(?:positive|negative|zero)\b", text):
        items.append(Literal("Zero", "number", "0"))
    ns = limits(question)
    details, tests, expressions = _details(fields, paths, items, text, width, ns)
    if peer:
        menus = _witness_tasks(schema, scopes, paths, keys, fields, plain, details)
        if not menus:
            return
        timing = _timing(scopes, fields, plain, details)
    context = "\n".join(f"{k}: {tasks[k][1][layout[k]]}" for k in ("key", *scopes) if k in tasks)
    state += "\n" + context
    votes = ask(client, state, details)
    if shape.get("sorts") not in ("0", 0):
        selected = best(votes)
        ordering = {
            f"{i}{d}": f"Column {i} ({expressions[selected[f'o{i}']].expr()}) {direction}"
            for i in range(1, width + 1)
            for d, direction in DIRECTIONS.items()
        }
        votes.update(
            ask(
                client,
                state,
                {
                    f"s{i}": (
                        f"Final sort key #{i}, including tie breaks?",
                        {"stop": "No further sort"} | ordering,
                    )
                    for i in range(1, min(width, max(2, int(shape.get("sorts", 0)))) + 1)
                },
            )
        )
    for chosen, changes in alternatives(votes, limit=32):
        links = {}
        for slot in scopes:
            if slot == "main":
                continue
            if peer:
                link = menus[slot].get(chosen["link_" + slot])
                if not link:
                    break
                different = fields.get(chosen.get("different_" + slot))
                if different:
                    if any(a == different for a, _, _ in link):
                        break
                    link = (*link, (different, different, "ne"))
            else:
                link = tuple((f, f, "eq") for f in ids)
            links[slot] = link
        if len(links) != len(scopes) - 1:
            continue
        restrictions = {
            slot: tuple(
                options[chosen[slot + "_" + key]]
                for key, options in tests.items()
                if chosen.get(slot + "_" + key) in options
            )
            for slot in scopes
        }
        if peer:
            for slot in scopes:
                if comparison := timing.get(chosen.get("time_" + slot)):
                    restrictions[slot] += (comparison,)
        outputs = tuple(expressions[chosen[f"o{i}"]] for i in range(1, width + 1))
        witnesses = [
            (
                slot,
                scopes[slot],
                link,
                "present" if layout[slot].startswith("yes") else "absent",
                restrictions[slot],
            )
            for slot, link in links.items()
        ]
        proposals = []
        if peer and not changes:
            proposals.extend(
                _review_scopes(client, state, plain, restrictions["main"], witnesses, tests, paths)
            )
        proposals.append((restrictions["main"], witnesses, {}))
        for main, events, review in proposals:
            required = {a.table for link in links.values() for a, _, _ in link}
            required.update(test.field.table for test in main)
            required.update(f.table for out in outputs for f in (out.field, out.other) if f)
            outer = _subtree(paths["main"], required)
            related = []
            for slot, source, link, mode, tests_here in events:
                needed = {b.table for _, b, _ in link}
                inner = _subtree(paths[slot], needed | {t.field.table for t in tests_here})
                related.append(
                    Related(
                        source,
                        inner,
                        link,
                        tests_here,
                        mode,
                        outer_tables=(scopes["main"], *(e.right for e in outer)),
                    )
                )
            related = _independent(related)
            if not related or (len(related) < 2 and not review):
                continue
            yield (
                Plan(
                    scopes["main"],
                    outer,
                    outputs,
                    main,
                    order=_sort(chosen, width),
                    limit=ns.get(chosen["limit"], 1 if chosen["limit"] == "one" else None),
                    distinct=chosen["unique"] == "yes"
                    and not any(out.aggregate for out in outputs),
                    relations=related,
                ),
                {"cohorts": len(related), "alternatives": changes, **review},
            )
