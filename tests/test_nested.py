"""Exercise the complete staged compiler on independent telemetry records."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, Output, Plan, bind
from beak.general.nested import _lookups, candidates
from beak.general.report import Report
from beak.general.schema import Edge, Schema
from beak.general.summaries import Summary


class Decisions:
    def __init__(self, picks):
        self.picks = picks
        self.calls = []

    def decide(self, state, tasks):
        self.calls.append(tasks)
        result = {}
        for name, (_, options) in tasks.items():
            selected = self.picks.get(name, next(iter(options)))
            if selected not in options:
                found = [k for k, label in options.items() if label == selected]
                if len(found) != 1:
                    raise AssertionError((name, selected, options))
                selected = found[0]
            result[name] = {"choice": selected, "probabilities": {selected: 1.0}}
        return result


class NestedTest(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE zones(id INT PRIMARY KEY, label VARCHAR);
            INSERT INTO zones VALUES (1, 'North'), (2, 'South');
            CREATE TABLE probes(id INT PRIMARY KEY, name VARCHAR, enabled BOOLEAN,
                                budget INT, current_zone INT REFERENCES zones(id));
            INSERT INTO probes VALUES (1,'A',true,500,1),(2,'B',false,1000,1),
                                      (3,'C',true,300,2),(4,'D',true,200,1);
            CREATE TABLE readings(probe INT REFERENCES probes(id), cycle INT,
                                  band VARCHAR, unit INT, signal DOUBLE);
            INSERT INTO readings VALUES
              (1,1,'x',1,50),(1,1,'x',2,50),(2,1,'x',1,10),
              (1,1,'y',1,20),(2,1,'y',1,25),(3,1,'y',1,180),
              (1,2,'x',1,20),(2,2,'x',1,60),(4,2,'x',1,5),(3,2,'x',1,15);
        """)
        self.schema = Schema.from_connection(self.db)
        self.fields = {
            f"{table}_{column}": Field(table, column, kind)
            for table, columns in self.schema.tables.items()
            for column, kind in columns.items()
        }
        self.peer = {
            "mode": "peer",
            "anchor": "readings",
            "keys": "3",
            "key1": "readings.probe",
            "key2": "readings.cycle",
            "key3": "readings.band",
            "measures": "1",
            "measure1": "readings.signal",
            "op1": "sum",
            "statistic": "avg",
            "comparison": "gt",
            "partition2": "yes",
            "partition3": "yes",
        }

    def propose(self, question, outputs, picks):
        self.client = Decisions(picks | {f"out{i}": v for i, v in enumerate(outputs, 1)})
        plans = candidates(
            self.client,
            self.schema,
            "readings",
            [[]],
            self.fields,
            question,
            question,
            {"width": str(len(outputs))},
            date(2025, 6, 1),
        )
        return bind(self.schema, plans)

    def test_compare_sums_before_current_attributes_filter(self):
        [sql] = self.propose(
            "Total signal per probe, cycle and band. For totals exceeding 120% of the cycle "
            "and band average, return the probe name, cycle, band, total and baseline. "
            "Keep only enabled probes currently in North. Sort by all columns.",
            [
                '"probes"."name"',
                '"qualified_groups"."k2_cycle"',
                '"qualified_groups"."k3_band"',
                '"qualified_groups"."m1_sum_signal"',
                '"qualified_groups"."peer_statistic"',
            ],
            self.peer
            | {
                "factor": "Number 120% (1.2) OF the reference",
                "late_probes_enabled": '"probes"."enabled" = TRUE',
                "late_zones_label": """lower("zones"."label") = lower('North')""",
                "all": "asc",
            },
        )
        self.assertEqual(self.db.execute(sql).fetchall(), [("A", 1, "x", 100, 55)])
        self.assertLess(sql.index("QUALIFY"), sql.index('JOIN "probes"'))
        self.assertTrue(sql.endswith("ORDER BY 1 ASC, 2 ASC, 3 ASC, 4 ASC, 5 ASC"))

    def test_threshold_then_peer_window_then_regroup(self):
        [sql] = self.propose(
            "Total signal per probe, cycle and band. Among totals of at least 20 keep those "
            "above the cycle and band average. By current zone, show zone, count and sum "
            "of the remaining totals, largest sum first.",
            ['"zones"."label"', "count(*)", 'sum("qualified_groups"."m1_sum_signal")'],
            self.peer
            | {
                "bound": '"grouped_1_readings"."m1_sum_signal" >= 20',
                "finish": "reduce",
                "s1": "3desc",
            },
        )
        self.assertEqual(self.db.execute(sql).fetchall(), [("South", 1, 180), ("North", 1, 60)])
        self.assertEqual(sql.count("GROUP BY"), 2)
        self.assertLess(sql.index("WHERE"), sql.index("QUALIFY"))

    def test_regroup_counts_parent_attribute_only_once(self):
        [sql] = self.propose(
            "For probes with at least two distinct units in cycle 1, show current zone, "
            "number of qualifying probes and total budget. Take the first 3 by zone.",
            ['"zones"."label"', "count(*)", 'sum("probes"."budget")'],
            {
                "mode": "threshold",
                "anchor": "readings",
                "keys": "1",
                "key1": "readings.probe",
                "measure1": "readings.unit",
                "op1": "unique",
                "where_readings_cycle": '"readings"."cycle" = 1',
                "bound": '"grouped_1_readings"."m1_unique_unit" >= 2',
                "finish": "reduce",
                "s1": "1asc",
                "limit": "3",
            },
        )
        self.assertEqual(self.db.execute(sql).fetchall(), [("North", 1, 500)])
        self.assertTrue(sql.endswith("ORDER BY 1 ASC\nLIMIT 3"))

    def test_independent_measure_controls_global_peer_population(self):
        [sql] = self.propose(
            "Among probes with at least two readings compare the total signal per probe "
            "to the global average of those totals. For probes above that average show "
            "the current zone, probe count and sum of their reading counts.",
            ['"zones"."label"', "count(*)", 'sum("qualified_groups"."m2_count_rows")'],
            self.peer
            | {
                "keys": "1",
                "measures": "2",
                "measure2": "rows",
                "op2": "count",
                "bound": '"grouped_1_readings"."m2_count_rows" >= 2',
                "finish": "reduce",
            },
        )
        # The one-reading probe must not lower the baseline and admit probe A.
        self.assertEqual(self.db.execute(sql).fetchall(), [("South", 1, 2)])
        self.assertIn("OVER ()", sql)

    def test_physical_names_cannot_shadow_intermediate_results(self):
        self.db.execute("CREATE TABLE qualified_groups(unused INT)")
        self.db.execute("CREATE TABLE grouped_1_readings(unused INT)")
        self.schema = Schema.from_connection(self.db)
        [sql] = self.propose(
            "Show probe keys with totals above the average probe total, lowest key first.",
            ['"qualified_groups_"."k1_probe"'],
            self.peer | {"keys": "1", "s1": "1asc"},
        )
        self.assertEqual(self.db.execute(sql).fetchall(), [(1,), (3,)])
        self.assertIn('"grouped_1_readings_"', sql)

    def test_partial_composite_key_has_no_lookup(self):
        schema = Schema(
            {
                "measurements": {"team": "INT", "device": "INT"},
                "devices": {"team": "INT", "slot": "INT", "owner": "VARCHAR"},
            },
            [Edge("measurements", "devices", (("team", "team"), ("device", "slot")), 1.0)],
            unique_keys={"devices": (("team", "slot"),)},
        )
        for n in (1, 2):
            outputs = tuple(
                Output(Field("measurements", k, "INTEGER")) for k in ("team", "device")[:n]
            ) + (Output(None, "count"),)
            source = Summary(
                "grouped", Report(Plan("measurements", (), outputs), (), False, (), False), n
            )
            paths = _lookups(schema, source, "filtered")
            if n == 1:
                self.assertFalse(paths)
            else:
                self.assertEqual(
                    paths["devices"][0][0].pairs, (("k1_team", "team"), ("k2_device", "slot"))
                )

    def test_no_guess_for_missing_threshold_or_a_peer_group_of_one(self):
        question = "Find probes whose totals exceed a threshold."
        self.assertFalse(self.propose(question, ["count(*)"], self.peer | {"mode": "threshold"}))
        self.assertFalse(self.propose(question, ["count(*)"], self.peer | {"partition1": "yes"}))
        self.assertFalse(self.propose("Show total signal by cycle.", ["count(*)"], {}))
        self.assertFalse(self.client.calls)
