"""A code or list member is not by itself evidence of a requested row cap."""

import unittest

from beak.general.caps import alternatives


class CapTests(unittest.TestCase):
    def test_codes_preserve_originals_and_nested_limits(self):
        body = "SELECT * FROM (SELECT 'é' AS label LIMIT 5) AS t\nORDER BY 1 ASC"
        batch = {body + "\nLIMIT 3": {"origin": "formula"}}
        for question in (
            "Show classes 3-NORTH or 8-WEST.",
            "List routes labeled Zone#3.",
            "Count events coded NET-3.",
        ):
            with self.subTest(question=question):
                self.assertEqual(
                    alternatives(question, batch), {body: {"origin": "formula", "uncapped": 3}}
                )
        self.assertEqual(batch, {body + "\nLIMIT 3": {"origin": "formula"}})

    def test_filter_list_and_substring_are_not_rankings(self):
        batch = {"SELECT 1 LIMIT 8": {}}
        for q in (
            "List bins 3, 7 and 8.",
            "Keep codes 10 or 8.",
            "The first two tag digits are 12, 08 or 21.",
        ):
            with self.subTest(question=q):
                self.assertIn("SELECT 1", alternatives(q, batch))

    def test_preserve_rankings_caps_and_unrelated_numbers(self):
        for question in (
            "Show the top results for bins 4, 7 and 8.",
            "For bins 4, 7 and 8 show the first records.",
            "Return eight names with code 8-NORTH.",
            "Show records at most 8 rows from Zone#8.",
            "Limit results for Zone#8.",
            "Show entries marked '8-NORTH'.",
            "Report bins 4 or 7.",
            "Use an 8-day period.",
            "Return records with 8,500 readings.",
            "Show values between 8 and 9.",
            "Count visits on May 8, 2021.",
        ):
            with self.subTest(question=question):
                self.assertFalse(alternatives(question, {"SELECT 1 LIMIT 8": {}}))

    def test_skip_existing_and_nonterminal_caps_and_bound_new_options(self):
        q = "Show records for bins 5, 6 or 7."
        batch = {
            "SELECT 1": {},
            "SELECT 1 LIMIT 5": {},
            "SELECT 1 LIMIT 6 OFFSET 1": {},
            "SELECT * FROM (SELECT 1 LIMIT 7) AS t": {},
            "SELECT 1 -- LIMIT 5": {},
            "SELECT 2 LIMIT 5": {},
            "SELECT 3 LIMIT 7": {},
            "SELECT 4 LIMIT 6": {},
        }
        self.assertEqual(list(alternatives(q, batch)), ["SELECT 2", "SELECT 3"])


if __name__ == "__main__":
    unittest.main()
