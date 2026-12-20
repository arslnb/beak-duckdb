"""Exercise typed text membership on an independent journal catalog."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, InvalidPlan, Output, Plan, bind
from beak.general.report import Report, candidates
from beak.general.report_filters import categorical_tasks, category_lists
from beak.general.schema import Schema


class FilterTests(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE submissions (editor VARCHAR, genre VARCHAR, status VARCHAR, pages INT);
            INSERT INTO submissions VALUES
            ('Alba','Essay','accepted',6), ('Alba','Poem','accepted',2),
            ('Alba','Review','accepted',1), ('Alba','Essay','rejected',5),
            ('Bea','Poem','rejected',2), ('Bea','Essay','accepted',4),
            ('Bea','Essay','accepted',3), ('Colin','Review','accepted',12),
            ('Den','Essay','rejected',3), ('Den','Poem','accepted',7),
            ('Ed','Poem','accepted',2), ('Ed','Essay','accepted',1),
            ('Flo','Short story','accepted',2),('Gia',NULL,'accepted',9);
        """)
        self.schema = Schema.from_connection(self.con)
        self.fields = {
            key: Field("submissions", key, kind)
            for key, kind in self.schema.tables["submissions"].items()
        }

    def compile(self, client, question, width=2):
        return candidates(
            client,
            self.schema,
            "submissions",
            [[]],
            self.fields,
            question,
            question,
            {"width": str(width), "sorts": "1"},
            date(2024, 5, 7),
        )

    def test_no_lexical_match(self):
        self.assertEqual(list(category_lists("Show submissions by editor.")), [])
        self.assertEqual(
            categorical_tasks({"pages": self.fields["pages"]}, "poems or essays"), ({}, {})
        )

    def execute(self, *filters, measure=True):
        outputs = (Output(self.fields["editor"]),)
        if measure:
            outputs += (Output(None, "count"),)
        plan = Plan("submissions", (), outputs, order=((1, False),))
        result = Report(plan, filters, False, (), False)
        self.assertIn(result.sql(), bind(self.schema, [(result, {})]))
        return self.con.execute(result.sql()).fetchall()

    def predicate(self, query, scope):
        group = next(category_lists(query))
        return group.predicate(self.fields["genre"], scope)

    def test_choices_and_independent_predicates(self):
        class Client:
            def decide(self, state, tasks):
                result = {}
                for name, (_, options) in tasks.items():
                    choice = next(iter(options))
                    if name == "categories0":
                        choice = "genre" if "genre" in options else "where"
                    if name == "editor":
                        choice = "label"
                    if name == "pgenre" and "where" not in options:
                        choice = next(k for k, v in options.items() if "'essays'" in v)
                    if name == "pstatus":
                        choice = (
                            "where"
                            if "where" in options
                            else next(k for k, v in options.items() if "'accepted'" in v)
                        )
                    if name in ("o1", "o2"):
                        target = '"submissions"."editor"' if name == "o1" else "count(*)"
                        choice = next(k for k, v in options.items() if target == v)
                    if name == "s1":
                        choice = "1asc"
                    result[name] = {
                        "choice": choice,
                        "probabilities": {key: float(key == choice) for key in options},
                    }
                return result

        query = "For accepted submissions of either essays or poems, list each editor and submission count in editor order."
        [sql] = bind(self.schema, self.compile(Client(), query))
        self.assertEqual(
            self.con.execute(sql).fetchall(), [("Alba", 2), ("Bea", 2), ("Den", 1), ("Ed", 2)]
        )

    def test_adjacent_alternatives_are_independent(self):
        lists = list(category_lists("essays or poems and accepted or rejected"))
        self.assertEqual([g.names for g in lists], [("essays", "poems"), ("accepted", "rejected")])
        conditions = [
            g.predicate(self.fields[k], "where")
            for g, k in zip(lists, ("genre", "status"), strict=True)
        ]
        self.assertEqual(
            self.execute(*conditions), [("Alba", 3), ("Bea", 3), ("Den", 2), ("Ed", 2)]
        )

    def test_all_is_per_group_not_a_contradictory_row_filter(self):
        every = self.predicate("handled both essays and poems", "every")
        accepted = ("where", '"submissions"."status"=\'accepted\'')
        self.assertEqual(self.execute(every, accepted, measure=False), [("Alba",), ("Ed",)])
        self.assertEqual(self.execute(every, accepted), [("Alba", 3), ("Ed", 2)])

    def test_exclusion_on_rows_and_whole_groups(self):
        query = "Excluding essays and poems"
        self.assertEqual(
            self.execute(self.predicate(query, "exclude")), [("Alba", 1), ("Colin", 1), ("Flo", 1)]
        )
        self.assertEqual(
            self.execute(self.predicate(query, "absent")), [("Colin", 1), ("Flo", 1), ("Gia", 1)]
        )
        self.assertEqual(
            self.execute(self.predicate(query, "some")),
            [("Alba", 4), ("Bea", 3), ("Den", 2), ("Ed", 2)],
        )
        self.assertEqual(
            self.execute(self.predicate("Except poems", "exclude")),
            [("Alba", 3), ("Bea", 2), ("Colin", 1), ("Den", 1), ("Ed", 1), ("Flo", 1)],
        )

    def test_metric_filter_keeps_zero_matches(self):
        condition = self.predicate("Count essays or poems", "o2")
        self.assertEqual(
            self.execute(condition),
            [("Alba", 3), ("Bea", 3), ("Colin", 0), ("Den", 2), ("Ed", 2), ("Flo", 0), ("Gia", 0)],
        )

    def test_quoted_values_and_list_grammar(self):
        condition = self.predicate("Either 'Short story', 'poems', or 'O'Brien'", "where")
        self.assertEqual(self.execute(condition), [("Flo", 1)])
        condition = self.predicate('Either "review" or "x\' OR TRUE --"', "where")
        self.assertEqual(self.execute(condition), [("Alba", 1), ("Colin", 1)])
        group = next(category_lists("Boxes, policies and classes"))
        self.assertEqual(
            group.values, (("boxes", "box"), ("policies", "policy"), ("classes", "class"))
        )

    def test_hyphenated_codes_are_text_and_keep_zeroes_and_terminal_s(self):
        self.con.execute("""
            INSERT INTO submissions VALUES ('Kai','001-NOTES','pending',1),
                ('Kai','1-NOTES','pending',1), ('Kai','001-NOTE','pending',1),
                ('Kai','B-06','pending',1), ('Kai','B-6','pending',1);
        """)
        query = "For genre 001-NOTES or B-06, pages above zero."
        [group] = category_lists(query)
        self.assertEqual(group.names, ("001-NOTES", "B-06"))
        self.assertEqual(group.values, (("001-notes",), ("b-06",)))
        self.assertEqual(self.execute(group.predicate(self.fields["genre"], "where")), [("Kai", 2)])
        rows = self.execute(self.predicate("Exclude 001-NOTES and B-06", "exclude"))
        self.assertIn(("Kai", 3), rows)

    def test_repeated_uppercase_phrases_remain_in_their_own_lists(self):
        question = (
            "For RUSH or RUSH PLUS editions, include PAPER ROUTES, PAPER COVERS, "
            "or PAPER SHEETS, pages 4-8. METAL BINDINGS, METAL EDGES or METAL CLIPS, "
            "weight 3-5. Use EARLY DRAFT or LATE DRAFT, then sort by editor."
        )
        groups, tasks = categorical_tasks(self.fields, question)
        self.assertEqual(len(tasks), 4)
        self.assertEqual(
            [g.names for g in groups.values()],
            [
                ("RUSH", "RUSH PLUS"),
                ("PAPER ROUTES", "PAPER COVERS", "PAPER SHEETS"),
                ("METAL BINDINGS", "METAL EDGES", "METAL CLIPS"),
                ("EARLY DRAFT", "LATE DRAFT"),
            ],
        )
        self.assertEqual(groups["categories1"].values[0], ("paper routes",))

    def test_multiword_exclusions_and_quoted_literals(self):
        self.con.execute("""
            INSERT INTO submissions VALUES ('Kai','BLUE CARDS','pending',1),
                ('Kai','BLUE CARD','pending',1), ('Kai','Mixed case','pending',1);
        """)
        [group] = category_lists("Except BLUE CARDS or 'Mixed case', pages below five.")
        self.assertEqual(group.names, ("BLUE CARDS", "Mixed case"))
        self.assertIn(("Kai", 1), self.execute(group.predicate(self.fields["genre"], "exclude")))
        self.assertEqual(next(category_lists("Without FIRST CLASS")).names, ("FIRST CLASS",))

    def test_lexical_boundaries_and_bounded_code_runs(self):
        groups = list(
            category_lists(
                "Start here, PENDING or LATE ENTRY, sort by date. TIER A OR TIER B AND 02-OPEN OR 07-HOLD"
            )
        )
        self.assertEqual(
            [g.names for g in groups],
            [("PENDING", "LATE ENTRY"), ("TIER A", "TIER B"), ("02-OPEN", "07-HOLD")],
        )
        for text in (
            "From 02-04 or 2021-01-07.",
            "PAPER ROUTES; METAL EDGES",
            "red and blue-green",
            "ALPHA BETA GAMMA DELTA EPSILON or BLUE SKY",
            ", ".join(f"{i:03d}-DRAFT" for i in range(9)),
        ):
            with self.subTest(question=text):
                self.assertFalse(list(category_lists(text)))

    def test_bounded_and_typed(self):
        self.assertEqual(
            list(category_lists("one, two, three, four, five, six, seven, eight, nine")), []
        )
        group = next(category_lists("review or essay"))
        with self.assertRaises(InvalidPlan):
            group.predicate(self.fields["pages"], "where")
        with self.assertRaises(InvalidPlan):
            group.predicate(self.fields["genre"], "where OR TRUE")
