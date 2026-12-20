"""Execute report predicates on an invented catalog, without contacting a model."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, Output, Plan
from beak.general.report import Report, constraints, periods
from beak.general.text_predicates import text_categorical_tasks, text_constraints
from beak.query import validate_sql

_LABEL = Field('lab"els', 'na"me', "VARCHAR")


def _choices(question, field=_LABEL):
    return list(text_constraints(field, periods(question, date(2025, 1, 1)), question.casefold()))


class TextPredicatesTest(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect(config={"enable_external_access": False, "threads": 1})
        self.addCleanup(self.con.close)
        self.con.execute('CREATE TABLE "lab""els" (id INTEGER, "na""me" VARCHAR)')

    def matches(self, question, values, *, index=0):
        self.con.execute('DELETE FROM "lab""els"')
        self.con.executemany('INSERT INTO "lab""els" VALUES (?, ?)', list(enumerate(values)))
        condition = _choices(question)[index]
        query = f'SELECT id FROM "lab""els" WHERE {condition} ORDER BY id'
        validate_sql(self.con, query, {_LABEL.table})
        return [row[0] for row in self.con.execute(query).fetchall()]

    def test_alternative_prefixes_and_suffix_in_one_condition(self):
        question = "Codes beginning with the letter A or B and ending with '-7'"
        self.assertEqual(self.matches(question, ["az-7", "B-7", "b7", "d-7", None]), [0, 1])
        self.assertEqual(text_categorical_tasks({"f": _LABEL}, question), ({}, {}))

    def test_shared_report_choices_work_in_filtered_aggregates(self):
        self.con.executemany(
            'INSERT INTO "lab""els" VALUES (?, ?)', [(0, "t-a"), (1, "T-b"), (2, "u-t")]
        )
        question = "Count all records and those starting with 'T-'"
        options = constraints(_LABEL, periods(question, date(2025, 1, 1)), question.casefold())
        match = next(test for test in options if test.startswith("starts_with("))
        plan = Plan(_LABEL.table, (), (Output(None, "count"), Output(None, "count")))
        query = Report(plan, (("o2", match),), False, (), False).sql()
        validate_sql(self.con, query, {_LABEL.table})
        self.assertEqual(self.con.execute(query).fetchone(), (3, 2))

    def test_negated_suffix_and_numeric_prefix(self):
        rows = ["00p", "05q", "015q", "A05", None]
        self.assertEqual(self.matches("Names with prefixes 00 or 05", rows), [0, 1])
        self.assertEqual(self.matches("Names that don't end in 05 or Q", rows), [0])
        self.assertEqual(self.matches("Ending in .io", ["test.io", "radio"]), [0])

    def test_text_codes_and_exclusions(self):
        rows = ["A-77", "Q-13", "q-130", "a-77", None]
        self.assertEqual(self.matches("Code is either A-77 or Q-13", rows), [0, 1, 3])
        self.assertEqual(self.matches("Code not in ('A-77', 'Q-13')", rows), [2])
        self.assertEqual(self.matches("Code <> 'q-13'", rows), [0, 2, 3])

    def test_any_all_none_and_mixed_substrings(self):
        rows = ["Red sky", "red", "sky blue", "clear", None]
        cases = {
            "Containing either 'red' or 'sky'": [0, 1, 2],
            "Containing both 'red' and 'sky'": [0],
            "Contains neither 'red' nor 'sky'": [3],
            "Does not contain 'red' or 'sky'": [3],
            "Contains no 'sky'": [1, 3],
            "Contains 'red' but not 'sky'": [1],
            "Contains 'red' and not containing 'sky'": [1],
        }
        for question, expected in cases.items():
            with self.subTest(question=question):
                self.assertEqual(self.matches(question, rows), expected)

    def test_compound_labels_survive_exclusion_and_prefix_isolation(self):
        q = "Exclude LATE EDITIONS or EARLY EDITIONS. Codes begin with 'H'."
        groups, _ = text_categorical_tasks({"f": _LABEL}, q)
        self.assertEqual([g.names for g in groups.values()], [("LATE EDITIONS", "EARLY EDITIONS")])
        self.assertEqual(self.matches(q, ["late", "late editions", "early editions"]), [0])
        self.assertEqual(len(_choices(q)), 2)

    def test_exclusion_offers_coordinated_patterns_without_swallowing_fields(self):
        q = (
            "Exclude Flag#007, names starting with NEW RELEASE, and entries whose notes "
            "contain 'Wait' then 'Please'."
        )
        [code, prefix, negative, ordered, excluded] = _choices(q)
        self.assertIn("Flag#007", code)
        self.assertNotIn("names", code)
        self.assertEqual(negative, "NOT " + prefix)
        self.assertEqual(excluded, "NOT " + ordered)
        self.assertEqual(self.matches(q, ["Flag#007", "Flag#7", "flags"]), [1, 2])
        self.assertEqual(
            self.matches(q, ["new release 12", "new notes", "entries"], index=2), [1, 2]
        )
        self.assertEqual(self.matches(q, ["wait...please", "please wait"], index=4), [1])

    def test_exclusion_does_not_leak_into_unrelated_conditions(self):
        for q in (
            "Exclude A#007 but include labels beginning with 'X'.",
            "Exclude A#007; notes ending with 'X'.",
            "Flag is 'exclude' and category starts with 'X'.",
        ):
            with self.subTest(q=q):
                self.assertFalse(
                    any(x.startswith(("NOT starts_with", "NOT ends_with")) for x in _choices(q))
                )

    def test_ordered_fragments_escape_wildcards_and_escape_character(self):
        rows = ["O'Brien + 6$_%", "O'Brien + 6$z%", "6$_% O'Brien", "O'Brien + $_"]
        question = """Names containing "O'Brien" followed by '$_%'"""
        self.assertEqual(self.matches(question, rows), [0])

    def test_case_sensitive_markers_on_quoted_fragments(self):
        rows = ["Fly, Sky", "fly, sky", "sky, fly", "Sky, Fly"]
        for question, expected in (
            ("Contains lowercase ‘fly’ followed anywhere later by lowercase ‘sky’", [1]),
            ("Contains ‘Fly’ then ‘Sky’, matching capitalization", [0]),
            ("Begins with the lowercase text 'sky'", [2]),
            ("Contains ‘Fly’ then ‘Sky’", [0, 1]),
        ):
            self.assertEqual(self.matches(question, rows), expected)

    def test_quoted_data_cannot_introduce_sql_or_predicate_words(self):
        phrase = "x'); SELECT 1; -- starts with 'abc' or %_"
        question = f'Notes containing the phrase "{phrase}"'
        self.assertEqual(len(_choices(question)), 1)
        self.assertEqual(self.matches(question, [phrase, "x", "abc"]), [0])
        self.assertEqual(text_categorical_tasks({"f": _LABEL}, question), ({}, {}))

    def test_unicode_and_literal_plural_spelling(self):
        self.assertEqual(self.matches("Mentioning 'Straße'", ["Straße", "Strasse"]), [0])
        field = Field(_LABEL.table, _LABEL.column, "VARCHAR", ("tern",))
        self.assertIn("'terns'", _choices("Starts with terns", field)[0])

    def test_empty_values_and_missing_values_are_distinct(self):
        rows = ["", " ", None, "X"]
        self.assertEqual(self.matches("Blank names", rows), [0, 1])
        self.assertEqual(self.matches("Non-empty names", rows, index=1), [3])

    def test_categories_preserve_group_meanings_and_unrelated_lists(self):
        question = "Codes with prefix 'L' or 'R' and state is 'new' or 'ready'"
        groups, _ = text_categorical_tasks({"f": _LABEL}, question)
        self.assertEqual([g.names for g in groups.values()], [("new", "ready")])
        question = "Groups containing both 'red' and 'blue'"
        groups, tasks = text_categorical_tasks({"f": _LABEL}, question)
        self.assertIn("substring", tasks["categories0"][0])
        self.assertEqual(groups["categories0"].predicate(_LABEL, "every")[0], "having")
        question = "Groups not containing 'red' or 'blue' and dates in 2024"
        groups, _ = text_categorical_tasks({"f": _LABEL}, question)
        self.assertEqual([g.names for g in groups.values()], [("red", "blue")])
        self.assertEqual(groups["categories0"].predicate(_LABEL, "absent")[0], "having")

    def test_following_field_does_not_extend_prefix_group(self):
        choices = _choices("Beginning with A or B and types 'X' or 'Y'")
        self.assertEqual(len(choices), 1)
        self.assertNotIn("types", choices[0])
        self.assertNotIn("X", choices[0])

    def test_postfix_relative_clause_does_not_become_a_category(self):
        rows = ["arc-1", "Arc-1", "whose", "weight"]
        for tail in ("whose weight exceeds ten", "weight exceeds ten", "whom I invited"):
            with self.subTest(tail=tail):
                question = "Labels beginning with lowercase ‘arc’ and " + tail
                self.assertEqual(self.matches(question, rows), [0])
                self.assertEqual(text_categorical_tasks({"f": _LABEL}, question), ({}, {}))
        self.assertEqual(self.matches("Starts with 'arc' or 'whose'", rows), [0, 1, 2])

    def test_bounded_no_candidates_for_inapplicable_requests(self):
        self.assertFalse(_choices("Name contains 'red'", Field("r", "n", "INTEGER")))
        self.assertFalse(_choices("Group by color in 2024"))
        self.assertFalse(_choices("Count rows where name is 'starts with Q'"))
        self.assertFalse(_choices("Contains '" + "x" * 70 + "'"))
        self.assertFalse(_choices("Contains " + " or ".join(f"'{n}'" for n in range(9))))
        many = " and ".join(f"starts with '{n}'" for n in range(50))
        self.assertLessEqual(len(_choices(many)), 15)
