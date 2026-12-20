"""Resolve conflicting entity, event and date restrictions before membership review."""

from collections import defaultdict

from .algebra import temporal
from .choices import alternatives, ask, best
from .ranges import _calendar


def _questions(scopes, restrictions, fields, tasks, chosen):
    predicates = defaultdict(dict)
    dates = defaultdict(dict)
    for scope, keys in restrictions.items():
        for key, table in keys.items():
            if chosen[key] == "no":
                continue
            sql = tasks[key][1][chosen[key]]
            field = fields[key.removeprefix(scope + "_where_")]
            predicates[table, sql][scope] = key
            if temporal(field.kind) or _calendar(field):
                dates[scope, table][key] = sql

    ownership = set()
    for (_, sql), occurrences in predicates.items():
        if "outer" not in occurrences or len(occurrences) < 2:
            continue
        ownership.update(occurrences.values())
        events = ", ".join(f"{s} ({scopes[s]})" for s in occurrences if s != "outer")
        yield (
            (
                f"Which records must satisfy {sql}? An entity attribute and the same attribute "
                "recorded for an event can legitimately differ."
            ),
            {
                "all": ("Both the entity and every listed event", ()),
                "entity": (
                    f"Only the entity ({scopes['outer']})",
                    tuple(key for s, key in occurrences.items() if s != "outer"),
                ),
                "events": (f"Only the events {events}", (occurrences["outer"],)),
            },
        )
    for (scope, table), checks in dates.items():
        # Restrict choices to a date lookup with overlapping representations.
        # Separate timestamps on the event itself can be independent conditions.
        if table == scopes[scope] or not 2 <= len(checks) <= 12:
            continue
        if (
            ownership.intersection(checks)
            or sum(temporal(fields[k.removeprefix(scope + "_where_")].kind) for k in checks) > 1
        ):
            continue
        complete = {
            key: sql
            for key, sql in checks.items()
            if " AND " in sql and ("DATE '" in sql or "BETWEEN" in sql or " = " in sql)
        }
        if not complete:
            continue
        description = " AND ".join(checks.values())
        if len(description) > 1600:
            continue
        options = {"all": ("All proposed restrictions: " + description, ())}
        for i, (target, sql) in enumerate(complete.items()):
            options[f"only{i}"] = (sql, tuple(key for key in checks if key != target))
        yield (
            (
                f"For {scope} ({scopes[scope]}), which complete restriction on {table} "
                "expresses the requested period? Keep independent conditions. Avoid adding "
                "unrequested constraints on other representations of the same date."
            ),
            options,
        )


def variants(client, state, scopes, restrictions, fields, tasks, votes):
    """Keep the original choices available. Never remove a filter from every scope."""
    first = best(votes)
    options = dict(enumerate(_questions(scopes, restrictions, fields, tasks, first)))
    if not options or len(options) > 16:
        return
    prompts = {
        f"scope{i}": (prompt, {name: label for name, (label, _) in menu.items()})
        for i, (prompt, menu) in options.items()
    }
    selected = best(ask(client, state, prompts))
    dropped = set()
    for i, (_, menu) in options.items():
        dropped.update(menu[selected[f"scope{i}"]][1])
    if not dropped:
        return
    # Reuse only unrelated edits. Each restriction was judged on its exact SQL.
    reviewed = {key for keys in restrictions.values() for key in keys}
    for picked, changes in alternatives(votes, limit=4):
        if changes.keys() & reviewed:
            continue
        yield picked | dict.fromkeys(sorted(dropped), "no"), changes | {"scope": selected}


def calendar_roles(client, state, schema, scopes, roles, links, restrictions, votes):
    """Reconsider calendar links together when every source uses the same lookup."""
    from .sets import _role_options

    sources = list(dict.fromkeys(t for k, t in scopes.items() if k != "outer"))
    if len(sources) < 2 or not roles:
        return {}
    active = [
        {t for k, t in tests.items() if votes[k]["choice"] != "no"}
        for slot, tests in restrictions.items()
        if slot != "outer"
    ]
    dates = {
        t
        for t in set.intersection(*active)
        if any(temporal(kind) for kind in schema.tables[t].values()) and t != scopes["outer"]
    }
    result = {}
    for table, options in _role_options(schema, sources, dates):
        # Do not move a predicate to another path or invent an unapproved edge.
        allowed = {
            key: bundle
            for key, bundle in options.items()
            if all(edge in links.get((edge.left, table), ()) for edge in bundle)
        }
        slots = {
            name: owner
            for (slot, (owner, target)), name in roles.items()
            if target == table and scopes[slot] == owner and slot != "outer"
        }
        if not allowed or not slots:
            continue
        labels = {
            key: ", ".join(
                f"{edge.left}.{a} = {table}.{b}" for edge in bundle for a, b in edge.pairs
            )
            for key, bundle in allowed.items()
        }
        task = (
            (
                f"Which event dates should define the reporting period on {table} across the sources? "
                "Use the shared time basis when requested. A participant's role in an event "
                "does not determine its reporting date."
            ),
            {"keep": "Use separately chosen event dates"} | labels,
        )
        pick = ask(client, state, {"calendar_links": task})["calendar_links"]["choice"]
        if pick in allowed:
            for name, owner in slots.items():
                edge = allowed[pick][sources.index(owner)]
                index = str(links[owner, table].index(edge))
                if index != votes[name]["choice"]:
                    result[name] = index
    return result
