"""Run order-only repairs against empty metadata and independent in-memory data."""

import unittest

import duckdb

from beak.general import ordering
from beak.general.projection import _node
from beak.general.schema import Schema


class Choices:
    def __init__(self, picks):
        self.picks = picks
        self.menus = {}

    def decide(self, state, tasks):
        votes = {}
        for name, (_, options) in tasks.items():
            self.menus[name] = set(options.values())
            choice = self.picks.get(name, "q0" if name == "report" else "skip")
            if choice not in options:
                choice = next(k for k, value in options.items() if value.endswith(choice))
            votes[name] = {"choice": choice, "probabilities": {choice: 1.0}}
        return votes


class OrderingTest(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1, "enable_external_access": False})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE bins(bin_key INT PRIMARY KEY, name VARCHAR, zone_id INT);
            INSERT INTO bins VALUES (1,'Shelf',8),(2,'Shelf',9),(3,NULL,10);
            CREATE TABLE parts(part_key INT PRIMARY KEY, description VARCHAR);
            INSERT INTO parts VALUES (7,'Bolt'),(8,'Bolt');
            CREATE TABLE picks(bin_id INT, part_id INT, amount INT);
            INSERT INTO picks VALUES (2,8,30),(2,7,40),(1,8,4),(1,7,1),(1,7,2),(3,7,5);
        """)
        self.schema = Schema.from_connection(self.db)
        self.staged = """
            WITH collected(bin_key, part_key, total) AS (
                SELECT bin_id, part_id, sum(amount) FROM picks GROUP BY 1, 2 ORDER BY 3 LIMIT 20
            ), accepted AS (SELECT * FROM collected WHERE total > 0)
            SELECT b.name, p.description, s.total
            FROM accepted s JOIN bins b ON s.bin_key = b.bin_key
            JOIN parts p ON s.part_key = p.part_key
            ORDER BY 1 ASC NULLS FIRST, 2 ASC NULLS FIRST, 3 DESC NULLS FIRST LIMIT 3
        """

    def repair(self, question, sql, **picks):
        self.client = Choices(picks)
        return ordering.proposals(
            self.client, self.schema, question, question, {sql: 0.4}, {sql: {}}
        )

    def test_only_outer_order_changes_for_staged_query(self):
        [sql] = self.repair(
            "Show bin name, part description and total. Sort by bin name, part description, "
            "bin key and part key, nulls first. Take 3.",
            self.staged,
            key1="p1",
            key2="p2",
            key3='"s"."bin_key"',
            key4='"s"."part_key"',
        )
        self.assertEqual(
            self.db.execute(sql).fetchall(),
            [(None, "Bolt", 5), ("Shelf", "Bolt", 3), ("Shelf", "Bolt", 4)],
        )
        self.assertEqual([col[0] for col in self.db.description], ["name", "description", "total"])
        self.assertNotIn('Non-displayed field "b"."zone_id"', self.client.menus["key3"])
        self.assertNotIn('Non-displayed field "s"."part_key"', self.client.menus["key3"])
        self.assertNotIn('Non-displayed field "picks"."bin_id"', self.client.menus["key3"])
        names = set(self.schema.tables)
        before = ordering._seed(self.db, names, self.staged)
        after = ordering._seed(self.db, names, sql)
        self.assertEqual(before.body, after.body)
        self.assertEqual([key["null_order"] for key in after.order], ["NULLS FIRST"] * 4)
        self.assertEqual([key["type"] for key in after.order], ["ASCENDING"] * 4)

    def test_explicit_tie_keeps_actual_primary_expression_nulls_limit_and_offset(self):
        seed = """
            SELECT b.name, p.amount FROM bins b JOIN picks p ON p.bin_id = b.bin_key
            ORDER BY lower(b.name) DESC NULLS LAST LIMIT 2 OFFSET 1
        """
        [sql] = self.repair(
            "List bin names and amounts alphabetically descending, breaking ties by bin key "
            "descending nulls first.",
            seed,
            key1='"b"."bin_key"',
        )
        mods = _node(self.db, sql)["modifiers"]
        [primary, tie] = mods[0]["orders"]
        self.assertEqual(primary["expression"]["function_name"], "lower")
        self.assertEqual(primary["null_order"], "NULLS LAST")
        self.assertEqual(tie["type"], "DESCENDING")
        self.assertEqual(tie["null_order"], "NULLS FIRST")
        self.assertEqual(mods[1]["offset"]["literal"]["text"], "1")
        self.assertEqual(mods[1]["limit"]["literal"]["text"], "2")

    def test_group_key_allowed_but_raw_ungrouped_field_rejected(self):
        question = "Show bin name and sum. Order by name then bin key."
        seed = "SELECT name,sum(zone_id) FROM bins GROUP BY name"
        self.assertFalse(self.repair(question, seed, key1="p1", key2='"bins"."bin_key"'))
        [sql] = self.repair(question, seed + ", bin_key", key1="p1", key2='"bins"."bin_key"')
        self.assertEqual(self.db.execute(sql).fetchall(), [("Shelf", 8), ("Shelf", 9), (None, 10)])

    def test_visible_and_hidden_ties_can_follow_an_existing_primary_order(self):
        [sql] = self.repair(
            "Order by name, breaking ties by zone descending, then bin key.",
            "SELECT name,zone_id FROM bins ORDER BY 1 NULLS FIRST",
            key1="p2",
            key2='"bins"."bin_key"',
        )
        self.assertEqual(self.db.execute(sql).fetchall(), [(None, 10), ("Shelf", 9), ("Shelf", 8)])
        self.assertFalse(
            self.repair(
                "Order by name then bin key.",
                "SELECT name FROM bins ORDER BY 1,bins.bin_key",
                key1="p1",
                key2='"bins"."bin_key"',
            )
        )

    def test_hidden_scope_and_confirmation(self):
        seed = "SELECT b.name FROM bins b SEMI JOIN picks p ON b.bin_key=p.bin_id ORDER BY 1"
        self.assertFalse(self.repair("Use bin name and break ties by part id.", seed))
        self.assertNotIn("key1", self.client.menus)
        self.assertFalse(
            self.repair("Use bin name and break ties by bin key.", seed, report="none")
        )
        self.assertFalse(self.repair("Use bin name and break ties by bin key.", seed, key1="skip"))
        self.assertFalse(
            self.repair(
                "Use bin name and break ties by bin key.", seed.replace("BY 1", "BY 1,b.bin_key")
            )
        )

    def test_unsupported_statements_and_sort_phrases_require_no_decisions(self):
        question = "Sort by name then bin key."
        for sql in (
            "SELECT DISTINCT name FROM bins ORDER BY 1",
            "SELECT * FROM bins ORDER BY 1",
            "SELECT name FROM bins UNION ALL SELECT name FROM bins",
            "SELECT name FROM missing ORDER BY 1",
            "SELECT name FROM bins; SELECT 1",
        ):
            self.assertFalse(
                ordering.proposals(None, self.schema, question, question, {sql: 0.3}, {})
            )
        for text in (
            "List bins.",
            "List bins called 'sort by name then bin key'.",
            "Sort by name, nulls last.",
        ):
            self.assertFalse(
                ordering.proposals(None, self.schema, text, text, {self.staged: 0.3}, {})
            )
