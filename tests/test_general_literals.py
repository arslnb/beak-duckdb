from datetime import date
from unittest import TestCase

from beak.general.literals import limits, literals, thresholds

TODAY = date(2026, 3, 15)


def values(question, kind):
    return [x.value for x in literals(question, TODAY).values() if x.kind == kind]


class LiteralTests(TestCase):
    def test_negative_numbers_can_use_the_mathematical_minus(self):
        self.assertEqual(values("Temperatures below −3.25", "number"), ["-3.25"])
        self.assertEqual(values("'−3.25'", "text"), ["−3.25"])

    def test_text_is_raw_data(self):
        raw = "O'Brien'); DROP TABLE t; --"
        question = f"""Find "{raw}" and ‘needs review’ or 'part 3'"""
        self.assertEqual(values(question, "text"), [raw, "needs review", "part 3"])
        self.assertEqual(values(question, "number"), [])

    def test_names_states_and_identifiers(self):
        question = "Show active items in New York City, US with code LC-55 or HOLD_2"
        self.assertTrue(
            {"active", "New York City", "US", "LC-55", "HOLD_2"} <= set(values(question, "text"))
        )
        self.assertEqual(limits(question), {})

    def test_punctuated_codes_never_turn_into_measures_caps_or_dates(self):
        question = "Stations Lot#003, Bus#2024 and Bay#X-92/5. Top 8."
        self.assertEqual(values(question, "number"), ["8"])
        self.assertEqual(limits(question), {"n0": 8})
        self.assertEqual(values(question, "period"), [])
        words = values(question, "text")
        self.assertTrue({"Lot#003", "Bus#2024", "Bay#X-92/5"} <= set(words))
        self.assertTrue({"Lot", "Bus", "Bay", "X-92/5"}.isdisjoint(words))
        self.assertEqual(values("Show 'Lot#003 north'", "text"), ["Lot#003 north"])

    def test_spelled_aggregate_multipliers_are_independent_of_periods(self):
        for phrase, value in (
            ("above half the average", "0.5"),
            ("below a quarter of the sum", "0.25"),
            ("exceeds twice the median", "2"),
            ("is double the maximum", "2"),
        ):
            with self.subTest(phrase=phrase):
                self.assertEqual(values(phrase, "number"), [value])
        q = "First half and last quarter. Label contains 'half the total'."
        self.assertFalse(values(q, "number"))

    def test_display_limit_is_independent_of_divisor(self):
        self.assertEqual(limits("Divide the total by six days."), {})
        self.assertEqual(limits("Total divided by 13. Show top 4."), {"n0": 4})
        self.assertEqual(limits("Top ten by sum(x) / 10."), {"n0": 10})

    def test_numbers_are_exact_and_deduplicated(self):
        question = "-$1,248.50, +.50, 50%, 0.1234567890123456789%, twenty-one percent and zero"
        self.assertEqual(
            values(question, "number"),
            ["-1248.5", "0.5", "0.001234567890123456789", "0.21", "0"],
        )

    def test_implied_values(self):
        self.assertEqual(values("Is it enabled?", "bool"), ["true", "false"])
        self.assertEqual(values("Which names are missing?", "null"), ["null"])

    def test_multiple_periods_and_explicit_days(self):
        question = "From March 1 until March 8 2024 compared with the last 7 days"
        periods = [x for x in literals(question, TODAY).values() if x.kind == "period"]
        self.assertEqual(
            [(x.start, x.end) for x in periods],
            [(date(2024, 3, 1), date(2024, 3, 8)), (date(2026, 3, 9), date(2026, 3, 16))],
        )
        self.assertEqual(values(question, "date"), ["2024-03-01", "2024-03-08"])

    def test_open_boundary_keeps_the_written_date(self):
        question = "after 2024-02-29"
        period = next(x for x in literals(question, TODAY).values() if x.kind == "period")
        self.assertEqual((period.start, period.end), (date(2024, 3, 1), None))
        self.assertEqual(values(question, "date"), ["2024-02-29"])
        self.assertEqual(values(question, "number"), [])

    def test_invalid_date_does_not_discard_other_choices(self):
        self.assertEqual(values("2025-02-29 and yesterday", "date"), ["2026-03-14"])

    def test_typed_comparisons_preserve_thresholds_that_look_like_years(self):
        for q, wanted in [
            ("Weight below 1997 during 2034", [("lt", "1997")]),
            ("Yield exceeding 43% and no more than 45%", [("gt", "0.43"), ("le", "0.45")]),
            ("At least $1,250 per unit", [("ge", "1250")]),
            ("Value >= -23", [("ge", "-23")]),
            ("Cover 2 months and leftover 5", []),
            ("Over 10 days after 2022-03-04", []),
            ('Names like "below 23" or "over 17"', []),
        ]:
            self.assertEqual([(op, v.value) for op, v in thresholds(q)], wanted, q)

    def test_limit_candidates(self):
        question = (
            "top-5 or limit twenty one, 5, 1,000,000, 1000001, 3.2, -8, 0, 100%, "
            "last 30 days, 2023-12-11"
        )
        self.assertEqual(limits(question), {"n0": 5, "n1": 21, "n2": 1_000_000})

    def test_stable_bounded_choices(self):
        question = " ".join(f"word{i}" for i in range(100)) + ' "important phrase"'
        choices = literals(question, TODAY)
        self.assertEqual(list(choices), [f"l{i}" for i in range(55)])
        self.assertEqual(choices["l0"].value, "important phrase")
        self.assertEqual(choices, literals(question, TODAY))
