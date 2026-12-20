"""Schema-only join path recovery on laboratory custody records."""

import unittest

import duckdb

from beak.general.join_search import proposals
from beak.general.schema import Edge, Schema


class Choose:
    def __init__(self, *fragments):
        self.fragments = fragments
        self.offers = []

    def decide(self, state, tasks):
        result = {}
        self.offers.append(tasks)
        for key, (_, options) in tasks.items():
            matches = [
                k
                for k, path in options.items()
                if k != "none" and self.fragments and all(f in path for f in self.fragments)
            ]
            choice = matches[0] if matches else "none"
            result[key] = {
                "choice": choice,
                "probabilities": {k: float(k == choice) for k in options},
            }
        return result


class JoinSearchTests(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect()
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE staff(id INTEGER PRIMARY KEY, name VARCHAR);
            CREATE TABLE stations(id INTEGER PRIMARY KEY, supervisor INTEGER REFERENCES staff(id));
            CREATE TABLE pickups(
                id INTEGER PRIMARY KEY, courier INTEGER REFERENCES staff(id),
                witness INTEGER REFERENCES staff(id), station INTEGER REFERENCES stations(id),
                load INTEGER, accepted BOOLEAN
            );
            INSERT INTO staff VALUES (1, 'Rowan'), (2, 'Jean'), (3, 'Sera');
            INSERT INTO stations VALUES (11, 1), (12, 3);
            INSERT INTO pickups VALUES
                  (1, 1, 2, 11, 12, true), (2, 1, 2, 12, 15, true),
                  (3, 2, 1, 11, 18, false), (4, 2, NULL, NULL, 6, true);
        """)
        self.schema = Schema.from_connection(self.db)
        self.proposed = """
            SELECT staff.name, sum(pickups.load)
            FROM pickups JOIN staff ON pickups.courier = staff.id
            WHERE pickups.accepted GROUP BY 1 ORDER BY 2 DESC, 1 ASC NULLS FIRST LIMIT 3
        """

    def routes(self, client, statement=None, question="By witness", reviewed=()):
        statement = statement or self.proposed
        return proposals(
            client, self.schema, question, question, {statement: 0.45}, {statement, *reviewed}
        )

    def test_new_bridge_outside_original_schema_subset(self):
        choice = Choose('"stations"."supervisor"')
        result = self.routes(choice, question="Total accepted load by station supervisor")
        [sql] = result
        self.assertEqual(result[sql]["join_search"]["tables"], ["pickups", "stations", "staff"])
        self.assertEqual(self.db.execute(sql).fetchall(), [("Sera", 15), ("Rowan", 12)])
        self.assertIn("LIMIT 3", sql)
        self.assertIn("NULLS FIRST", sql)

    def test_left_outer_role_keeps_missing_matches_and_preserves_input(self):
        seed = self.proposed.replace(" JOIN staff", " LEFT JOIN staff")
        [sql] = self.routes(Choose('"pickups"."witness"'), seed)
        self.assertEqual(self.db.execute(sql).fetchall(), [("Jean", 27), (None, 6)])
        self.assertEqual(self.db.execute(seed).fetchall(), [("Rowan", 27), ("Jean", 6)])

    def test_deduplication_ignores_quoting_and_equality_direction(self):
        client = Choose('"pickups"."witness"')
        seen = self.proposed.replace(
            "pickups.courier = staff.id", '"staff"."id" = "pickups"."witness"'
        )
        self.assertFalse(self.routes(client, reviewed=[seen]))
        self.assertTrue(client.offers)
        self.assertNotIn('"pickups"."witness"', str(client.offers))

    def test_unused_inner_role_can_be_removed_only_after_model_decision(self):
        seed = self.proposed.replace(
            " WHERE", " JOIN stations ON pickups.station=stations.id WHERE"
        )
        [sql] = self.routes(Choose('"pickups"."courier"'), seed)
        self.assertNotIn("stations", sql)
        self.assertEqual(self.db.execute(sql).fetchall(), [("Rowan", 27), ("Jean", 6)])
        self.assertFalse(self.routes(Choose(), seed))

    def test_convergent_lookup_roles_need_a_shared_identity(self):
        seed = """SELECT staff.name,stations.id,sum(pickups.load)
            FROM pickups JOIN staff ON pickups.courier=staff.id
            JOIN stations ON pickups.station=stations.id
            WHERE pickups.accepted GROUP BY 1,2"""
        choice = Choose('"stations"."supervisor"', '"pickups"."courier"')
        [sql] = self.routes(
            choice,
            seed,
            "Totals by courier and station when the courier and supervisor are the same person",
        )
        self.assertEqual(self.db.execute(sql).fetchall(), [("Rowan", 11, 12)])
        self.assertFalse(self.routes(choice, seed, "Totals grouped by courier and station"))
        self.assertFalse(
            self.routes(choice, seed, "Totals grouped by courier and station called 'same'")
        )

    def test_whole_key_preserved_when_roles_are_composite(self):
        self.db.execute("""
            CREATE TABLE rooms(block INTEGER, unit INTEGER, sign VARCHAR,
                PRIMARY KEY(block,unit));
            CREATE TABLE moves(a INTEGER,b INTEGER,c INTEGER,d INTEGER,
                FOREIGN KEY(a,b) REFERENCES rooms(block,unit),
                FOREIGN KEY(c,d) REFERENCES rooms(block,unit));
            INSERT INTO rooms VALUES (1,1,'a'), (1,2,'b'), (2,1,'c');
            INSERT INTO moves VALUES (1,2,2,1);
        """)
        self.schema = Schema.from_connection(self.db)
        seed = (
            "SELECT rooms.sign FROM moves JOIN rooms ON rooms.unit=moves.b AND rooms.block=moves.a"
        )
        [sql] = self.routes(Choose('"moves"."c"', '"moves"."d"'), seed)
        self.assertEqual(self.db.execute(sql).fetchall(), [("c",)])
        self.assertFalse(self.routes(None, seed.split(" AND ")[0]))

    def test_lookup_paths_cannot_acquire_a_new_many_side(self):
        self.db.execute("CREATE TABLE links(pickup INTEGER, staff_id INTEGER REFERENCES staff(id))")
        self.schema = Schema.from_connection(self.db)
        self.schema.edges.append(Edge("pickups", "links", (("id", "pickup"),), 0.8))
        choice = Choose('"links"')
        self.assertFalse(self.routes(choice))
        self.assertNotIn('"links"', str(choice.offers))

    def test_reject_nested_ambiguous_unsafe_and_non_key_joins(self):
        for statement in (
            self.proposed.replace("staff.name", "name"),
            self.proposed.replace("staff.id", "staff.id AND pickups.accepted"),
            self.proposed.replace("staff.id", "staff.id OR pickups.id=1"),
            self.proposed.replace("staff.id", "staff.id + 1"),
            self.proposed.replace("staff.name", "(SELECT max(staff.id) FROM staff)"),
            self.proposed.replace("pickups.courier", "pickups.load"),
            self.proposed.replace(" JOIN ", " FULL OUTER JOIN "),
            "SELECT * FROM pickups JOIN staff ON pickups.courier=staff.id",
            "SELECT * FROM read_csv('/no') JOIN staff ON true",
            self.proposed + "; DROP TABLE pickups",
        ):
            with self.subTest(sql=statement):
                self.assertFalse(self.routes(None, statement))

    def test_second_route_can_need_an_unselected_bridge_and_cannot_widen_left_joins(self):
        choice = Choose('"stations"."supervisor"', '"pickups"."courier"')
        question = (
            "Sum accepted loads by courier if the courier is also the same station's supervisor"
        )
        [sql] = self.routes(choice, question=question)
        self.assertEqual(self.db.execute(sql).fetchall(), [("Rowan", 12)])
        self.assertEqual(sql.count("JOIN staff"), 1)
        seed = self.proposed.replace(" JOIN staff", " LEFT JOIN staff")
        self.assertFalse(self.routes(choice, seed, question))

    def test_non_lookup_prefix_is_preserved(self):
        seed = """SELECT staff.name, sum(pickups.load) FROM stations
            JOIN pickups ON pickups.station = stations.id
            JOIN staff ON pickups.courier = staff.id GROUP BY 1 ORDER BY 1"""
        [sql] = self.routes(Choose('"pickups"."witness"'), seed)
        self.assertIn("JOIN pickups", sql)
        self.assertEqual(self.db.execute(sql).fetchall(), [("Jean", 27), ("Rowan", 18)])
