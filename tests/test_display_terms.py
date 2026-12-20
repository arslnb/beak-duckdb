"""Output anchors are optional and independent of the schema or dataset."""

import unittest

from beak.general.display_terms import extract


class DisplayTermsTest(unittest.TestCase):
    def test_explicit_final_list_does_not_include_inner_grain_or_sort_keys(self):
        question = (
            "Group runs by chamber, batch and technician. Keep groups above the lab mean. "
            "Show only technician ID, first name, last name, and total rainfall, "
            "sorted by total rainfall then batch."
        )
        terms = ("technician ID", "first name", "last name", "total rainfall")
        self.assertEqual(extract(question), terms)
        self.assertEqual(extract(question.lower(), 4), tuple(t.lower() for t in terms))
        self.assertFalse(extract(question, 3))
        self.assertFalse(extract(question, 5))

    def test_conjunctions_and_followed_by(self):
        self.assertEqual(
            extract(
                "For eligible groups, return zone followed by mean duration and maximum duration."
            ),
            ("zone", "mean duration", "maximum duration"),
        )
        self.assertEqual(
            extract("Give the following columns in order: Run ID, site, then operator."),
            ("Run ID", "site", "operator"),
        )
        self.assertEqual(
            extract("List origin and destination in that order."), ("origin", "destination")
        )
        self.assertEqual(
            extract("Ignore the note 'show x and y'. Display x_name and y_name."),
            ("x_name", "y_name"),
        )

    def test_unconfirmed_width_requires_independent_labels(self):
        self.assertEqual(extract("Display sum of flow and pressure."), ())
        self.assertEqual(extract("Display average flow and station name."), ())
        self.assertEqual(
            extract("Display average flow and station name.", 2), ("average flow", "station name")
        )
        self.assertEqual(
            extract("Show average mass and maximum mass."), ("average mass", "maximum mass")
        )

    def test_do_not_count_inputs_predicates_hidden_keys_or_unresolved_lists(self):
        for question in (
            "Give the difference between inflow and outflow.",
            "Show flow / pressure and sum of mass.",
            "Return crew and hours for 2024 only.",
            "Return speed before and after calibration.",
            "Show January and February temperature.",
            "Show codes and scores above fifty.",
            "Show sum of flow and pressure.",
            "Show crew and hours where team = 'A'.",
            "Display these fields and the total.",
            "Show name and label (group by the hidden key).",
            "Give first and last names.",
            "Show name and name.",
            "Show x and y. Display a and b.",
            "Group by section and class, sorted by position.",
            "Do not show class and date.",
            "Display 'A and B', hours and speed.",
        ):
            with self.subTest(question=question):
                self.assertEqual(extract(question), ())
                self.assertEqual(extract(question, 2), ())
