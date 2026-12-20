"""Peer distribution choices on wind-tunnel trials with repeated observations."""

import unittest
from dataclasses import replace
from datetime import date

import duckdb

from beak.general.algebra import Field, InvalidPlan, bind
from beak.general.literals import Literal
from beak.general.peers import Adjustment, Bound, candidates
from beak.general.schema import Schema


class Pick:
    def __init__(self, rules):
        self.rules = rules

    def decide(self, state, tasks):
        votes = {}
        for key, (_, options) in tasks.items():
            k = self.rules.get(key, next(iter(options)))
            if k not in options:
                k = next((v for v, label in options.items() if label == k), None)
                if k is None:
                    raise AssertionError(f"Missing option for {key}: {self.rules[key]}")
            votes[key] = {"choice": k, "probabilities": {v: float(v == k) for v in options}}
        return votes


SITE = '"tunnels"."site"'
TRIAL = '"readings"."trial"'
BAND = '"readings"."band"'


class PeerTest(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect()
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE tunnels(id INTEGER PRIMARY KEY, site VARCHAR);
            CREATE TABLE readings(tunnel_id INTEGER REFERENCES tunnels(id), trial INTEGER,
                                  band VARCHAR, drag INTEGER, accepted BOOLEAN);
            INSERT INTO tunnels VALUES (1, 'A'), (2, 'B'), (3, 'C'), (4, 'D');
            INSERT INTO readings VALUES
             (1,11,'high',6,true),(1,11,'high',4,true),(1,12,'high',6,true),
             (1,13,'low',3,true),(1,14,'low',NULL,true),(1,13,'low',900,false),
             (2,21,'high',50,true),(2,22,'low',50,true),(2,23,'low',0,true),
             (3,31,'low',0,true),(3,32,'low',0,true),(3,33,'low',0,true),
             (4,41,'low',11,true);
        """)
        self.schema = Schema.from_connection(self.db)
        self.fields = {
            c: Field(t, c, k) for t, cols in self.schema.tables.items() for c, k in cols.items()
        }

    def options(self, question, columns, **edits):
        rules = {
            "mode": "detail",
            "metric": "readings.drag",
            "op": "sum",
            "entity": TRIAL,
            "parent": SITE,
            "reference": "avg",
            "comparison": "gt",
            "where_accepted": '"readings"."accepted" = TRUE',
            "s1": "1asc",
            "s2": "2asc",
            **{f"out{i}": key for i, key in enumerate(columns, 1)},
            **edits,
        }
        return candidates(
            Pick(rules),
            self.schema,
            "readings",
            self.schema.trees("readings", set(self.schema.tables)),
            self.fields,
            question,
            question,
            {"width": str(len(columns)), "sorts": "2"},
            date(2025, 2, 1),
        )

    def query(self, *args, **kwargs):
        [sql] = bind(self.schema, self.options(*args, **kwargs))
        return self.db.execute(sql).fetchall()

    def test_wide_report_preserves_the_compared_group_grain(self):
        labels = []
        for i in range(8):
            name = f"label{i}"
            self.db.execute(f"ALTER TABLE readings ADD COLUMN {name} INTEGER DEFAULT {i}")
            self.fields[name] = Field("readings", name, "INTEGER")
            labels.append(f'"readings"."{name}"')
        self.schema = Schema.from_connection(self.db)
        rows = self.query(
            "List sites, trial numbers and all labels with total accepted drag above the site mean.",
            [SITE, TRIAL, *labels, "value"],
        )
        self.assertEqual(
            rows,
            [(s, t, *range(8), x) for s, t, x in [("A", 11, 10), ("B", 21, 50), ("B", 22, 50)]],
        )

    def test_relative_cutoff_and_rank_by_trial_total_with_ties(self):
        self.assertEqual(
            self.query(
                "Per site show the top accepted trial totals more than 20% above the site average. Include ties.",
                [SITE, TRIAL, "value", "cutoff", "position"],
                shift="a1",
                places="one",
                rank="rank",
            ),
            [("A", 11, 10, 7.6, 1), ("B", 21, 50, 40.0, 1), ("B", 22, 50, 40.0, 1)],
        )

    def test_parent_count_and_passing_count_are_separate(self):
        self.assertEqual(
            self.query(
                "Sites with at least 3 trials and at least 2 above 120% of average accepted trial total",
                [SITE, "members", "matches", "matched_sum"],
                mode="summary",
                shift="a0",
                size="Total parent member count >= 3",
                having="Count passing >= 2",
            ),
            [("B", 3, 2, 100)],
        )

    def test_global_limit_applies_after_per_site_selection(self):
        rows = self.query(
            "Take the highest accepted trial total per site above average, breaking ties by trial. "
            "Return only the highest of those winners.",
            [SITE, TRIAL, "value"],
            places="one",
            rank="row_number",
            limit="one",
            s1="3desc",
            s2="2asc",
        )
        self.assertEqual(rows, [("B", 21, 50)])

    def test_percentage_preserves_zero_matches_and_null_denominators(self):
        rows = self.query(
            "Per site, percentage of trials above average accepted total, rounded to 2 decimals",
            [SITE, "members", "known", "matches", "percent", "valid_percent"],
            mode="summary",
            round="2",
        )
        self.assertEqual(
            rows,
            [
                ("A", 4, 3, 1, 25, 33.33),
                ("B", 3, 3, 2, 66.67, 66.67),
                ("C", 3, 3, 0, 0, 0),
                ("D", 1, 1, 0, 0, 0),
            ],
        )

    def test_filter_by_passing_fraction(self):
        rows = self.query(
            "Show sites with at least 30% of trials above the site mean accepted total",
            [SITE, "matches"],
            mode="summary",
            having="Fraction passing >= 0.30",
        )
        self.assertEqual(rows, [("B", 2)])

    def test_leave_one_out_and_shift_excludes_singleton(self):
        rows = self.query(
            "Show trials at least 5 units above the mean accepted total of other trials at the site",
            [SITE, TRIAL, "baseline", "difference"],
            comparison="ge",
            exclude="yes",
            shift="Reference plus 5 units",
        )
        self.assertEqual(rows, [("A", 11, 4.5, 5.5), ("B", 21, 25, 25), ("B", 22, 25, 25)])

    def test_continuous_percentile_of_summaries(self):
        rows = self.query(
            "Which trial totals exceed their site's 75th percentile?",
            [SITE, TRIAL, "value", "baseline"],
            reference="Continuous quantile 0.75",
        )
        self.assertEqual(rows, [("A", 11, 10, 8)])

    def test_share_of_parent_total_has_its_own_parent_threshold(self):
        rows = self.query(
            "For sites with total drag at least 15, show trials exceeding 40% of accepted "
            "site total, with their percentage rounded to 2 decimals.",
            [SITE, TRIAL, "value", "percent"],
            reference="sum",
            shift="Number 40% (0.4) OF the reference",
            size="Parent sum >= 15",
            round="2",
        )
        self.assertEqual(rows, [("A", 11, 10, 52.63), ("B", 21, 50, 50), ("B", 22, 50, 50)])

    def test_hidden_entity_key_for_count_of_counts(self):
        rows = self.query(
            "For each site, count trials with more accepted readings than the median trial.",
            [SITE, "matches"],
            mode="summary",
            reference="median",
            metric="rows",
            op="count",
        )
        self.assertEqual(rows, [("A", 1), ("B", 0), ("C", 0), ("D", 0)])

    def test_raw_observations_by_two_dimensions(self):
        rows = self.query(
            "Show accepted readings above the site and band mean including the mean",
            [SITE, TRIAL, '"readings"."drag"', "baseline"],
            op="raw",
            parent2=BAND,
        )
        self.assertEqual(rows, [("A", 11, 6, 16 / 3), ("A", 12, 6, 16 / 3), ("B", 22, 50, 25)])

    def test_deviations_and_undefined_z_scores(self):
        rows = self.query(
            "Show accepted trial totals more than one population standard deviation above their site's average.",
            [SITE, TRIAL],
            shift="Reference plus 1 standard deviations",
        )
        self.assertEqual(rows, [("A", 11)])
        rows = self.query(
            "Return z-scores for all trials based on accepted totals by site.",
            [SITE, TRIAL, "z"],
            comparison="none",
        )
        self.assertEqual(
            rows[-4:], [("C", 31, None), ("C", 32, None), ("C", 33, None), ("D", 41, None)]
        )

    def test_reject_unknown_operators_and_malformed_numbers(self):
        plan, _ = next(self.options("Which trials are above site average?", [SITE, TRIAL]))
        unsafe = Literal("bad", "number", "1 OR TRUE")
        for edits in [
            {"comparison": "bad"},
            {"statistic": "unknown"},
            {"statistic": unsafe},
            {"adjustment": Adjustment("scale", unsafe)},
            {"parent_bound": Bound("known", "gt", unsafe)},
        ]:
            with self.subTest(edits=edits), self.assertRaises(InvalidPlan):
                replace(plan, **edits).sql()

    def test_ordinary_requests_skip_without_any_client(self):
        for question in (
            "Average drag by site",
            "Show all readings above 10",
            "Show sites with a total above 10",
            "Show the highest accepted reading",
        ):
            self.assertEqual(
                list(
                    candidates(
                        None,
                        self.schema,
                        "readings",
                        [[]],
                        self.fields,
                        question,
                        question,
                        {},
                        None,
                    )
                ),
                [],
            )

    def test_event_multiplicity_does_not_reweight_all_entity_average(self):
        self.db.execute("""
            ALTER TABLE tunnels ADD COLUMN length_m INTEGER;
            UPDATE tunnels SET length_m = id * 10;
            INSERT INTO tunnels VALUES (5, 'E', 80);
        """)
        self.schema = Schema.from_connection(self.db)
        self.fields["length_m"] = Field("tunnels", "length_m", "INTEGER")
        cols = [SITE, "value", "baseline", "members"]
        args = {"metric": "tunnels.length_m", "op": "raw", "parent": "all", "population": "full"}
        question = "Show accepted readings above the average length of all tunnels"
        self.assertEqual(self.query(question, cols, **args), [("D", 40, 36, 5)])
        args["population"] = "observed"
        self.assertEqual(
            self.query(question, cols, **args), [("C", 30, 20, 12)] * 3 + [("D", 40, 20, 12)]
        )

    def test_reference_matches_null_partitions_without_duplicating_events(self):
        self.db.execute("""
            ALTER TABLE tunnels ADD COLUMN length_m INTEGER;
            UPDATE tunnels SET length_m = id * 10, site=NULL;
            INSERT INTO tunnels VALUES (5, NULL, 80);
        """)
        self.schema = Schema.from_connection(self.db)
        self.fields["length_m"] = Field("tunnels", "length_m", "INTEGER")
        self.assertEqual(
            self.query(
                "For each site count readings exceeding average length over all tunnels",
                [SITE, "matches", "members"],
                metric="tunnels.length_m",
                op="raw",
                mode="summary",
                population="full",
            ),
            [(None, 1, 12)],
        )
