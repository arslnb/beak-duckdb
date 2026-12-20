"""Observed count histograms on synthetic listening station metadata and logs."""

import unittest
from dataclasses import replace
from datetime import date

import duckdb

from beak.general.algebra import Field, InvalidPlan, bind
from beak.general.frequency import candidates
from beak.general.schema import Schema


class Choices:
    def __init__(self, rules):
        self.rules = rules

    def decide(self, state, tasks):
        votes = {}
        for k, (_, options) in tasks.items():
            answer = self.rules.get(k, next(iter(options)))
            if callable(answer):
                answer = next(key for key, label in options.items() if answer(label))
            if answer not in options:
                answer = next(key for key, label in options.items() if label == answer)
            votes[k] = {
                "choice": answer,
                "probabilities": {key: float(key == answer) for key in options},
            }
        return votes


class FrequencyTest(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect()
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE stations(network INTEGER, node INTEGER, zone VARCHAR, active BOOLEAN,
                                  PRIMARY KEY(network,node));
            CREATE TABLE signals(network INTEGER, node INTEGER, serial INTEGER PRIMARY KEY,
                                 band VARCHAR, note VARCHAR,
                                 FOREIGN KEY(network,node) REFERENCES stations(network,node));
            INSERT INTO stations VALUES
                (1,1,'North',true),(1,2,'North',true),(1,3,'North',true),(1,4,'North',false),
                (2,1,'South',true),(2,2,'South',true),(2,3,'South',true),(2,4,'South',true);
            INSERT INTO signals VALUES
                (1,1,1,'Red','regular'), (1,1,2,'Red','audit 4 TEST'),
                (1,1,3,'Red','test before audit'), (1,1,4,'Blue','regular'),
                (1,2,5,'Blue','audit test'), (1,4,6,'Red','regular'),
                (2,1,7,'Red','regular'), (2,2,8,'Blue','regular'),
                (2,3,9,'Blue','regular'), (2,3,10,'Blue','regular'),
                (2,3,11,'Red','regular'), (2,3,12,'Red','regular'),
                (2,4,13,'Blue','audit-test');
        """)
        self.schema = Schema.from_connection(self.db)
        self.question = "Histogram of qualifying signal counts for active stations, including zero. Exclude records with notes containing 'audit' followed by 'test'."

    def options(self, columns, *, root="signals", tables=None, question=None, **edits):
        question = question or self.question
        tables = tables or set(self.schema.tables)
        fields = {
            t + "_" + c: Field(t, c, kind)
            for t, cols in self.schema.tables.items()
            if t in tables
            for c, kind in cols.items()
        }
        rules = {
            "entity": "stations.network, stations.node",
            "source": "signals",
            "measure": "rows",
            "keep": "yes",
            "filter_stations_active": '"stations"."active" = TRUE',
            "filter_signals_note": lambda sql: sql.startswith("NOT (") and "%audit%test%" in sql,
            "s1": "1asc",
            "s2": "2asc",
            **{f"out{i}": name for i, name in enumerate(columns, 1)},
            **edits,
        }
        return candidates(
            Choices(rules),
            self.schema,
            root,
            self.schema.trees(root, tables),
            fields,
            question,
            question,
            {"width": str(len(columns))},
            date(2025, 5, 1),
        )

    def query(self, *args, **kwargs):
        [self.sql] = bind(self.schema, self.options(*args, **kwargs))
        return self.db.execute(self.sql).fetchall()

    def test_missing_and_fully_excluded_children_share_zero_bin(self):
        # Two stations have only excluded signals. A third has no signals.
        for root in ("stations", "signals"):
            with self.subTest(root=root):
                self.assertEqual(
                    self.query(["size", "frequency"], root=root), [(0, 3), (1, 2), (3, 1), (4, 1)]
                )
                self.assertIn("LEFT JOIN", self.sql)
                self.assertIn("FILTER (WHERE", self.sql)
                self.assertIn("LIKE", self.sql)

    def test_repeated_frequency_vote_preserves_the_required_two_axes(self):
        self.assertEqual(
            self.query(["size", "frequency", "frequency"]), self.query(["size", "frequency"])
        )

    def test_group_label_is_not_entity_identity(self):
        rows = self.query(["stations.zone", "size", "frequency", "fraction"])
        self.assertEqual(
            rows,
            [
                ("North", 0, 2, 2 / 3),
                ("North", 3, 1, 1 / 3),
                ("South", 0, 1, 0.25),
                ("South", 1, 2, 0.5),
                ("South", 4, 1, 0.25),
            ],
        )

    def test_composite_key_may_include_a_grouping_field(self):
        rows = self.query(["stations.network", "size", "frequency"])
        self.assertEqual(rows, [(1, 0, 2), (1, 3, 1), (2, 0, 1), (2, 1, 2), (2, 4, 1)])

    def test_positive_only_and_distinct_event_attribute(self):
        rows = self.query(["size", "frequency"], measure="unique_signals_band", keep="no")
        self.assertEqual(rows, [(1, 2), (2, 2)])
        self.assertIn("count(DISTINCT", self.sql)

    def test_order_and_limit_apply_to_bins(self):
        rows = self.query(
            ["frequency", "size"],
            question=self.question + " Top 2 bins by frequency then size descending.",
            s1="1desc",
            s2="2desc",
            limit="n0",
        )
        self.assertEqual(rows, [(3, 0), (2, 1)])

    def test_bin_width_is_applied_to_counts(self):
        rows = self.query(
            ["size", "frequency"], question=self.question + " Use bins of width 2.", bin="width"
        )
        self.assertEqual(rows, [(0, 5), (2, 1), (4, 1)])

    def test_log_only_foreign_key_and_implicit_histogram(self):
        rows = self.query(
            ["size", "frequency"],
            tables={"signals"},
            entity="signals.network, signals.node",
            keep="no",
            question="For each distinct number of signals, how many stations have that many?",
            filter_signals_note="none",
        )
        self.assertEqual(rows, [(1, 5), (4, 2)])

    def test_restriction_on_intermediate_events_preserves_empty_entities(self):
        self.db.execute("""
            CREATE TABLE details(signal INTEGER REFERENCES signals(serial), ok BOOLEAN);
            INSERT INTO details VALUES (1,true),(1,true),(2,true),(3,false),(6,true),(7,true);
        """)
        self.schema = Schema.from_connection(self.db)
        rows = self.query(
            ["size", "frequency"],
            source="details",
            filter_details_ok='"details"."ok" = TRUE',
            question=self.question + " Count accepted details per station.",
        )
        self.assertEqual(rows, [(0, 5), (1, 1), (2, 1)])

    def test_distinct_lookup_values_require_a_terminal_record(self):
        self.db.execute("""
            CREATE TABLE details(signal INTEGER REFERENCES signals(serial));
            INSERT INTO details VALUES (1),(1),(2),(3),(6),(7);
        """)
        self.schema = Schema.from_connection(self.db)
        rows = self.query(
            ["size", "frequency"],
            source="details",
            measure="unique_signals_band",
            filter_signals_note="none",
            question="For each band count, how many active stations had details for that many distinct bands?",
        )
        self.assertEqual(rows, [(0, 5), (1, 2)])

    def test_unsafe_width_and_unknown_projection_rejected(self):
        plan, _ = next(self.options(["size", "frequency"]))
        for edits in [
            {"step": -1},
            {"step": "1; select 1"},
            {"outputs": ("size", "frequency", "bad")},
        ]:
            with self.subTest(edits=edits), self.assertRaises(InvalidPlan):
                replace(plan, **edits).sql()

    def test_no_choices_for_ordinary_counts(self):
        for question in (
            "Count signals by station.",
            "How many stations had no signals?",
            "For each station count signals and report number of different bands.",
            "Count signals where note is 'histogram'.",
            "Count signals per radio frequency.",
            "Count distinct signals per station, including zero.",
        ):
            with self.subTest(question=question):
                self.assertEqual(
                    list(
                        candidates(
                            None, self.schema, "signals", [[]], {"x": None}, "", question, {}, None
                        )
                    ),
                    [],
                )
