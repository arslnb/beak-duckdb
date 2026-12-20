"""Independent event requirements over an invented training co-op."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, InvalidPlan, bind
from beak.general.membership import _REPEAT, Event, Membership, candidates
from beak.general.schema import Edge, Schema


class Decisions:
    """Pick from offered labels, independent of schema and role menu ordering."""

    def __init__(self, picks):
        self.picks = picks

    def decide(self, state, tasks):
        result = {}
        for key, (_, options) in tasks.items():
            selected = self.picks.get(key, next(iter(options)))
            if key == "entity":
                selected = next(
                    k for k, v in options.items() if v.startswith(selected + " referenced")
                )
            if "_role" in key:
                selected = next(
                    k
                    for k, v in options.items()
                    if any(
                        token in v
                        for token in (
                            "grants.receiver",
                            "grants.issued_day",
                            "courses.finished_day",
                        )
                    )
                )
            if selected not in options:
                selected = next(k for k, v in options.items() if v == selected)
            result[key] = {"choice": selected, "probabilities": {selected: 1.0}}
        return result


def year(n):
    return f"""("diary"."day" >= DATE '{n}-01-01' AND "diary"."day" < DATE '{n + 1}-01-01')"""


class MembershipTest(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE rooms(id INT PRIMARY KEY, zone VARCHAR, open_for_use BOOLEAN);
            INSERT INTO rooms VALUES (1,'N',true),(2,'S',true),(3,'N',false);
            CREATE TABLE diary(id INT PRIMARY KEY, day DATE);
            INSERT INTO diary VALUES (1,'2023-01-05'),(2,'2024-07-05'),(3,'2025-02-04');
            CREATE TABLE people(id INT PRIMARY KEY, nickname VARCHAR, active BOOLEAN, stipend INT,
                                room INT REFERENCES rooms(id), renewal_day INT REFERENCES diary(id));
            INSERT INTO people VALUES (1,'Ada',true,10,1,1),(2,'Bo',true,20,1,3),
                (3,'Cal',true,30,2,3),(4,'Dee',false,40,1,2),(5,'Eli',true,50,2,1),
                (6,'Fay',true,60,3,2),(7,'Gia',true,70,1,3),(8,'Hal',true,80,2,3);
            CREATE TABLE grants(
                sponsor INT REFERENCES people(id), receiver INT REFERENCES people(id),
                requested_day INT REFERENCES diary(id), issued_day INT REFERENCES diary(id), units INT);
            INSERT INTO grants VALUES (6,1,2,1,20),(6,1,2,1,20),(6,2,2,1,20),(6,3,2,1,1),
                (6,4,2,1,20),(6,6,2,1,20),(6,8,1,2,20),(6,NULL,2,1,20);
            CREATE TABLE courses(
                participant INT REFERENCES people(id), signed_day INT REFERENCES diary(id),
                finished_day INT REFERENCES diary(id), certified BOOLEAN);
            INSERT INTO courses VALUES (2,1,2,true),(3,1,2,true),(3,1,2,true),
                (4,1,2,true),(5,1,2,true),(6,1,2,true),(8,2,1,true);
            CREATE TABLE reviews(person INT REFERENCES people(id), filed_day INT REFERENCES diary(id), late BOOLEAN);
            INSERT INTO reviews VALUES (2,3,true),(5,2,true),(1,3,false),(8,3,true);
            CREATE TABLE notices(person INT REFERENCES people(id));
            INSERT INTO notices VALUES (3),(4),(7);
        """)

    def compile(
        self, question, events, outputs, *, entity="people", tables=None, width=None, **picks
    ):
        schema = Schema.from_connection(self.db)
        fields = {
            f"{t}_{c}": Field(t, c, kind)
            for t, columns in schema.tables.items()
            if not tables or t in tables
            for c, kind in columns.items()
        }
        client = Decisions(
            {
                "entity": entity,
                **dict(zip("ABCD", events, strict=False)),
                **{f"out{i}": label for i, label in enumerate(outputs)},
                **picks,
            }
        )
        proposals = candidates(
            client,
            schema,
            events[0],
            [],
            fields,
            question,
            question,
            {"width": str(len(outputs) if width is None else width)},
            date(2026, 1, 1),
        )
        return bind(schema, proposals)

    def query(self, *args, **kwargs):
        [sql] = self.compile(*args, **kwargs)
        return self.db.execute(sql).fetchall(), sql

    def test_wide_repeated_measures_group_once_and_sort_displayed_positions(self):
        rows, sql = self.query(
            "For people with both grants and courses group by room zone and active status. "
            "Show the count five times then repeat the stipend sum five times. "
            "Order by the last column descending and keep 2 rows.",
            ["grants", "courses"],
            ['"rooms"."zone"', '"people"."active"', "count(*)", 'sum("people"."stipend")'],
            width=12,
            repeat="yes",
            groups="2",
            measures="2",
            displayed="12",
            display="v1, v2, v3, v3, v3, v3, v3, v4, v4, v4, v4, v4",
            s1="12desc",
            limit="2",
        )
        self.assertEqual(
            rows,
            [("S", True, *(2,) * 5, *(110,) * 5), ("N", True, *(2,) * 5, *(80,) * 5)],
        )
        self.assertEqual(sql.count('sum("people"."stipend")'), 1)
        self.assertEqual(sql.count("GROUP BY 1, 2"), 1)
        self.assertEqual(sql.count("ORDER BY"), 1)
        self.assertTrue(sql.endswith("ORDER BY 12 DESC\nLIMIT 2"))
        self.assertEqual(len({col[0] for col in self.db.description}), 12)

    def test_display_can_interleave_a_count_with_group_labels(self):
        rows, sql = self.query(
            "For people with both grants and courses, show the count after each group label "
            "in zone and active order.",
            ["grants", "courses"],
            ['"rooms"."zone"', '"people"."active"', "count(*)"],
            repeat="yes",
            groups="2",
            measures="1",
            displayed="4",
            display="v1, v3, v2, v3",
            s1="1asc",
            s2="3asc",
        )
        self.assertEqual(rows, [("N", 1, False, 1), ("N", 2, True, 2), ("S", 2, True, 2)])
        self.assertTrue(sql.endswith("ORDER BY 1 ASC, 3 ASC"))

    def test_invalid_custom_recovers_suffix_width_and_sorts_every_group_label(self):
        rows, sql = self.query(
            "For people with both grants and courses, group and sort by zone, active, room "
            "and nickname. Repeat the count after active and every later label.",
            ["grants", "courses"],
            [
                '"rooms"."zone"',
                '"people"."active"',
                '"people"."room"',
                '"people"."nickname"',
                "count(*)",
            ],
            repeat="yes",
            groups="4",
            measures="1",
            displayed="6",
            display="custom",
            slot1="v1",
            slot2="v2",
            slot3="v5",
            slot4="v3",
            slot5="v5",
            slot6="v3",
            layout="After labels 2, 3, 4 (7 columns) v1, v2, v5, v3, v5, v4, v5",
            label_order="asc",
            s1="3desc",
        )
        self.assertEqual(rows[0], ("N", False, 1, 1, 1, "Dee", 1))
        self.assertEqual([r[5] for r in rows], ["Dee", "Bo", "Fay", "Cal", "Hal"])
        self.assertTrue(sql.endswith("ORDER BY 1 ASC, 2 ASC, 4 ASC, 6 ASC"))

    def test_nonconsecutive_insertions_require_complete_layout_confirmation(self):
        args = (
            (
                "Group and sort descending by zone, active and room for people with both grants "
                "and courses. Repeat the count after zone and room."
            ),
            ["grants", "courses"],
            ['"rooms"."zone"', '"people"."active"', '"people"."room"', "count(*)"],
        )
        picks = {
            "repeat": "yes",
            "groups": "3",
            "measures": "1",
            "displayed": "4",
            "after1": "yes",
            "after3": "yes",
            "layout": "After labels 1, 3 (5 columns) v1, v4, v2, v3, v4",
            "label_order": "desc",
        }
        rows, sql = self.query(*args, **picks)
        self.assertEqual(rows[0], ("S", 2, True, 2, 2))
        self.assertTrue(sql.endswith("ORDER BY 1 DESC, 3 DESC, 4 DESC"))
        self.assertFalse(self.compile(*args, **(picks | {"layout": "skip"})))
        # Display and sort menus must both use the corrected width.
        _, sql = self.query(*args, **(picks | {"label_order": "individual", "s1": "5desc"}))
        self.assertTrue(sql.endswith("ORDER BY 5 DESC"))

    def test_wide_distinct_list_does_not_expand(self):
        outputs = [
            '"people"."id"',
            '"people"."nickname"',
            '"people"."active"',
            '"people"."stipend"',
            '"people"."room"',
            '"people"."renewal_day"',
            '"rooms"."zone"',
            '"rooms"."id"',
            '"rooms"."open_for_use"',
            '"diary"."day"',
            '"diary"."id"',
        ]
        rows, sql = self.query(
            "List all person, room and renewal attributes for people with both grants and courses.",
            ["grants", "courses"],
            outputs,
            s1="1asc",
        )
        self.assertEqual([row[0] for row in rows], [2, 3, 4, 6, 8])
        self.assertEqual(len(rows[0]), 11)
        self.assertNotIn("FROM (SELECT", sql)

    def test_custom_order_cannot_repeat_labels_or_drop_a_measure(self):
        args = (
            (
                "For each zone of people with both courses and grants display the count, "
                "sum of stipends and repeat the count."
            ),
            ["grants", "courses"],
            ['"rooms"."zone"', "count(*)", 'sum("people"."stipend")'],
        )
        picks = {
            "repeat": "yes",
            "groups": "1",
            "measures": "2",
            "displayed": "4",
            "display": "custom",
            "slot1": "v1",
            "slot2": "v2",
            "slot3": "v3",
            "slot4": "v2",
            "s1": "1asc",
        }
        rows, _ = self.query(*args, **picks)
        self.assertEqual(rows, [("N", 3, 120, 3), ("S", 2, 110, 2)])
        for changed in ({"slot4": "v1"}, {"slot3": "v2"}, {"display": "skip"}, {"displayed": "3"}):
            with self.subTest(changed=changed):
                self.assertFalse(self.compile(*args, **(picks | changed)))

    def test_layout_cues_distinguish_inserting_at_multiple_positions(self):
        for cue in (
            "Place the mean before each column",
            "Give a copy of the total beside both labels",
            "Inserting the median after date and after each later heading",
        ):
            self.assertRegex(cue, _REPEAT)
        for cue in ("Place the mean after column two", "List each class and number of copies"):
            self.assertNotRegex(cue, _REPEAT)

    def test_identical_columns_need_an_explicit_unquoted_request_and_confirmation(self):
        events = ["grants", "courses"]
        outputs = ['"rooms"."zone"', "count(*)", "count(*)"]
        question = "Count people with both grants and courses by zone."
        request = {
            "repeat": "yes",
            "groups": "1",
            "measures": "1",
            "displayed": "3",
            "display": "order0",
        }
        for text in (
            question,
            question + " Exclude people called 'repeat the count'.",
            question + " Include people who took courses twice.",
        ):
            self.assertFalse(self.compile(text, events, outputs, **request))
        self.assertFalse(
            self.compile(question + " Repeat the count.", events, outputs, repeat="no")
        )
        self.assertFalse(self.compile(question, events, outputs, width=33))

    def test_grouped_outer_attributes_and_disjoint_calendar_roles(self):
        rows, sql = self.query(
            "By room zone, count active people from open rooms and sum their stipends. "
            "Require either a grant of at least 10 units issued to them in 2023 or a certified "
            "course finished in 2024, with no late reviews filed in 2025. Sort by zone.",
            ["grants", "courses", "reviews"],
            ['"rooms"."zone"', "count(*)", 'sum("people"."stipend")'],
            logic="((A OR B) AND C)",
            C_mode="absent",
            outer_where_people_active='"people"."active" = TRUE',
            outer_where_rooms_open_for_use='"rooms"."open_for_use" = TRUE',
            A_where_grants_units='"grants"."units" >= 10',
            A_where_diary_day=year(2023),
            B_where_diary_day=year(2024),
            C_where_diary_day=year(2025),
            B_where_courses_certified='"courses"."certified" = TRUE',
            C_where_reviews_late='"reviews"."late" = TRUE',
            s1="1asc",
        )
        self.assertEqual(rows, [("N", 1, 10), ("S", 2, 80)])
        self.assertEqual(sql.count('JOIN "diary"'), 3)
        self.assertEqual(sql.count("NOT EXISTS"), 1)
        self.assertNotIn('"sponsor"', sql)
        self.assertNotIn('"requested_day"', sql)
        self.assertNotIn('"signed_day"', sql)

    def test_neither_includes_untouched_entities_and_null_fk_does_not_poison(self):
        rows, sql = self.query(
            "List IDs and nicknames of people who neither received grants nor participated in courses.",
            ["grants", "courses"],
            ['"people"."id"', '"people"."nickname"'],
            logic="(A AND B)",
            A_mode="absent",
            B_mode="absent",
        )
        self.assertEqual(rows, [(7, "Gia")])
        self.assertEqual(sql.count("NOT EXISTS"), 2)

    def test_outer_and_inner_calendar_lookups_do_not_leak(self):
        rows, sql = self.query(
            "List nicknames of people who renewed in 2025 and both received a grant issued in 2023 and finished a course in 2024.",
            ["grants", "courses"],
            ['"people"."nickname"'],
            logic="(A AND B)",
            outer_where_diary_day=year(2025),
            A_where_diary_day=year(2023),
            B_where_diary_day=year(2024),
            s1="1asc",
        )
        self.assertEqual(rows, [("Bo",), ("Cal",)])
        self.assertEqual(sql.count('JOIN "diary"'), 3)

    def test_disjunction_is_scoped_inside_outer_predicate(self):
        rows, _ = self.query(
            "List active people with a grant or a course and also either a review or a notice.",
            ["grants", "courses", "reviews", "notices"],
            ['"people"."id"'],
            logic="((A OR B) AND (C OR D))",
            outer_where_people_active='"people"."active" = TRUE',
            s1="1asc",
        )
        self.assertEqual(rows, [(1,), (2,), (3,), (5,), (8,)])

    def test_reuse_stream_with_a_separate_period(self):
        rows, _ = self.query(
            "Which people received grants in 2023 and either a review filed in 2025 or a grant issued in 2024?",
            ["grants", "reviews", "grants"],
            ['"people"."id"'],
            logic="(A AND (B OR C))",
            A_where_diary_day=year(2023),
            B_where_diary_day=year(2025),
            C_where_diary_day=year(2024),
            s1="1asc",
        )
        self.assertEqual(rows, [(1,), (2,)])

    def test_composite_identifier(self):
        self.db.execute("""
            CREATE TABLE tools(box INT, slot INT, PRIMARY KEY(box,slot));
            INSERT INTO tools VALUES (1,1),(1,2),(2,1);
            CREATE TABLE tests(box INT, slot INT, FOREIGN KEY(box,slot) REFERENCES tools(box,slot));
            CREATE TABLE repairs(box INT, slot INT, FOREIGN KEY(box,slot) REFERENCES tools(box,slot));
            INSERT INTO tests VALUES (1,1),(1,2),(2,1);
            INSERT INTO repairs VALUES (1,1);
        """)
        rows, _ = self.query(
            "List tools with tests but no repairs in box and slot order.",
            ["tests", "repairs"],
            ['"tools"."box"', '"tools"."slot"'],
            entity="tools",
            tables={"tools", "tests", "repairs"},
            B_mode="absent",
            s1="1asc",
            s2="2asc",
        )
        self.assertEqual(rows, [(1, 2), (2, 1)])

    def test_unrelated_and_disconnected_requests_skip_without_voting(self):
        schema = Schema.from_connection(self.db)
        fields = {t: Field(t, "id", "INTEGER") for t in ("people", "grants", "courses")}
        for question, graph in (
            ("Count grants by sponsor.", schema),
            ("List people called 'either'.", schema),
            ("Who had either grants or courses?", Schema(schema.tables, [])),
        ):
            self.assertFalse(
                list(
                    candidates(
                        None, graph, "people", [], fields, question, question, {}, date.today()
                    )
                )
            )

    def test_unsafe_logic_or_shadowed_entity_rejected(self):
        a = Edge("one", "people", (("person", "id"),), 1.0)
        b = Edge("two", "people", (("person", "id"),), 1.0)
        for logic, tree in (("m0 OR TRUE", ()), ("m0", (a,))):
            condition = Membership(
                "people", (Event(a, tree, (), False), Event(b, (), (), False)), logic
            )
            with self.assertRaises(InvalidPlan):
                condition.sql()
