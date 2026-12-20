"""Calendar limits for ordinal reporting periods."""

import unittest
from datetime import date

from beak.general.report import periods


class ReportPeriodBounds(unittest.TestCase):
    def test_invalid_bounds_skip_only_the_unrepresentable_range(self):
        for invalid in (
            "first quarter 0000",
            "first half of 0000",
            "fourth quarter 9999",
            "second half of 9999",
        ):
            with self.subTest(invalid=invalid):
                question = f"Compare {invalid} with the third quarter of 2024."
                items = periods(question, date(2026, 6, 1))
                ranges = {x.label: (x.start, x.end) for x in items if x.kind == "period"}
                self.assertNotIn(invalid, ranges)
                self.assertEqual(
                    ranges["third quarter of 2024"], (date(2024, 7, 1), date(2024, 10, 1))
                )

    def test_valid_edge_years_keep_exclusive_end(self):
        for label, start, end in (
            ("first quarter 0001", date.min, date(1, 4, 1)),
            ("fourth quarter 9998", date(9998, 10, 1), date(9999, 1, 1)),
            ("first half of 9999", date(9999, 1, 1), date(9999, 7, 1)),
        ):
            with self.subTest(label=label):
                item = periods(label, date(2026, 6, 1))[0]
                self.assertEqual((item.label, item.start, item.end), (label, start, end))
