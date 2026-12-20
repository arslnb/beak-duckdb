"""Small, independent schemas exercising metadata-only join discovery."""

import unittest

import duckdb

from beak.general.schema import Edge, Schema


def catalog(ddl):
    with duckdb.connect() as con:
        con.execute(ddl)
        return Schema.from_connection(con)


class SchemaTest(unittest.TestCase):
    def test_only_metadata_in_description(self):
        schema = catalog("""
            CREATE TABLE notes(body VARCHAR, posted TIMESTAMP);
            INSERT INTO notes VALUES ('never-in-prompt', now());
            CREATE TEMP VIEW draft AS SELECT body FROM notes;
            CREATE SCHEMA other;
            CREATE TABLE other.secrets(token VARCHAR);
        """)
        self.assertEqual(schema.tables["draft"], {"body": "VARCHAR"})
        self.assertEqual(schema.describe({"draft"}), "draft(body VARCHAR)")
        self.assertEqual(schema.describe([]), "")
        self.assertNotIn("never-in-prompt", schema.describe())
        self.assertNotIn("secrets", schema.tables)

    def test_declared_composite_with_different_case_and_names(self):
        schema = catalog("""
            CREATE TABLE Lockers (Wing INTEGER, Slot INTEGER, PRIMARY KEY(wing, slot));
            CREATE TABLE badges (a INTEGER, b INTEGER,
                FOREIGN KEY (a,b) REFERENCES lockers(wing, slot));
        """)
        expected = Edge("badges", "Lockers", (("a", "Wing"), ("b", "Slot")), 1.0)
        self.assertEqual(schema.edges, [expected])
        self.assertEqual(schema.trees("Lockers", {"badges"}), [[expected.reverse()]])

    def test_composite_requires_all_columns(self):
        schema = catalog("""
            CREATE TABLE tiles (atlas_id INTEGER, coordinate INTEGER,
                PRIMARY KEY(atlas_id,coordinate));
            CREATE TABLE markers (coordinate INTEGER, atlas_id BIGINT);
            CREATE TABLE incomplete (atlas_id INTEGER);
        """)
        (tree,) = schema.trees("markers", {"tiles"})
        self.assertEqual(tree[0].pairs, (("atlas_id", "atlas_id"), ("coordinate", "coordinate")))
        self.assertEqual(schema.trees("incomplete", {"tiles"}), [])

    def test_roles_and_bridge(self):
        schema = catalog("""
            CREATE TABLE huts (id INTEGER PRIMARY KEY);
            CREATE TABLE hikes (id INTEGER PRIMARY KEY,
                departure INTEGER REFERENCES huts(id), arrival INTEGER REFERENCES huts(id));
            CREATE TABLE photos (id BIGINT, hikeId INTEGER, other VARCHAR);
        """)
        paths = schema.trees("photos", {"huts"})
        self.assertEqual(len(paths), 2)
        self.assertEqual({path[1].pairs[0][0] for path in paths}, {"departure", "arrival"})
        for first, second in paths:
            self.assertEqual(
                (first.left, first.right, second.left, second.right),
                ("photos", "hikes", "hikes", "huts"),
            )
            self.assertEqual(first.pairs, (("hikeId", "id"),))
        self.assertEqual(schema.trees("photos", {"huts"}, limit=1), paths[:1])
        self.assertEqual(schema.trees("photos", {"photos"}), [[]])
        self.assertEqual(schema.trees("photos", {"missing"}), [])
        self.assertEqual(schema.trees("photos", {"huts"}, limit=0), [])

    def test_aliases_abbreviations_and_implicit_composite(self):
        schema = catalog("""
            CREATE TABLE writers (w_writerkey INT, w_name VARCHAR);
            CREATE TABLE titles (t_titlekey INT,t_agnkey INT,t_year INT);
            CREATE TABLE agents (a_agnkey INT, a_name VARCHAR);
            CREATE TABLE titlewriter (tw_titlekey INT,tw_writerkey INT,tw_weight DOUBLE);
            CREATE TABLE worklogs (wl_titlekey INT,wl_writerkey INT,wl_minutes INT);
        """)
        direct = schema.trees("worklogs", {"titlewriter"})[0]
        self.assertEqual(len(direct), 1)
        self.assertEqual(
            direct[0].pairs, (("wl_titlekey", "tw_titlekey"), ("wl_writerkey", "tw_writerkey"))
        )
        tree = schema.trees("worklogs", {"agents", "writers"})[0]
        self.assertEqual({e.right for e in tree}, {"titles", "agents", "writers"})
        self.assertIn((("t_agnkey", "a_agnkey"),), [e.pairs for e in tree])
        self.assertEqual(len(schema.trees("worklogs", {"titlewriter"})), 3)

    def test_dimensional_roles_prefer_matching_surrogate(self):
        schema = catalog("""
            CREATE TABLE station_dim (st_station_sk INT, st_station_id INT, st_name VARCHAR);
            CREATE TABLE trip_fact (tr_from_station_sk BIGINT, tr_to_station_sk BIGINT,
                tr_duration INT);
        """)
        paths = schema.trees("trip_fact", {"station_dim"})
        self.assertEqual(
            {p[0].pairs[0] for p in paths},
            {("tr_from_station_sk", "st_station_sk"), ("tr_to_station_sk", "st_station_sk")},
        )

    def test_lookup_on_event_is_not_displaced_by_neighboring_roles(self):
        schema = catalog("""
            CREATE TABLE dates(day_id INT PRIMARY KEY);
            CREATE TABLE accounts(id INT PRIMARY KEY, opened INT REFERENCES dates(day_id),
                closed INT REFERENCES dates(day_id), updated INT REFERENCES dates(day_id));
            CREATE TABLE visits(owner INT REFERENCES accounts(id),
                scheduled INT REFERENCES dates(day_id));
        """)
        trees = schema.trees("visits", {"visits", "accounts", "dates"})
        roles = [next(e.left for e in t if e.right == "dates") for t in trees]
        self.assertEqual(roles[0], "visits")
        self.assertIn("accounts", roles)

    def test_unrelated_shared_names_and_wrong_types(self):
        schema = catalog("""
            CREATE TABLE paintings(id INT PRIMARY KEY, name VARCHAR, artist_id INT);
            CREATE TABLE sculptures(id INT PRIMARY KEY, name VARCHAR, artist_id INT);
            CREATE TABLE artists(id UUID PRIMARY KEY, name VARCHAR);
        """)
        self.assertEqual(schema.edges, [])

    def test_short_role_references(self):
        schema = catalog("""
            CREATE TABLE depots (id INT);
            CREATE TABLE journeys (j_home_depkey INT, j_away_depkey INT);
            CREATE TABLE trips (dep_id INT, dep_details VARCHAR);
        """)
        self.assertEqual(len(schema.trees("journeys", {"depots"})), 2)
        self.assertEqual(schema.trees("trips", {"depots"})[0][0].pairs, (("dep_id", "id"),))

    def test_no_partial_composites_or_joining_on_a_subset_of_dimensions(self):
        schema = catalog("""
            CREATE TABLE zones(country_id INT, zone_id INT, period INT,
                PRIMARY KEY(country_id,zone_id,period));
            CREATE TABLE visits (country_id INT, zone_id INT);
            CREATE TABLE observations (station_sk INT, observer_sk INT, instrument_sk INT);
            CREATE TABLE recordings (station_sk INT, observer_sk INT, filter_sk INT);
        """)
        self.assertEqual(schema.edges, [])

    def test_unique_compound_abbreviations(self):
        schema = catalog("""
        CREATE TABLE machine_inspection(mi_insp_sk INT,mi_name VARCHAR);
        CREATE TABLE pipe_inspection(pi_insp_sk INT,pi_date DATE);
        CREATE TABLE journal(j_current_minsp_sk INT,j_previous_pinsp_sk INT,j_insp_sk INT);
        """)
        self.assertEqual(
            {e.pairs for e in schema.edges if e.left == "journal"},
            {(("j_current_minsp_sk", "mi_insp_sk"),), (("j_previous_pinsp_sk", "pi_insp_sk"),)},
        )
