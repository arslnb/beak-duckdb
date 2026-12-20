"""Synthetic metadata only. No records or provider are needed for lookup planning."""

import unittest
from copy import deepcopy
from datetime import date

import duckdb

from beak.general.calendar_keys import enrich
from beak.general.schema import Edge, Schema


class Decide:
    def __init__(self, choice="t0"):
        self.choice = choice
        self.calls = []

    def decide(self, state, tasks):
        self.calls.append((state, tasks))
        return {"calendar": {"choice": self.choice}}


class CalendarLookupTest(unittest.TestCase):
    def setUp(self):
        with duckdb.connect() as con:
            con.execute("""
                CREATE TABLE cycle(id INT PRIMARY KEY, instant DATE, year_num INT, month_num INT);
                CREATE TABLE rigs(id INT PRIMARY KEY, inspected_at TIMESTAMP);
                CREATE TABLE sweeps(cycle_id INT REFERENCES cycle(id), rig INT REFERENCES rigs(id),
                                   amplitude DOUBLE, mode VARCHAR);
                CREATE TABLE revision_log(sweep_phase INT, full_date DATE);
            """)
            self.schema = Schema.from_connection(con)
        self.schema.terms[("sweeps", "mode")] = ("secret-category",)
        self.selected = {"sweeps"}

    def check(self, question, client=None):
        return enrich(
            client,
            self.schema,
            self.selected,
            "sweeps",
            "private context",
            question,
            date(2025, 7, 10),
        )

    def test_add_direct_verified_lookup_once_and_send_metadata_only(self):
        saved = deepcopy(self.schema)
        client = Decide()
        self.assertEqual(
            self.check("Show 'hidden label' sweeps in Q2 2024 with amplitude over 50", client),
            {"sweeps", "cycle"},
        )
        self.assertEqual(self.selected, {"sweeps"})
        self.assertEqual(self.schema, saved)
        [(state, tasks)] = client.calls
        self.assertEqual(set(tasks["calendar"][1]), {"none", "t0"})
        self.assertIn("sweeps.cycle_id=cycle.id", str(tasks))
        self.assertIn("instant", str(tasks))
        for literal in ("hidden label", "secret-category", "50", "2024", "private context"):
            self.assertNotIn(literal, state + str(tasks))

    def test_supported_calendar_phrases(self):
        for phrase in (
            "in 2022",
            "during March",
            "Q4 of 2021",
            "first quarter",
            "quarter 3 of 2024",
            "month 8",
            "where year >= 2020",
            "during 2021-03",
            "by calendar year",
            "per month",
            "in 2021 and 2022",
        ):
            with self.subTest(phrase=phrase):
                self.assertEqual(
                    self.check("Count sweeps " + phrase, Decide()), {"sweeps", "cycle"}
                )

    def test_decline_or_unknown_choice_never_adds_table(self):
        for choice in ("none", "not_an_option"):
            client = Decide(choice)
            self.assertEqual(self.check("Count sweeps in April", client), self.selected)
            self.assertEqual(len(client.calls), 1)

    def test_numeric_amounts_and_labels_never_trigger_a_choice(self):
        for text in (
            "amplitude > 2020",
            "amplitude over 2001",
            "amplitude below 2022",
            "amplitude at least 2010",
            "amplitude between 2000 and 2010",
            "amplitude from 2000 to 2010",
            "the top 2025 sweeps",
            "amplitude = 2024.00",
            "amplitude of $2024",
            "amplitude for 2023 units",
            "amount in 2024 dollars",
            "mode 'May 2021'",
            "mode 'Q4'",
            "amplitude 2024",
            "amplitude in Q9",
            "May I see all sweeps?",
            "Which sweeps may be missing?",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.check(text), self.selected)

    def test_existing_root_temporal_or_matching_component_fields_skip(self):
        columns = self.schema.tables["sweeps"]
        for column, kind in [("occurred", "DATE"), ("captured_at", "TIMESTAMP WITH TIME ZONE")]:
            columns[column] = kind
            self.assertEqual(self.check("Count sweeps in Q3 2025"), self.selected)
            del columns[column]
        columns["run_year"] = "INTEGER"
        self.assertEqual(self.check("Count sweeps in 2025"), self.selected)
        self.assertEqual(self.check("Count sweeps in March 2025", Decide()), {"sweeps", "cycle"})
        columns["run_month"] = "INTEGER"
        self.assertEqual(self.check("Count sweeps in March 2025"), self.selected)

    def test_calendar_already_selected(self):
        self.selected.add("cycle")
        self.assertEqual(self.check("Count sweeps during March 2023"), self.selected)

    def test_incidental_inspection_time_is_not_the_sweep_calendar(self):
        self.selected.add("rigs")
        self.assertEqual(
            self.check("Count sweeps per rig in 2021", Decide()), self.selected | {"cycle"}
        )

    def test_full_date_alone_and_multiple_roles_need_one_choice(self):
        self.schema.tables["cycle"] = {"id": "INTEGER", "full_date": "DATE"}
        self.schema.tables["sweeps"]["exit_cycle"] = "INTEGER"
        self.schema.edges.append(Edge("sweeps", "cycle", (("exit_cycle", "id"),), 1.0))
        client = Decide()
        self.assertEqual(self.check("Count sweeps in 2021", client), {"sweeps", "cycle"})
        [(_, tasks)] = client.calls
        self.assertEqual(len(tasks["calendar"][1]), 2)
        self.assertIn("exit_cycle", str(tasks))

    def test_reverse_unverified_and_unrelated_dates_do_not_trigger(self):
        self.schema.unique_keys.pop("cycle")
        self.schema.edges.append(
            Edge("revision_log", "sweeps", (("sweep_phase", "cycle_id"),), 1.0)
        )
        self.assertEqual(self.check("Count sweeps in 2021"), self.selected)
        self.schema.indexed_keys["cycle"] = (("id",),)
        self.assertEqual(self.check("Count sweeps in 2021", Decide()), {"sweeps", "cycle"})


class MonthPredicateTest(unittest.TestCase):
    def options(self, question, name="code", terms=(), kind="VARCHAR"):
        from beak.general.algebra import Field
        from beak.general.report import constraints, periods

        field = Field("probes", name, kind, terms)
        items = periods(question, date(2025, 4, 1))
        return " ".join(constraints(field, items, question.casefold())).lower()

    def test_date_tokens_do_not_pollute_text_filters(self):
        for question in ("For March 2024 samples", "in March", "from March to June 2025"):
            self.assertNotIn("march", self.options(question))
        self.assertNotIn("q3", self.options("Measurements in Q3 2022"))
        self.assertNotIn(
            "march", self.options("in March", name="is_current_month", terms=("Y", "N"))
        )
        self.assertIn("2024-03-01", self.options("in March 2024", kind="DATE"))

    def test_text_evidence_overrides_period_interpretation(self):
        self.assertIn("march", self.options("in 'March'"))
        self.assertIn("march", self.options("in March 2024", name="month_name"))
        self.assertIn("march", self.options("in March", terms=("March", "Hop")))
        self.assertIn("march", self.options("March specimens"))
