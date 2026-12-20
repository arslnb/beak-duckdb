"""Independent eligibility checks on a ceramics workshop's kiln records."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, bind
from beak.general.cohorts import candidates
from beak.general.schema import Schema


class Decisions:
    def __init__(self, answers):
        self.answers = answers

    def decide(self, state, tasks):
        votes = {}
        for key, (_, opts) in tasks.items():
            answer = self.answers.get(key, next(iter(opts)))
            if answer not in opts:
                answer = next(k for k, v in opts.items() if v == answer)
            votes[key] = {"choice": answer, "probabilities": {k: float(k == answer) for k in opts}}
        return votes


class CohortsTest(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE kilns(id INTEGER PRIMARY KEY, zone VARCHAR);
            CREATE TABLE batches(kiln INTEGER REFERENCES kilns(id), trays INTEGER, sold BOOLEAN);
            CREATE TABLE clays(code INTEGER PRIMARY KEY, texture VARCHAR);
            CREATE TABLE firings(machine INTEGER REFERENCES kilns(id),
                                 clay INTEGER REFERENCES clays(code), fired DATE);
            CREATE TABLE repairs(asset INTEGER REFERENCES kilns(id), urgent BOOLEAN);
            INSERT INTO kilns VALUES (1,'Amber'),(2,'Zinc'),(3,'Zinc'),(4,'South');
            INSERT INTO clays VALUES (1,'Fine'),(2,'Coarse');
            INSERT INTO batches VALUES (1,3,true),(1,5,true),(1,10,false),(2,7,true),(3,2,true),(4,13,true);
            INSERT INTO firings VALUES (1,1,'2022-01-01'),(1,1,'2022-05-01'),(1,1,'2023-03-01'),
                (2,1,'2022-02-01'),(2,2,'2023-01-01'),(3,1,'2022-11-10'),(3,1,'2023-10-10'),
                (4,2,'2022-12-31'),(4,1,'2023-01-01');
            INSERT INTO repairs VALUES (1,false),(1,NULL),(3,true),(3,true);
        """)

    def options(self, question, answers, width=2, root="batches", tables=None):
        schema = Schema.from_connection(self.con)
        tables = tables or set(schema.tables)
        fields = {
            c: Field(t, c, kind)
            for t, cols in schema.tables.items()
            if t in tables
            for c, kind in cols.items()
        }
        return bind(
            schema,
            candidates(
                Decisions(answers),
                schema,
                root,
                schema.trees(root, tables),
                fields,
                question,
                question,
                {"width": str(width)},
                date(2025, 1, 1),
            ),
        )

    def query(self, *args, **kwargs):
        [sql] = self.options(*args, **kwargs)
        return self.con.execute(sql).fetchall()

    def amounts(self, extra="", **changes):
        return self.query(
            "By zone give total sold trays for kilns with 'Fine' firings in both 2022 and 2023"
            + extra,
            {
                "main": "batches",
                "key": "kilns.id",
                "w1": "At least one matching row in firings",
                "w2": "At least one matching row in firings",
                "main_sold": '"batches"."sold" = TRUE',
                "w1_texture": """lower("clays"."texture") = lower('Fine')""",
                "w2_texture": """lower("clays"."texture") = lower('Fine')""",
                "w1_fired": "v0",
                "w2_fired": "v1",
                "o1": '"kilns"."zone"',
                "o2": 'sum("batches"."trays")',
                "s1": "2desc",
                "s2": "1asc",
            }
            | changes,
        )

    def test_two_periods_and_lookup_restriction_do_not_multiply_other_events(self):
        self.assertEqual(self.amounts(), [("Amber", 8), ("Zinc", 2)])

    def test_three_witnesses_including_independently_filtered_absence(self):
        self.assertEqual(
            self.amounts(
                " but no urgent repairs",
                w3="No matching row in repairs",
                w3_urgent='"repairs"."urgent" = TRUE',
            ),
            [("Amber", 8)],
        )

    def test_filtered_existence_and_unfiltered_absence(self):
        rows = self.query(
            "Show kilns and zones with 'Fine' firings in 2022 but no repairs",
            {
                "main": "kilns",
                "key": "kilns.id",
                "w1": "At least one matching row in firings",
                "w2": "No matching row in repairs",
                "w1_fired": "v0",
                "w1_texture": """lower("clays"."texture") = lower('Fine')""",
                "o1": '"kilns"."id"',
                "o2": '"kilns"."zone"',
                "s1": "1asc",
            },
            root="repairs",
        )
        self.assertEqual(rows, [(2, "Zinc")])

    def test_composite_key_and_same_event_used_in_main_and_both_tests(self):
        self.con.execute("""
            CREATE TABLE ovens(site INTEGER, serial INTEGER, PRIMARY KEY(site, serial));
            CREATE TABLE runs(branch INTEGER, oven INTEGER, passed BOOLEAN,
                              FOREIGN KEY(branch,oven) REFERENCES ovens(site,serial));
            INSERT INTO ovens VALUES(1,1),(2,1),(1,2);
            INSERT INTO runs VALUES(1,1,true),(1,1,false),(2,1,false),(1,2,true);
        """)
        self.assertEqual(
            self.query(
                "Count runs for ovens with both passed and failed runs",
                {
                    "main": "runs",
                    "key": "ovens.site, ovens.serial",
                    "w1": "At least one matching row in runs",
                    "w2": "At least one matching row in runs",
                    "w1_passed": '"runs"."passed" = TRUE',
                    "w2_passed": '"runs"."passed" = FALSE',
                    "o1": "count(*)",
                },
                width=1,
                root="runs",
                tables={"runs", "ovens"},
            ),
            [(2,)],
        )

    def test_same_condition_twice_does_not_count_as_two(self):
        self.assertEqual(
            self.options(
                "Kilns with both kinds of firings",
                {
                    "main": "kilns",
                    "key": "kilns.id",
                    "w1": "At least one matching row in firings",
                    "w2": "At least one matching row in firings",
                },
            ),
            {},
        )

    def test_redundant_third_event_is_removed_and_impossible_combinations_rejected(self):
        answers = {
            "main": "kilns",
            "key": "kilns.id",
            "w1": "At least one matching row in firings",
            "w1_fired": "v0",
            "w2": "No matching row in repairs",
            "w3": "At least one matching row in firings",
            "o1": '"kilns"."id"',
            "o2": '"kilns"."zone"',
        }
        question = "Kilns with firings in 2022 but no repairs."
        [sql] = self.options(question, answers)
        self.assertEqual(sql.count("EXISTS ("), 2)
        self.assertEqual(self.options(question, answers | {"w3": "No matching row in firings"}), {})

    def test_plain_reports_skip_before_any_decisions(self):
        self.assertEqual(
            list(
                candidates(
                    None, None, None, [[]], {"x": None}, "", "Average trays by zone", {}, None
                )
            ),
            [],
        )

    def session_checks(self, **changes):
        self.con.execute("""
            CREATE TABLE stations(id INTEGER PRIMARY KEY);
            CREATE TABLE readings(r_session_id INTEGER, r_probe_id INTEGER,
                 r_station_id INTEGER REFERENCES stations(id), r_energy INTEGER, r_valid BOOLEAN);
            CREATE TABLE audits(a_session_id INTEGER, a_station_id INTEGER REFERENCES stations(id));
            INSERT INTO stations VALUES (1), (2);
            INSERT INTO readings VALUES
                (1, 1, 1, 10, true), (1, 2, 1, 20, false), (1, 3, 1, 30, false),
                (2, 1, 1, 40, true), (2, 1, 1, 50, true),
                (3, 1, 1, 60, true), (3, 2, 1, 70, true),
                (4, 1, 1, 80, true), (4, NULL, 1, 90, true);
            INSERT INTO audits VALUES (3, 2), (3, 2);
        """)
        return self.options(
            "Sum valid readings' energy for sessions with another probe and no audit on the entire session",
            {
                "main": "readings",
                "w1": "At least one matching row in readings",
                "w2": "No matching row in audits",
                "link_w1": "readings.r_session_id = readings.r_session_id",
                "different_w1": "readings.r_probe_id",
                "link_w2": "readings.r_session_id = audits.a_session_id",
                "main_r_valid": '"readings"."r_valid" = TRUE',
                "o1": 'sum("readings"."r_energy")',
            }
            | changes,
            width=1,
            root="readings",
            tables={"readings", "audits", "stations"},
        )

    def test_peer_and_absence_are_independent_of_main_filters_and_lookup_paths(self):
        [sql] = self.session_checks()
        self.assertEqual(sql.count("EXISTS ("), 2)
        self.assertNotIn('JOIN "stations"', sql)
        self.assertEqual(self.con.execute(sql).fetchall(), [(10,)])

    def test_invalid_same_and_different_key_never_silently_loses_a_condition(self):
        self.assertFalse(self.session_checks(different_w1="readings.r_session_id"))

    def test_repeated_witness_with_different_links_is_not_redundant(self):
        self.con.execute("""
            CREATE TABLE checks(team INTEGER, cycle INTEGER, author INTEGER, accepted BOOLEAN);
            INSERT INTO checks VALUES (1,1,7,true), (1,2,8,false), (2,1,9,true), (2,3,9,true);
        """)
        rows = self.query(
            "List accepted authors with a different author in the team and a different author in the cycle",
            {
                "main": "checks",
                "w1": "At least one matching row in checks",
                "w2": "At least one matching row in checks",
                "link_w1": "checks.team = checks.team",
                "link_w2": "checks.cycle = checks.cycle",
                "different_w1": "checks.author",
                "different_w2": "checks.author",
                "main_accepted": '"checks"."accepted" = TRUE',
                "o1": '"checks"."author"',
            },
            width=1,
            root="checks",
            tables={"checks"},
        )
        self.assertEqual(rows, [(7,)])

    def test_time_comparison_on_one_of_two_peer_events(self):
        self.con.execute("""
            CREATE TABLE visits(batch INT, tech INT, arrived DATE, expected DATE);
            INSERT INTO visits VALUES
                (1,1,'2027-03-03','2027-03-01'), (1,2,'2027-03-01','2027-03-01'),
                (2,1,'2027-03-02','2027-03-01'), (2,2,'2027-03-03','2027-03-01'),
                (3,1,'2027-03-04','2027-03-01');
        """)
        rows = self.query(
            "List batches with other technicians where only the visiting technician arrived after the expected date",
            {
                "main": "visits",
                "w1": "At least one matching row in visits",
                "w2": "No matching row in visits",
                "link_w1": "visits.batch = visits.batch",
                "link_w2": "visits.batch = visits.batch",
                "different_w1": "visits.tech",
                "different_w2": "visits.tech",
                "time_main": '"visits"."arrived" > "visits"."expected"',
                "time_w2": '"visits"."arrived" > "visits"."expected"',
                "o1": '"visits"."batch"',
            },
            width=1,
            root="visits",
            tables={"visits"},
        )
        self.assertEqual(rows, [(1,)])

    def test_composite_parent_outside_display_path_still_requires_the_whole_key(self):
        self.con.execute("""
            CREATE TABLE trials(city INTEGER, trial INTEGER, PRIMARY KEY(city, trial));
            CREATE TABLE readings(site INTEGER, trial INTEGER, observer INTEGER, missed BOOLEAN,
                    FOREIGN KEY(site,trial) REFERENCES trials(city,trial));
            INSERT INTO trials VALUES (1,1),(2,1),(1,2);
            INSERT INTO readings VALUES
                (1,1,1,false),(1,1,2,false),(2,1,3,false),(1,2,1,true);
        """)
        rows = self.query(
            "Count readings with another observer on the same trial and no missed readings on that trial",
            {
                "main": "readings",
                "w1": "At least one matching row in readings",
                "w2": "No matching row in readings",
                "link_w1": "readings.site = readings.site AND readings.trial = readings.trial",
                "link_w2": "readings.site = readings.site AND readings.trial = readings.trial",
                "different_w1": "readings.observer",
                "w2_missed": '"readings"."missed" = TRUE',
                "o1": "count(*)",
            },
            width=1,
            root="readings",
            tables={"readings"},
        )
        self.assertEqual(rows, [(2,)])

    def test_copied_predicate_rechecked_without_changing_outer_rows_or_absence(self):
        options = self.session_checks(w1_r_valid='"readings"."r_valid" = TRUE', review_w1="all")
        reviewed, original = options
        self.assertEqual(self.con.execute(reviewed).fetchall(), [(10,)])
        self.assertEqual(self.con.execute(original).fetchall(), [(None,)])
        self.assertEqual(options[reviewed]["scope_review"], {"w1": "all"})
        self.assertEqual(reviewed.count('"r_valid" = TRUE'), 1)
        self.assertIn("NOT EXISTS", reviewed)
        self.assertIn("<>", reviewed)

    def duplicate_checks(self, question, **changes):
        self.con.execute("""
            CREATE TABLE votes(panel INT, juror INT, endorsed BOOLEAN);
            INSERT INTO votes VALUES (1,8,true),(1,9,false),(2,3,true),(2,4,true),(3,8,true);
        """)
        return self.options(
            question,
            {
                "main": "votes",
                "w1": "At least one matching row in votes",
                "w2": "At least one matching row in votes",
                "link_w1": "votes.panel = votes.panel",
                "link_w2": "votes.panel = votes.panel",
                "different_w1": "votes.juror",
                "different_w2": "votes.juror",
                "main_endorsed": '"votes"."endorsed" = TRUE',
                "w1_endorsed": '"votes"."endorsed" = TRUE',
                "w2_endorsed": '"votes"."endorsed" = TRUE',
                "o1": "count(*)",
            }
            | changes,
            width=1,
            root="votes",
            tables={"votes"},
        )

    def test_exclusive_participant_requires_a_peer_and_no_qualifying_peer(self):
        [sql] = self.duplicate_checks(
            "Count endorsing votes on panels with another juror where only the current juror endorsed.",
            review_w1="only1",
        )
        self.assertEqual(self.con.execute(sql).fetchall(), [(1,)])
        self.assertEqual(sql.count("EXISTS ("), 2)
        self.assertIn("NOT EXISTS", sql)

    def test_explicit_confirmation_can_merge_overlapping_sibling_slots(self):
        [sql] = self.duplicate_checks(
            "Count endorsing votes on panels with another juror whether or not that juror endorsed.",
            review_w1="all",
        )
        self.assertEqual(self.con.execute(sql).fetchall(), [(3,)])
        self.assertEqual(sql.count("EXISTS ("), 1)

    def test_duplicate_predicates_are_not_relaxed_without_confirmation(self):
        self.assertFalse(
            self.duplicate_checks(
                "Count endorsing votes on panels where another juror endorsed too.",
                review_w1="keep",
            )
        )

    def test_label_scope_reassignment_rebuilds_lookup_path_for_main_rows_only(self):
        self.con.execute("""
            CREATE TABLE rooms(room INTEGER PRIMARY KEY, level_name VARCHAR);
            CREATE TABLE entries(circuit INT, person INT, cleared BOOLEAN, grade VARCHAR,
                                 chamber INT REFERENCES rooms(room));
            INSERT INTO rooms VALUES (1,'Blue'),(2,'Yellow');
            INSERT INTO entries VALUES (7,1,true,'Red',1),(7,2,false,'Grey',2),
                 (8,3,true,'Blue',2),(8,4,false,'Blue',1);
        """)
        [sql] = self.options(
            "Count cleared entries for 'Blue' rooms with another person on the same circuit.",
            {
                "main": "entries",
                "w1": "At least one matching row in entries",
                "w2": "At least one matching row in entries",
                "link_w1": "entries.circuit = entries.circuit",
                "link_w2": "entries.circuit = entries.circuit",
                "different_w1": "entries.person",
                "different_w2": "entries.person",
                "main_cleared": '"entries"."cleared" = TRUE',
                "w1_cleared": '"entries"."cleared" = TRUE',
                "w2_cleared": '"entries"."cleared" = TRUE',
                "w1_grade": """lower("entries"."grade") = lower('Blue')""",
                "w2_grade": """lower("entries"."grade") = lower('Blue')""",
                "o1": "count(*)",
                "review_w1": "all",
                "include0": """lower("rooms"."level_name") = lower('Blue')""",
            },
            width=1,
            root="entries",
            tables={"rooms", "entries"},
        )
        self.assertEqual(self.con.execute(sql).fetchall(), [(1,)])
        self.assertIn('JOIN "rooms"', sql.split("EXISTS (")[0])
        self.assertNotIn('"grade"', sql)
