"""Independent votes for mutually exclusive report positions."""

import unittest
from copy import deepcopy
from itertools import permutations
from math import prod
from random import Random

from beak.general.choices import alternatives, best, distinct_slots


def votes(*rows):
    return {
        i: {"choice": max(weights, key=weights.get), "probabilities": weights}
        for i, weights in enumerate(rows)
    }


class AssignmentTests(unittest.TestCase):
    def test_joint_assignment_can_overturn_first_vote(self):
        original = votes({"x": 0.91, "y": 0.09}, {"x": 0.98, "y": 0.02})
        result = distinct_slots(original, (0, 1))
        self.assertEqual(best(result), {0: "y", 1: "x"})
        self.assertEqual(best(original), {0: "x", 1: "x"})
        self.assertEqual(len(list(alternatives(result))), 1)

    def test_assignment_agrees_with_exhaustive_search(self):
        grid = [[0.60, 0.21, 0.17, 0.02], [0.80, 0.10, 0.06, 0.04], [0.02, 0.60, 0.34, 0.04]]
        original = votes(*(dict(enumerate(row)) for row in grid))
        result = best(distinct_slots(original, range(3)))
        expected = max(
            permutations(range(4), 3),
            key=lambda cols: prod(grid[i][col] for i, col in enumerate(cols)),
        )
        self.assertEqual(tuple(result.values()), expected)

    def test_no_evidence_and_unrelated_votes_are_unchanged(self):
        original = votes({"x": 1, "y": 0}, {"x": 1}, {"other": 1})
        self.assertIs(distinct_slots(original, (0, 1)), original)
        self.assertIs(distinct_slots(original, (0, 2)), original)

    def test_small_ties_keep_menu_order(self):
        menu = dict.fromkeys(reversed(range(8)), 1 / 8)
        original = votes(*[menu] * 8)
        result = best(distinct_slots(original, range(8)))
        self.assertEqual(list(result.values()), list(menu))

    def test_wide_solver_agrees_with_exhaustive_rectangular_search(self):
        def support(rows, assignment):
            return prod(row.get(col, 0) for row, col in zip(rows, assignment))

        rng = Random(215)
        for n in range(2, 6):
            for _ in range(10):
                columns = range(n + 2)
                rows = []
                for _ in range(n):
                    weights = {j: rng.randrange(8) for j in columns if rng.random() < 0.8}
                    weights[0] = 8  # Force a collision.
                    rows.append({k: p / sum(weights.values()) for k, p in weights.items()})
                # Independent dummy slots trigger the wide solver without increasing
                # the size of the exhaustive search.
                padded = votes(*rows, *({("fixed", i): 1} for i in range(9 - n)))
                result = distinct_slots(padded, iter(padded))

                expected = max(support(rows, item) for item in permutations(columns, n))
                if expected == 0:
                    self.assertIs(result, padded)
                else:
                    selected = list(best(result).values())
                    self.assertEqual(len(set(selected)), 9)
                    self.assertAlmostEqual(support(rows, selected), expected)

    def test_all_32_slots_can_be_reassigned_along_one_path(self):
        original = votes(*({i: 0.55, i + 1: 0.45} for i in range(31)), {0: 1}, {"other": 1})
        saved = deepcopy(original)
        result = distinct_slots(original, range(32))
        self.assertEqual(list(best(result).values()), [*range(1, 32), 0, "other"])
        self.assertEqual(original, saved)
        self.assertIs(result[32], original[32])
        self.assertTrue(all(sum(v["probabilities"].values()) == 1 for v in result.values()))
        self.assertIs(distinct_slots(original, range(33)), original)

    def test_enough_columns_but_no_positive_matching(self):
        extra = [{i: 0.6, i + 1: 0.4} for i in range(1, 8)]
        original = votes({0: 1, 8: 0}, {0: 1}, *extra)
        self.assertIs(distinct_slots(original, original), original)

    def test_never_round_rare_supported_votes_down_to_zero(self):
        original = votes(*({"common": 1, i: 1e-250} for i in range(8)), {"common": 1})
        result = distinct_slots(original, original)
        self.assertEqual(list(best(result).values()), [*range(8), "common"])
