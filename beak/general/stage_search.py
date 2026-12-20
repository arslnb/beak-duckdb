"""Alternate intermediate decisions after a complete program fails verification."""

import json
from dataclasses import dataclass
from itertools import islice

from .choices import ask, best


@dataclass(frozen=True)
class Turn:
    block: int
    phase: str
    slot: str
    choice: str
    prompt: str
    before: str
    after: str
    weight: float

    @property
    def label(self):
        stage = f"Step {self.block}" if self.block else "Plan"
        return f"{stage}, {self.prompt[:150]} Change {self.before[:150]} to {self.after[:150]}"


class Route:
    """Retain nearby branches of the grammar, never rows or reference results."""

    def __init__(self, client):
        self.client = client
        self.seen = {}
        self.turns = []
        self.edit = None

    def decide(self, state, tasks):
        # Scope to one report. Both menu and its order must match exactly.
        stamp = json.dumps((state, tasks), ensure_ascii=False)
        if stamp not in self.seen:
            self.seen[stamp] = self.client.decide(state, tasks)
        return self.seen[stamp]

    def select(self, votes, tasks, block, phase):
        selected = best(votes)
        if self.edit:
            turn = self.edit
            if (
                (block, phase) == (turn.block, turn.phase)
                and turn.slot in votes
                and turn.choice in votes[turn.slot]["probabilities"]
            ):
                selected[turn.slot] = turn.choice
            return selected
        for slot, vote in votes.items():
            key = selected[slot]
            options = vote["probabilities"]
            if phase == "outline" and slot != "depth" and int(slot[-1]) >= int(selected["depth"]):
                continue
            prompt, labels = tasks[slot]
            for alt, p in islice(sorted(options.items(), key=lambda x: -x[1]), 3):
                if (
                    alt == key
                    or p < 0.035
                    or (phase == "outline" and slot == "depth" and alt == "0")
                ):
                    continue
                self.turns.append(
                    Turn(
                        block,
                        phase,
                        slot,
                        alt,
                        prompt,
                        labels[key],
                        labels[alt],
                        p / max(options[key], 1e-9),
                    )
                )
        return selected

    def shortlist(self):
        # Give uncertain structural choices a voice even when many filter
        # decisions or several possible join paths carry similar support.
        buckets = {}
        for t in sorted(self.turns, key=lambda t: -t.weight):
            family = "test" if t.slot.startswith("test") else t.phase
            bucket = buckets.setdefault((t.block, family), [])
            if len(bucket) < 4:
                bucket.append(t)
        return [group[i] for i in range(4) for group in buckets.values() if i < len(group)][:24]

    def explore(self, state, rejected):
        offered = self.shortlist()
        if not offered:
            return
        menu = {f"r{i}": t for i, t in enumerate(offered)}
        labels = {"skip": "No useful change"} | {k: t.label for k, t in menu.items()}
        state += "\nRevise the plan upstream. Later stages will be recomputed after the change."
        if rejected:
            state += "\nRejected program:\n" + rejected[:5500]
        prompt = "Which change to an earlier decision would most improve the query? Check the grouping, required sources, calculations and scope of restrictions."
        answer = ask(self, state, {"fork": (prompt, labels)})["fork"]
        choice = answer["choice"]
        if choice in menu:
            self.edit = menu[choice]
            yield self.edit


def select(client, votes, tasks, block, phase):
    if not isinstance(client, Route):
        return best(votes)
    return client.select(votes, tasks, block, phase)
