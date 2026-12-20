import unittest
from datetime import date

from beak.periods import extract_period, period_questions, period_result


class PeriodTests(unittest.TestCase):
    today = date(2026, 2, 15)

    def test_calendar_periods(self):
        for phrase, start, end in (
            ("from March to May of 2025", "2025-03-01", "2025-06-01"),
            ("between Nov 2025 and Feb 2026", "2025-11-01", "2026-03-01"),
            ("from July 1, 2025, to June 30, 2026", "2025-07-01", "2026-07-01"),
            ("2025-01-01 through 2025-12-31", "2025-01-01", "2026-01-01"),
            ("on 2024-02-29", "2024-02-29", "2024-03-01"),
            ("June", "2026-06-01", "2026-07-01"),
            ("Q4 2025", "2025-10-01", "2026-01-01"),
            ("in 2025", "2025-01-01", "2026-01-01"),
        ):
            with self.subTest(phrase=phrase):
                self.assertEqual(
                    extract_period(phrase, self.today),
                    (date.fromisoformat(start), date.fromisoformat(end), " " * len(phrase)),
                )

    def test_relative_periods(self):
        for phrase, start, end in (
            ("last 95 days", "2025-11-13", "2026-02-16"),
            ("over the last 3 months", "2025-11-01", "2026-02-01"),
            ("last month", "2026-01-01", "2026-02-01"),
            ("this month", "2026-02-01", "2026-02-16"),
            ("last quarter", "2025-10-01", "2026-01-01"),
            ("THIS QUARTER", "2026-01-01", "2026-02-16"),
            ("last year", "2025-01-01", "2026-01-01"),
            ("this year", "2026-01-01", "2026-02-16"),
            ("YTD", "2026-01-01", "2026-02-16"),
            ("year to date", "2026-01-01", "2026-02-16"),
        ):
            with self.subTest(phrase=phrase):
                self.assertEqual(
                    extract_period(phrase, self.today),
                    (date.fromisoformat(start), date.fromisoformat(end), " " * len(phrase)),
                )

    def test_preserve_other_text(self):
        prefix = "Top 10 sensors by İstanbul sales "
        period = "for March 2025"
        suffix = " above $150."
        _, _, rest = extract_period(prefix + period + suffix, self.today)
        self.assertEqual(rest, prefix + " " * len(period) + suffix)
        for text in ("May I see the top 2025 sensors?", "Sales over $2025", "expenses by month"):
            self.assertEqual(extract_period(text, self.today), (None, None, text))

    def test_reject_invalid_periods(self):
        for text in (
            "last 0 days",
            "last -2 months",
            "last 999999999999 years",
            "last month and last year",
            "May to March 2025",
            "Q5 2025",
            "2025-02-29",
            "between May and July and last year",
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                extract_period(text, self.today)

    def test_period_decisions_preserve_literal_calendar_and_scores(self):
        text = "📊 Sales between February 29, 2024 and March 1, 2024"
        batch = period_questions(text, self.today)
        self.assertEqual(set(batch), {"period"})
        self.assertIn("calendar", batch["period"][1])
        scores = {"calendar": 0.2, "none": 0.8}
        answers = {"period": {"choice": "none", "probabilities": scores}}
        start, end, steps = period_result(text, self.today, answers, {})
        self.assertEqual((start, end), (date(2024, 2, 29), date(2024, 3, 2)))
        period, left, right = steps
        self.assertEqual(period["source"], "rule")
        self.assertEqual(period["scores"], scores)
        self.assertEqual(period["selected"], "calendar")
        for step, literal in [(left, "February 29, 2024"), (right, "March 1, 2024")]:
            i, j = step["spans"][0]
            self.assertEqual(text[i:j], literal)
            self.assertTrue(step["editable"])
            self.assertEqual(step["kind"], "date")
            self.assertEqual(step["status"], "selected")
        self.assertEqual(right["selected"], "2024-03-01")
        self.assertEqual(
            period_result(text, self.today, answers, {"period": "none"})[:2], (None, None)
        )

    def test_edit_relative_dates_using_the_original_answers(self):
        text = "Top 5 sensors by usage for the last three months"
        batch = period_questions(text, self.today)
        self.assertEqual(set(batch), {"period", "unit", "count"})
        self.assertEqual(set(batch["count"][1]), {"1", "3"})
        answers = {
            k: {"choice": v}
            for k, v in {"period": "previous", "unit": "month", "count": "3"}.items()
        }
        start, end, steps = period_result(text, self.today, answers, {})
        self.assertEqual((start, end), extract_period(text, self.today)[:2])
        self.assertEqual(start, date(2025, 11, 1))
        self.assertEqual(steps[0]["source"], "jev")
        self.assertEqual(steps[2]["kind"], "number")
        i, j = steps[2]["spans"][0]
        self.assertEqual(text[i:j], "three")
        start, end, steps = period_result(
            text, self.today, answers, {"unit": "quarter", "count": "2"}
        )
        self.assertEqual((start, end), (date(2025, 7, 1), date(2026, 1, 1)))
        self.assertEqual(
            [step["source"] for step in steps], ["jev", "user", "user", "rule", "rule"]
        )
        self.assertEqual(answers["count"]["choice"], "3")

    def test_grouping_is_independent_and_bounds_are_inclusive_in_ui(self):
        text = "Usage by month"
        answers = {"period": {"choice": "current"}}
        start, end, steps = period_result(text, self.today, answers, {})
        self.assertEqual((start, end), (None, None))
        self.assertEqual([s["key"] for s in steps], ["period", "start", "end"])
        self.assertIsNone(steps[-1]["selected"])
        self.assertEqual(steps[-1]["spans"], [])
        start, end, steps = period_result(
            text, self.today, answers, {"start": "", "end": "2024-02-29"}
        )
        self.assertEqual((start, end), (None, date(2024, 3, 1)))
        self.assertEqual(steps[-1]["source"], "user")
        self.assertEqual(steps[-1]["selected"], "2024-02-29")
        self.assertEqual(
            period_result("Sales in 2025", self.today, {}, {"end": ""})[:2],
            (date(2025, 1, 1), None),
        )

    def test_rolling_day_boundaries(self):
        text = "Sales over the last seven days ending yesterday"
        self.assertEqual(set(period_questions(text, self.today)), {"period", "count", "boundary"})
        start, end, steps = period_result(text, self.today, {}, {})
        self.assertEqual((start, end), extract_period(text, self.today)[:2])
        self.assertEqual((start, end), (date(2026, 2, 8), self.today))
        self.assertEqual(steps[2]["selected"], "yesterday")
        self.assertEqual(
            period_result(text, self.today, {}, {"count": "3", "boundary": "today"})[:2],
            (date(2026, 2, 13), date(2026, 2, 16)),
        )

    def test_latest_with_two_interpretations_respects_model_then_user(self):
        text = "Latest quarter usage"
        answers = {"period": {"choice": "current"}}
        self.assertEqual(
            period_result(text, self.today, answers, {})[:2], (date(2026, 1, 1), date(2026, 2, 16))
        )
        self.assertEqual(
            period_result(text, self.today, answers, {"period": "previous"})[:2],
            (date(2025, 10, 1), date(2026, 1, 1)),
        )

    def test_invalid_edits_cannot_enter_the_plan(self):
        for edit in [
            {"period": "custom SQL"},
            {"period": "calendar"},
            {"unit": "unknown"},
            {"count": "0"},
            {"count": "-1"},
            {"count": True},
            {"count": "1;DROP TABLE usage"},
            {"count": "99999999999"},
            {"start": "2025-02-29"},
            {"end": "2026-02-30"},
            {"start": "2024-07-02", "end": "2024-07-01"},
            {"start": "20250101"},
            {"end": "9999-12-31"},
            {"period": "rolling", "boundary": "tomorrow"},
        ]:
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                period_result("Usage last month", self.today, {}, edit)

    def test_named_bounds_and_open_intervals(self):
        for phrase, start, end in [
            ("from May 1 2025 through May 15 2025", "2025-05-01", "2025-05-16"),
            ("from May 1, 2025 until May 15, 2025", "2025-05-01", "2025-05-15"),
            ("after May 1 and before May 15 2025", "2025-05-02", "2025-05-15"),
            ("since May 15 2025", "2025-05-15", None),
            ("after May 15 2025", "2025-05-16", None),
            ("before May 15 2025", None, "2025-05-15"),
            ("until May 15 2025", None, "2025-05-15"),
            ("on or before 2024-02-29", None, "2024-03-01"),
            ("on or after 2024-02-29", "2024-02-29", None),
            ("through the day before June 2 2025", None, "2025-06-02"),
            ("from May 31 through the day before June 2 2025", "2025-05-31", "2025-06-02"),
            ("before Q2 2025", None, "2025-04-01"),
            ("after Q4 2024", "2025-01-01", None),
            ("through 2024", None, "2025-01-01"),
        ]:
            with self.subTest(phrase=phrase):
                text = "Total usage " + phrase
                # The finance preflight masks dates before matching filters and rankings.
                self.assertEqual(extract_period(text, self.today)[2].strip(), "Total usage")
                left, right, steps = period_result(text, self.today, {}, {})
                self.assertEqual(left, date.fromisoformat(start) if start else None)
                self.assertEqual(right, date.fromisoformat(end) if end else None)
                keys = {s["key"] for s in steps}
                self.assertEqual("start_inclusion" in keys, start is not None)
                self.assertEqual("end_inclusion" in keys, end is not None)
                self.assertTrue(all(s["editable"] for s in steps))

    def test_bounded_day_choices_preserve_literals_and_local_edits(self):
        text = "Top 5 sensors from May 1 2025 through May 15 2025"
        batch = period_questions(text, self.today)
        for side in ("start", "end"):
            self.assertEqual(set(batch[side + "_day"][1]), {"1", "15"})
            self.assertEqual(set(batch[side + "_inclusion"][1]), {"inclusive", "exclusive"})
        answers = {
            "start_day": {"choice": "15", "probabilities": {"1": 0.1, "15": 0.9}},
            "end_day": {"choice": "15", "probabilities": {"1": 0.1, "15": 0.9}},
            "start_inclusion": {"choice": "exclusive"},
            "end_inclusion": {"choice": "inclusive"},
        }
        left, right, steps = period_result(text, self.today, answers, {})
        self.assertEqual((left, right), (date(2025, 5, 1), date(2025, 5, 16)))
        trace = {step["key"]: step for step in steps}
        self.assertEqual(trace["start_day"]["source"], "rule")
        self.assertEqual(trace["end_day"]["source"], "jev")
        self.assertEqual(trace["start_day"]["scores"], answers["start_day"]["probabilities"])
        i, j = trace["end_inclusion"]["spans"][0]
        self.assertEqual(text[i:j], "through")
        changes = {
            "start_day": "2",
            "end_day": "19",
            "start_inclusion": "exclusive",
            "end_inclusion": "exclusive",
        }
        left, right, steps = period_result(text, self.today, answers, changes)
        self.assertEqual((left, right), (date(2025, 5, 3), date(2025, 5, 19)))
        self.assertEqual(steps[-1]["selected"], "2025-05-18")
        self.assertTrue(all(s["source"] == "user" for s in steps if s["key"] in changes))
        self.assertEqual(
            period_result(text, self.today, answers, changes | {"end": "2025-05-09"})[1],
            date(2025, 5, 10),
        )

    def test_unclear_or_invalid_calendar_boundaries(self):
        text = "Usage up to May 15, 2025"
        for answer in [{}, {"choice": "inclusive", "confidence": 0.5}]:
            with self.assertRaises(ValueError):
                period_result(text, self.today, {"end_inclusion": answer}, {})
        for mode, day in [("inclusive", 16), ("exclusive", 15)]:
            answers = {"end_inclusion": {"choice": mode, "confidence": 0.91}}
            self.assertEqual(period_result(text, self.today, answers, {})[1], date(2025, 5, day))
            self.assertEqual(
                period_result(text, self.today, {}, {"end_inclusion": mode})[1], date(2025, 5, day)
            )
        for phrase in [
            "before after May 1 2025",
            "from May 1 2025 through",
            "before May 1 2025 through May 3 2025",
            "after May 1 2025 and before May 2 2025",
            "from May 1 2025 until May 1 2025",
            "since June 3 2024 or before May 1 2024",
        ]:
            with self.subTest(phrase=phrase), self.assertRaises(ValueError):
                period_result(phrase, self.today, {}, {})
        for change in [
            {"start_day": "0"},
            {"end_day": "31"},
            {"end_inclusion": "until"},
            {"start_inclusion": True},
        ]:
            with self.subTest(edit=change), self.assertRaises(ValueError):
                period_result("from February 1 through February 28 2025", self.today, {}, change)
