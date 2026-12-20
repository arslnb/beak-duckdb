"""Role-specific joins on a synthetic currency conversion ledger."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, Output, Plan, bind, bind_physical, ident
from beak.general.algebra import Test as Predicate
from beak.general.literals import Literal
from beak.general.roles import expand
from beak.general.schema import Schema
from beak.query import validate_sql


class SelectPaths:
    """Select catalog paths by their FK columns, independent of catalog ordering."""

    def __init__(self, **tables):
        self.tables = tables
        self.calls = 0

    def decide(self, request, tasks):
        self.calls += 1
        votes = {}
        for key, (prompt, options) in tasks.items():
            target = next(t for t in self.tables if f"of {t}?" in prompt)
            paths = self.tables[target]
            picked = "auto"
            if paths:
                [picked] = [
                    k
                    for k, label in options.items()
                    if label.count(" + ") + 1 == len(paths)
                    and all(f".{name} =" in label for name in paths)
                ]
            votes[key] = {"choice": picked}
        return votes


class RoleTests(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE issuers(id INTEGER PRIMARY KEY, region VARCHAR);
            INSERT INTO issuers VALUES (10,'West'),(20,'North');
            CREATE TABLE currencies(code VARCHAR PRIMARY KEY, issuer INTEGER REFERENCES issuers(id), title VARCHAR);
            INSERT INTO currencies VALUES ('A',10,'Acorn'), ('B',20,'Bay'), ('C',NULL,'Cobalt');
            CREATE TABLE calendar(id INTEGER PRIMARY KEY, day_value DATE);
            INSERT INTO calendar VALUES (1,'2021-01-01'),(2,'2021-02-01'),(3,'2021-02-03');
            CREATE TABLE ledger(
                entry INTEGER PRIMARY KEY,
                source_code VARCHAR REFERENCES currencies(code),
                target_code VARCHAR REFERENCES currencies(code),
                ordered_id INTEGER REFERENCES calendar(id),
                settled_id INTEGER REFERENCES calendar(id)
            );
            INSERT INTO ledger VALUES (1,'A','B',1,2), (2,'B','A',1,3), (3,'C','A',2,NULL),
                                      (4,'A','C',3,NULL),(5,NULL,'B',1,3);
        """)
        self.schema = Schema.from_connection(self.con).index_categories(self.con)

    def catalog(self, request, selected, client, root="ledger"):
        selected = set(selected)
        [variant, fallback] = expand(self.schema, selected, root, request, client)
        self.assertEqual(client.calls, 1)
        self.assertIs(fallback[0], self.schema)
        self.assertEqual(fallback[1], selected)
        self.assertEqual(fallback[2], root)
        self.assertEqual(fallback[3]("unmodified"), "unmodified")
        return variant

    def execute(self, catalog, columns, tests=()):
        schema, tables, root, rewrite = catalog
        [tree] = schema.trees(root, tables)
        outputs = tuple(Output(Field(t, c, schema.tables[t][c])) for t, c in columns)
        plan = Plan(root, tuple(tree), outputs, tests, order=((1, False),))
        [sql] = bind(schema, [(plan, {})])
        query = rewrite(sql)
        self.assertTrue(bind_physical(self.schema, query))
        validate_sql(self.con, query, {t.lower() for t in self.schema.tables})
        return self.con.execute(query).fetchall()

    def test_repeated_keys_return_two_independent_names(self):
        catalog = self.catalog(
            "Give source and target currency names by entry.",
            ["ledger", "currencies"],
            SelectPaths(currencies=["source_code", "target_code"]),
        )
        schema, selected, _, _ = catalog
        self.assertEqual(selected, {"ledger", "source_code__currencies", "target_code__currencies"})
        self.assertEqual(
            schema.terms["source_code__currencies", "title"], ("Acorn", "Bay", "Cobalt")
        )
        self.assertEqual(
            self.execute(
                catalog,
                [
                    ("ledger", "entry"),
                    ("source_code__currencies", "title"),
                    ("target_code__currencies", "title"),
                ],
            ),
            [
                (1, "Acorn", "Bay"),
                (2, "Bay", "Acorn"),
                (3, "Cobalt", "Acorn"),
                (4, "Acorn", "Cobalt"),
            ],
        )

    def test_single_role_never_requires_a_second_match(self):
        catalog = self.catalog(
            "Show the target currency for each entry.",
            ["ledger", "currencies"],
            SelectPaths(currencies=["target_code"]),
            root="currencies",
        )
        self.assertEqual(catalog[2], "target_code__currencies")
        self.assertEqual(
            self.execute(catalog, [("ledger", "entry"), ("target_code__currencies", "title")]),
            [(1, "Bay"), (2, "Acorn"), (3, "Acorn"), (4, "Cobalt"), (5, "Bay")],
        )

    def test_parent_roles_with_intermediate_table_omitted_from_selection(self):
        catalog = self.catalog(
            "List regions of source and destination issuers.",
            ["ledger", "issuers"],
            SelectPaths(issuers=["source_code", "target_code"]),
        )
        self.assertEqual(
            self.execute(
                catalog,
                [
                    ("ledger", "entry"),
                    ("source_code__issuers", "region"),
                    ("target_code__issuers", "region"),
                ],
            ),
            [(1, "West", "North"), (2, "North", "West")],
        )

    def test_only_selected_parent_is_required(self):
        catalog = self.catalog(
            "List both currency names and the region of the source issuer.",
            ["ledger", "currencies", "issuers"],
            SelectPaths(currencies=["source_code", "target_code"], issuers=["source_code"]),
        )
        self.assertNotIn("target_code__issuers", catalog[1])
        self.assertEqual(
            self.execute(
                catalog,
                [
                    ("ledger", "entry"),
                    ("source_code__issuers", "region"),
                    ("target_code__currencies", "title"),
                ],
            ),
            [(1, "West", "Bay"), (2, "North", "Acorn"), (4, "West", "Cobalt")],
        )

    def test_dates_and_currencies_filter_different_roles(self):
        catalog = self.catalog(
            "For January orders settled in February, give both currency names.",
            ["ledger", "currencies", "calendar"],
            SelectPaths(
                currencies=["source_code", "target_code"], calendar=["ordered_id", "settled_id"]
            ),
        )
        condition = Predicate(
            Field("ordered_id__calendar", "day_value", "DATE"),
            "lt",
            Literal("boundary", "date", "2021-02-01"),
        )
        self.assertEqual(
            self.execute(
                catalog,
                [
                    ("ledger", "entry"),
                    ("settled_id__calendar", "day_value"),
                    ("source_code__currencies", "title"),
                    ("target_code__currencies", "title"),
                ],
                (condition,),
            ),
            [(1, date(2021, 2, 1), "Acorn", "Bay"), (2, date(2021, 2, 3), "Bay", "Acorn")],
        )

    def test_rewrite_keeps_quoted_strings_comments_and_preexisting_aliases(self):
        *_, rewrite = self.catalog(
            "Show each order date.", ["ledger", "calendar"], SelectPaths(calendar=["ordered_id"])
        )
        name = ident("ordered_id__calendar")
        sql = f"""SELECT '🌐 FROM {name}', extract(year FROM {name}.day_value)
            FROM {name} WHERE EXISTS (SELECT 1 FROM {name} AS peer WHERE peer.id={name}.id)
            /* JOIN {name} */ ORDER BY 2"""
        lowered = rewrite(sql)
        self.assertIn(f'FROM "calendar" AS {name}', lowered)
        self.assertIn('FROM "calendar" AS peer', lowered)
        self.assertIn(f"/* JOIN {name} */", lowered)
        self.assertEqual(self.con.execute(lowered).fetchall(), [(f"🌐 FROM {name}", 2021)] * 3)

    def test_serialized_parenthesized_join_rebinds_both_lookup_roles(self):
        _, _, _, rewrite = self.catalog(
            "List both sides.",
            ["ledger", "currencies"],
            SelectPaths(currencies=["source_code", "target_code"]),
        )
        sql = """SELECT "source_code__currencies".title, "target_code__currencies".title
                 FROM "source_code__currencies"
                 JOIN "ledger" ON ledger.source_code = "source_code__currencies".code
                 JOIN "target_code__currencies" ON ledger.target_code = "target_code__currencies".code
                 ORDER BY ledger.entry"""
        rebuilt = self.con.execute("SELECT json_deserialize_sql(json_serialize_sql(?))", [sql]).fetchone()[0]
        lowered = rewrite(rebuilt)
        self.assertTrue(bind_physical(self.schema, lowered))
        self.assertEqual(self.con.execute(lowered).fetchall(), self.con.execute(rewrite(sql)).fetchall())

    def test_unquoted_role_preserves_values_and_column_qualifiers(self):
        *_, rewrite = self.catalog(
            "Show each order date.", ["ledger", "calendar"], SelectPaths(calendar=["ordered_id"])
        )
        sql = """SELECT 'JOIN ordered_id__calendar', extract(year FROM ordered_id__calendar.day_value)
                 FROM ordered_id__calendar /* JOIN ordered_id__calendar */"""
        lowered = rewrite(sql)
        self.assertEqual(lowered.count('"calendar"'), 1)
        self.assertEqual(self.con.execute(lowered).fetchall(), [("JOIN ordered_id__calendar", 2021)] * 3)

    def test_original_graph_without_relevant_ambiguity(self):
        for chosen, root in [({"ledger"}, "ledger"), ({"currencies", "issuers"}, "currencies")]:
            [(catalog, _, _, _)] = expand(
                self.schema, chosen, root, "Show available records.", None
            )
            self.assertIs(catalog, self.schema)
        [(catalog, _, _, _)] = expand(
            self.schema, {"ledger", "calendar"}, "ledger", "Which date?", SelectPaths(calendar=[])
        )
        self.assertIs(catalog, self.schema)

    def test_pass_through_lookup_can_be_auto(self):
        catalog = self.catalog(
            "Show the region of each target issuer.",
            ["ledger", "currencies", "issuers"],
            SelectPaths(currencies=[], issuers=["target_code"]),
        )
        self.assertEqual(
            self.execute(catalog, [("ledger", "entry"), ("target_code__issuers", "region")]),
            [(1, "North"), (2, "West"), (3, "West"), (5, "North")],
        )

    def test_both_composite_keys_are_preserved(self):
        self.con.execute("""
            CREATE TABLE registers (district INTEGER, serial INTEGER, label VARCHAR,
                    PRIMARY KEY (district,serial));
            INSERT INTO registers VALUES (1,5,'Alpha'),(2,5,'Beta'),(2,6,'Gamma');
            CREATE TABLE postings (id INTEGER, source_zone INTEGER, source_no INTEGER,
                    target_zone INTEGER, target_no INTEGER,
                    FOREIGN KEY (source_zone,source_no) REFERENCES registers(district,serial),
                    FOREIGN KEY (target_zone,target_no) REFERENCES registers(district,serial));
            INSERT INTO postings VALUES (1,1,5,2,5),(2,2,5,2,6);
        """)
        self.schema = Schema.from_connection(self.con)
        catalog = self.catalog(
            "Show both register labels.",
            ["postings", "registers"],
            SelectPaths(registers=["source_zone", "target_zone"]),
            root="postings",
        )
        self.assertEqual(
            self.execute(
                catalog,
                [
                    ("postings", "id"),
                    ("source_zone_source_no__registers", "label"),
                    ("target_zone_target_no__registers", "label"),
                ],
            ),
            [(1, "Alpha", "Beta"), (2, "Beta", "Gamma")],
        )

    def test_quoted_identifier_name_collision_and_free_text(self):
        self.con.execute("""
            CREATE TABLE "name""book" (code INTEGER PRIMARY KEY, title VARCHAR);
            CREATE TABLE "OLD_KEY__NAME_BOOK" (label VARCHAR);
            CREATE TABLE renames (old_key INTEGER REFERENCES "name""book"(code),
                                  new_key INTEGER REFERENCES "name""book"(code));
            INSERT INTO "name""book" VALUES (1,'Beige'),(2,'Blue');
            INSERT INTO renames VALUES (1,2);
        """)
        self.schema = Schema.from_connection(self.con)
        request = 'Return new and old titles. Text containing double quotes " and punctuation ; !'
        catalog = self.catalog(
            request,
            ["renames", 'name"book'],
            SelectPaths(**{'name"book': ["old_key", "new_key"]}),
            root="renames",
        )
        self.assertEqual(
            self.execute(
                catalog, [("old_key__name_book_", "title"), ("new_key__name_book", "title")]
            ),
            [("Beige", "Blue")],
        )
        self.assertNotIn(request, catalog[3]('SELECT "title" FROM "old_key__name_book_"'))

    def test_rewrite_nested_roles_and_rebind_before_execution(self):
        _, _, _, rewrite = self.catalog(
            "List both sides.",
            ["ledger", "currencies"],
            SelectPaths(currencies=["source_code", "target_code"]),
        )
        query = """WITH x AS (SELECT "source_code__currencies".title AS a, "target_code__currencies".title AS b
            FROM ledger JOIN "source_code__currencies" ON ledger.source_code = "source_code__currencies".code
            JOIN "target_code__currencies" ON ledger.target_code = "target_code__currencies".code)
            SELECT count(*) FROM x"""
        self.assertFalse(bind_physical(self.schema, query))
        self.assertTrue(bind_physical(self.schema, rewrite(query)))
        self.assertEqual(self.con.execute(rewrite(query)).fetchone()[0], 4)
