"""Small choice batches and a bounded search over likely alternative bindings."""

import heapq
import json
import math

from beak.jev import JevError


def count(n, minimum=0):
    return {str(i): str(i) for i in range(minimum, n + 1)}


def ask(client, state, tasks):
    """Send independent decisions with shared context, splitting large batches."""
    result = {}

    def submit(batch):
        if not batch:
            return
        try:
            result.update(client.decide(state, batch))
        except JevError as err:
            if len(batch) < 2 or "HTTP 413" not in str(err):
                raise
            keys = list(batch)
            mid = len(keys) // 2
            submit({k: batch[k] for k in keys[:mid]})
            submit({k: batch[k] for k in keys[mid:]})

    batch = {}
    size = 0
    for name, task in tasks.items():
        opts = task[1]
        if len(opts) == 1:
            key = next(iter(opts))
            result[name] = {"choice": key, "probabilities": {key: 1.0}, "confidence": 1.0}
            continue
        length = len(json.dumps(task))
        if size + length > 26000 or len(batch) >= 75:
            submit(batch)
            batch = {}
            size = 0
        size += length
        batch[name] = task
    submit(batch)
    return result


def best(votes):
    return {k: v["choice"] for k, v in votes.items()}


def alternatives(votes, limit=48, *, dependencies=None):
    """Best-first choices, expanding conditional slots only on applicable paths.

    A dependency maps a slot to (controlling slot, set of active choices).
    Controllers are decided first so switching a choice can reactivate a slot.
    """
    dependencies = dependencies or {}
    base = best(votes)
    options = []
    for name in sorted(votes, key=dependencies.__contains__):
        v = votes[name]
        probs = v["probabilities"]
        first = probs[v["choice"]]
        for key, p in sorted(probs.items(), key=lambda kv: -kv[1])[:3]:
            if key != v["choice"] and p >= 0.012:
                options.append((math.log(first / p), name, key))
    queue = [(0, ())]
    for _ in range(limit):
        if not queue:
            return
        cost, path = heapq.heappop(queue)
        changes = {options[i][1]: options[i][2] for i in path}
        chosen = base | changes
        yield chosen, changes
        if len(path) >= 3:
            continue
        for i in range(path[-1] + 1 if path else 0, len(options)):
            penalty, name, _ = options[i]
            if name in changes:
                continue
            if name in dependencies:
                controller, active = dependencies[name]
                if chosen[controller] not in active:
                    continue
            heapq.heappush(queue, (cost + penalty, path + (i,)))


OPS = {
    "raw": "Value, label, date or grouping key",
    "count": "Count rows or non-null values",
    "unique": "COUNT DISTINCT",
    "sum": "Sum or total",
    "avg": "Average or mean",
    "min": "Minimum or earliest",
    "max": "Maximum or latest",
    "median": "Median",
    "stddev_samp": "Sample standard deviation",
    "stddev_pop": "Population standard deviation",
}
CALC = {
    "plain": "Single field or COUNT(*), no formula",
    "add": "A + B",
    "sub": "A minus B",
    "mul": "A times B",
    "div": "A divided by B per row",
    "ratio": "sum(A) / sum(B)",
    "markup": "A times (1 + rate B)",
    "discount": "A times (1 - rate B)",
    "days": "Days from B until A",
}
TIME = {
    "plain": "Use original value",
    **{u: f"Start of {u}, date_trunc" for u in ("year", "quarter", "month", "week", "day")},
    **{u + "_num": f"Extract {u} number" for u in ("year", "quarter", "month", "day")},
}
COMPARE = {
    "eq": "Equal, in date interval or IS NULL",
    "ne": "Different or IS NOT NULL",
    "gt": "Strictly greater",
    "ge": "Greater or equal",
    "lt": "Strictly less",
    "le": "Less or equal",
}
WINDOW = {
    "none": "No analytic window. Includes simple aggregation, HAVING, sorting and global top N.",
    "above": "Only rows or groups above their population or partition mean",
    "below": "Only rows or groups below their population or partition mean",
    "top": "Select the top or bottom N rows WITHIN each partition",
    "running": "Running total",
    "lag": "Previous value",
    "lead": "Next value",
    "delta": "Change from previous",
    "share": "Fraction of total",
    "percent": "Percentage of total (0-100)",
    "rank": "Output rank with gaps",
    "dense_rank": "Output rank without gaps",
    "row_number": "Output ordinal row number",
}
JOIN = {
    "inner": "Matching records only (usual)",
    "left": "Keep unmatched rows, including zero counts",
    "anti": "Only entities with NO matching record in another table",
}
SETS = {
    "none": "One query including ordinary lists of filter values",
    "intersect": "Entities in both filtered cohorts",
    "except": "Entities in one cohort but absent from another",
    "union": "Distinct union of two result sets",
    "union_all": "Concatenate two results including duplicates",
}


def _small_assignment(names, options):
    """Keep the original bit-mask search and its tie order for up to eight slots."""
    paths = {0: (0.0, {})}
    for value, choices in options.items():
        for mask, (score, solution) in list(paths.items()):
            for i, logp in choices:
                bit = 1 << i
                if mask & bit:
                    continue
                nxt = mask | bit
                if nxt not in paths or score + logp > paths[nxt][0]:
                    paths[nxt] = score + logp, solution | {names[i]: value}
    full = (1 << len(names)) - 1
    return paths[full][1] if full in paths else None


def _wide_assignment(names, options):
    """Rectangular Hungarian assignment, minimizing negative log probability."""
    costs = [{} for _ in names]
    for value, choices in options.items():
        for i, logp in choices:
            costs[i][value] = -logp

    # Start an alternating tree at each new slot. Missing edges never enter
    # the frontier, so even a very unlikely vote beats an unsupported one.
    root = object()
    owner = {}
    row_price = [0.0] * len(names)
    column_price = dict.fromkeys(options, 0.0)
    column_price[root] = 0.0
    for slot in range(len(names)):
        owner[root] = slot
        column = root
        tree, slack, parent = set(), {}, {}
        while column in owner:
            tree.add(column)
            i = owner[column]
            for value, cost in costs[i].items():
                if value in tree:
                    continue
                reduced = cost - row_price[i] - column_price[value]
                if reduced < slack.get(value, math.inf):
                    slack[value] = reduced
                    parent[value] = column
            if not slack:
                return None
            # Adjust prices until the cheapest edge leaving the tree is tight.
            column = min(slack, key=slack.get)
            delta = slack.pop(column)
            for value in tree:
                row_price[owner[value]] += delta
                column_price[value] -= delta
            for value in slack:
                slack[value] -= delta

        # Flip the path from the free column back to the new slot.
        while column is not root:
            previous = parent[column]
            owner[column] = owner[previous]
            column = previous
    del owner[root]
    return {names[i]: value for value, i in owner.items()}


def distinct_slots(votes, names):
    """Maximize joint support for a set of nonrepeatable roles.

    Consider at most K choices per slot. With K slots an assignment below
    that rank can always be replaced by an unused choice with equal or higher
    support.
    """
    names = tuple(names)
    n = len(names)
    if not 2 <= n <= 32 or len({votes[k]["choice"] for k in names}) == n:
        return votes
    options = {}
    for i, key in enumerate(names):
        top = sorted(votes[key]["probabilities"].items(), key=lambda pair: -pair[1])[:n]
        for value, p in top:
            if p > 0:
                options.setdefault(value, []).append((i, math.log(p)))
    if len(options) < n:
        return votes
    assign = _small_assignment if n <= 8 else _wide_assignment
    picked = assign(names, options)
    if picked is None:
        return votes
    # Exclude occupied options from the local search only. Leave provider
    # responses intact for logging and replay.
    result = votes.copy()
    reserved = set(picked.values())
    for key, winner in picked.items():
        weights = {
            option: p
            for option, p in votes[key]["probabilities"].items()
            if option == winner or option not in reserved
        }
        total = sum(weights.values())
        result[key] = {
            "choice": winner,
            "probabilities": {k: p / total for k, p in weights.items()},
        }
    return result
