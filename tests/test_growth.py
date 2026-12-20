"""Two-period aggregate comparisons over synthetic independent observation streams."""

import unittest
from datetime import date

import duckdb

from beak.general import Schema, growth
from beak.general.algebra import Field, bind


class Choices:
    def __init__(self, answers):
        self.answers = answers

    def decide(self, state, tasks):
        result = {}
        for k, (_, opts) in tasks.items():
            choice = self.answers.get(k, next(iter(opts)))
            if choice not in opts:
                choice = next(o for o, v in opts.items() if v == choice)
            result[k] = {"choice": choice, "probabilities": {choice: 1.0}}
        return result


class GrowthTests(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE plots(area VARCHAR, slot INT, title VARCHAR, PRIMARY KEY(area,slot));
            INSERT INTO plots VALUES ('A',1,'Twin'),('B',1,'Twin'),('A',2,'Zero'),('B',2,'Negative'),
                ('A',3,'Null'),('B',3,'Missing');
            CREATE TABLE biomass(zone VARCHAR, site INT, observed DATE, grams INT, waste INT, accepted BOOLEAN,
                FOREIGN KEY(zone,site) REFERENCES plots(area,slot));
            INSERT INTO biomass VALUES
                ('A',1,'2030-01-01',5,1,true),('A',1,'2030-01-01',5,1,true),('A',1,'2031-01-08',20,2,true),
                ('A',1,'2030-01-31',100,5,false),
                ('B',1,'2030-01-03',10,2,true),('B',1,'2031-01-03',11,1,true),
                ('A',2,'2030-03-01',0,0,true),('A',2,'2031-03-01',10,0,true),
                ('B',2,'2030-01-01',-10,0,true),('B',2,'2031-01-01',-20,0,true),
                ('A',3,'2030-01-01',NULL,0,true),('A',3,'2031-01-01',10,0,true),
                ('B',3,'2030-01-01',2,0,true),('B',3,'2031-01-01',10,0,true);
            CREATE TABLE rainfall(region VARCHAR, position_id INT, year_num INT, month_num INT, mm INT,
                FOREIGN KEY(region,position_id) REFERENCES plots(area,slot));
            INSERT INTO rainfall VALUES
                ('A',1,2030,1,100),('A',1,2031,1,70),('A',1,2031,1,80),
                ('B',1,2030,1,10),('B',1,2031,1,12),('A',2,2030,3,1),('A',2,2031,3,2),
                ('B',2,2030,1,10),('B',2,2031,1,15),('A',3,2030,1,10),('A',3,2031,1,12),
                ('B',3,2030,1,10)
        """)
        self.picks = {
            "layout": "list",
            "use0": "yes",
            "use1": "yes",
            "op0": "sum",
            "op1": "sum",
            "x0": "grams",
            "x1": "mm",
            "filter_accepted": '"biomass"."accepted" = TRUE',
            "test0": "0_gt_1",
            "out0": "title",
            "s1": "1asc",
        }

    def plans(self, q, width=1, **picks):
        schema = Schema.from_connection(self.db)
        fields = {k: Field(t, k, v) for t, cols in schema.tables.items() for k, v in cols.items()}
        plans = growth.candidates(
            Choices(self.picks | picks),
            schema,
            "biomass",
            schema.trees("biomass", set(schema.tables)),
            fields,
            q,
            q,
            {"width": str(width)},
            date.today(),
        )
        return bind(schema, plans)

    def query(self, *args, **kwargs):
        [sql] = self.plans(*args, **kwargs)
        return self.db.execute(sql).fetchall()

    def test_relative_rates_are_computed_after_independent_sums(self):
        rows = self.query(
            "Which plots grew faster in accepted biomass than rainfall from 2030 to 2031? Show title, starting biomass, ending biomass, growth percentage, rainfall factor.",
            5,
            out1="base0",
            out2="current0",
            out3="pct0",
            out4="factor1",
        )
        self.assertEqual(rows, [("Twin", 10, 20, 100, 1.5)])

    def test_hidden_identity_preserves_same_named_entities(self):
        rows = self.query(
            "Compare growth in accepted biomass and rainfall from 2030 to 2031 by plot. Show title and both rates.",
            3,
            test0="no",
            out1="growth0",
            out2="growth1",
            s2="2asc",
        )
        self.assertEqual(rows, [("Twin", 0.1, 0.2), ("Twin", 1.0, 0.5)])

    def test_baseline_policy_and_missing_values(self):
        q = "Count plots where growth in accepted biomass exceeds rainfall growth in 2030 versus 2031."
        self.assertEqual(self.query(q, layout="count", baseline="positive"), [(1,)])
        self.assertEqual(self.query(q, layout="count", baseline="nonzero"), [(2,)])
        self.assertEqual(self.query(q, layout="count", baseline="present", basis="delta"), [(1,)])

    def test_three_sources_and_repeated_months(self):
        self.db.execute("""
            CREATE TABLE sunlight(block VARCHAR, number INT, logged TIMESTAMP, hours INT,
                FOREIGN KEY(block,number) REFERENCES plots(area,slot));
            INSERT INTO sunlight VALUES ('A',1,'2030-01-02',10),('A',1,'2031-01-15',22),('A',1,'2030-06-01',80);
        """)
        rows = self.query(
            "Compare growth of usable biomass, rainfall and sunlight in January and February in 2030 and 2031.",
            4,
            use2="yes",
            op2="sum",
            x2="hours",
            calc0="sub",
            arg0_0="waste",
            test1="0_gt_2",
            out1="pct0",
            out2="pct1",
            out3="pct2",
        )
        self.assertEqual(rows, [("Twin", 125, 50, 120)])

    def test_missing_events_are_not_zero_count_activity(self):
        rows = self.query(
            "Compare percentage growth in accepted biomass and rainfall record counts in 2030 and 2031.",
            3,
            op0="rows",
            op1="rows",
            test0="no",
            out0="title",
            out1="base1",
            out2="current1",
            s2="3asc",
        )
        self.assertEqual(
            rows,
            [("Negative", 1, 1), ("Null", 1, 1), ("Twin", 1, 1), ("Twin", 1, 2), ("Zero", 1, 1)],
        )

    def test_ordinary_and_single_period_requests_do_not_call_client(self):
        schema = Schema.from_connection(self.db)
        fields = {k: Field(t, k, v) for t, cols in schema.tables.items() for k, v in cols.items()}
        for q in (
            "Sum observations for 2030 and 2031.",
            "Which plot has the highest growth in 2031?",
        ):
            self.assertFalse(
                list(
                    growth.candidates(
                        None,
                        schema,
                        "biomass",
                        schema.trees("biomass", set(schema.tables)),
                        fields,
                        q,
                        q,
                        {"width": "1"},
                        date.today(),
                    )
                )
            )

    def test_same_date_lookup_is_bound_in_both_sources(self):
        self.db.execute("""
            CREATE TABLE depots (depot INT PRIMARY KEY, name VARCHAR);
            CREATE TABLE days (day_id INT PRIMARY KEY, stamp DATE);
            CREATE TABLE bikes (source INT REFERENCES depots(depot), start_day INT REFERENCES days(day_id), rides INT);
            CREATE TABLE trains (place INT REFERENCES depots(depot), first_day INT REFERENCES days(day_id), trips INT);
            INSERT INTO depots VALUES (1,'Maple');
            INSERT INTO days VALUES (1,'2030-08-31'),(2,'2031-01-01');
            INSERT INTO bikes VALUES (1,1,3),(1,2,12);
            INSERT INTO trains VALUES (1,1,7),(1,2,14);
        """)
        schema = Schema.from_connection(self.db)
        tables = {"depots", "days", "bikes", "trains"}
        fields = {k: Field(t, k, v) for t in tables for k, v in schema.tables[t].items()}
        q = "Compare growth from 2030 through 2031, listing depot names where bike rides grew faster than train trips."
        decisions = self.picks | {
            "key": "depots.depot",
            "out0": "name",
            "x0": "rides",
            "x1": "trips",
        }
        plans = growth.candidates(
            Choices(decisions),
            schema,
            "bikes",
            schema.trees("bikes", tables),
            fields,
            q,
            q,
            {"width": "1"},
            date.today(),
        )
        [sql] = bind(schema, plans)
        self.assertEqual(self.db.execute(sql).fetchall(), [("Maple",)])

    def test_no_source_time_axis_is_not_a_comparison(self):
        schema = Schema.from_connection(self.db)
        fields = {
            k: Field(t, k, v)
            for t, cols in schema.tables.items()
            for k, v in cols.items()
            if k != "observed"
        }
        q = "Compare growth by plot from 2030 to 2031."
        plans = growth.candidates(
            None,
            schema,
            "biomass",
            schema.trees("biomass", set(schema.tables)),
            fields,
            q,
            q,
            {"width": "1"},
            date.today(),
        )
        self.assertFalse(list(plans))
