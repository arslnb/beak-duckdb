"""Arithmetic choices executed against an independent materials ledger."""

import unittest
from datetime import date
from decimal import Decimal

import duckdb

from beak.general.algebra import Field, InvalidPlan, Output, Plan, bind
from beak.general.formulas import Formula, Measure, candidates
from beak.general.report import Report
from beak.general.schema import Schema


class Choices:
    def __init__(self, **bindings):
        self.bindings = bindings

    def decide(self, state, tasks):
        votes = {}
        for key, (_, options) in tasks.items():
            chosen = self.bindings.get(key, next(iter(options)))
            if chosen not in options:
                chosen = next(k for k, desc in options.items() if desc == chosen)
            votes[key] = {"choice": chosen, "probabilities": {chosen: 1.0}}
        return votes


class FormulaTests(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE batches(material VARCHAR,mass INTEGER,purity DECIMAL(8,3),
                certified BOOLEAN,base_fee DECIMAL(10,2),rebate DECIMAL(5,3),levy DECIMAL(5,3));
            INSERT INTO batches VALUES
                ('Clay',3,0.8,true,100,0.1,0.2),
                ('Clay',1,0.4,false,50,0.2,0.1),
                ('Glass',2,1.0,false,60,0,0.5)
        """)
        self.schema = Schema.from_connection(self.con)
        self.fields = {c: Field("batches", c, t) for c, t in self.schema.tables["batches"].items()}

    def query(self, question, width=2, **choices):
        client = Choices(kind1="key", x1="material", s1="1asc", **choices)
        options = candidates(
            client,
            self.schema,
            "batches",
            [[]],
            self.fields,
            question,
            question,
            {"width": str(width), "sorts": "1"},
            date(2023, 1, 1),
        )
        [sql] = bind(self.schema, options)
        return self.con.execute(sql).fetchall()

    def test_spread_within_groups(self):
        rows = self.query(
            "Spread of mass by material",
            kind2="difference",
            x2="mass",
            y2="mass",
            aop2="max",
            bop2="min",
        )
        self.assertEqual(rows, [("Clay", 2), ("Glass", 0)])

    def test_weighted_average_and_zero_weight(self):
        self.con.execute("INSERT INTO batches VALUES ('Wood',0,1,NULL,0,0,0)")
        rows = self.query(
            "Show mass-weighted purity by material.", kind2="weighted", x2="purity", weight2="mass"
        )
        self.assertEqual(rows, [("Clay", 0.7), ("Glass", 1.0), ("Wood", None)])

    def test_tied_winners_use_unrounded_formula_and_keep_display_order(self):
        self.con.execute("""
            INSERT INTO batches VALUES
                ('Quartz',1,1,true,50,0,0), ('Sand',1,0.999,true,50,0,0)
        """)
        rows = self.query(
            "Show materials tied for first place by highest mass-weighted purity. "
            "Round to two decimal places and order by material.",
            kind2="weighted",
            x2="purity",
            weight2="mass",
            digits2="2",
            limit="one",
        )
        self.assertEqual(rows, [("Glass", 1.0), ("Quartz", 1.0)])

    def test_competition_places_are_not_precision_instructions(self):
        self.con.execute("INSERT INTO batches VALUES ('Rock',3,0.701,true,40,0,0)")
        rows = self.query(
            "Include every material tied for first place by lowest weighted purity.",
            kind2="weighted",
            x2="purity",
            weight2="mass",
            digits2="2",
        )
        self.assertEqual(rows, [("Clay", 0.7)])

    def test_cutoff_includes_all_tied_groups_for_selected_measure(self):
        self.con.execute("""
            INSERT INTO batches VALUES
                ('Quartz',1,0.999,true,50,0,0), ('Sand',1,0.999,true,50,0,0)
        """)
        rows = self.query(
            "Show material, total mass and weighted purity for the bottom two materials "
            "by weighted purity with ties. Order by material.",
            3,
            kind2="value",
            x2="mass",
            aop2="sum",
            kind3="weighted",
            x3="purity",
            weight3="mass",
            score="3",
            places="2",
        )
        self.assertEqual(rows, [("Clay", 4, 0.7), ("Quartz", 1, 0.999), ("Sand", 1, 0.999)])

    def test_nested_adjustment_before_aggregation(self):
        rows = self.query(
            "For each material total base fees after rebates plus levy.",
            kind2="value",
            x2="base_fee",
            aop2="sum",
            arow2="net",
            a2_0="rebate",
            a2_1="levy",
        )
        self.assertEqual(rows, [("Clay", 152), ("Glass", 90)])

    def test_percentage_of_matching_records_beside_count(self):
        rows = self.query(
            "Report each material, count and percentage of certified batches.",
            3,
            kind2="value",
            x2="rows",
            kind3="rate",
            x3="certified",
            aop3="rows",
            pct3="yes",
            awhen3='"batches"."certified" = TRUE',
        )
        self.assertEqual(rows, [("Clay", 2, 50), ("Glass", 1, 0)])

    def test_conditional_amount_share_and_precision(self):
        rows = self.query(
            "Show percentage of fees from certified batches to two decimals by material.",
            kind2="rate",
            x2="base_fee",
            aop2="sum",
            arow2="plain",
            pct2="yes",
            digits2="2",
            awhen2='"batches"."certified" = TRUE',
        )
        self.assertEqual(rows, [("Clay", 66.67), ("Glass", 0)])

    def test_group_share_respects_global_filter(self):
        rows = self.query(
            "Show each material's share of total mass for uncertified batches.",
            kind2="share",
            x2="mass",
            aop2="sum",
            arow2="plain",
            where_certified='"batches"."certified" = FALSE',
        )
        self.assertEqual(rows, [("Clay", 1 / 3), ("Glass", 2 / 3)])

    def test_ratio_uses_independent_reductions(self):
        rows = self.query(
            "Give the ratio of total mass to maximum fee for each material.",
            kind2="ratio",
            x2="mass",
            y2="base_fee",
            aop2="sum",
            bop2="max",
            arow2="plain",
            brow2="plain",
        )
        self.assertEqual(rows, [("Clay", 0.04), ("Glass", 2 / 60)])

    def test_sum_of_differences_precedes_aggregation(self):
        rows = self.query(
            "For each material, sum (base fee minus rebate) multiplied by mass.",
            kind2="value",
            x2="base_fee",
            aop2="sum",
            arow2="spread",
            a2_0="rebate",
            a2_1="mass",
        )
        self.assertEqual(rows, [("Clay", Decimal("349.5")), ("Glass", Decimal(120))])

    def test_percentage_change_between_aggregates(self):
        fee = self.fields["base_fee"]
        value = Formula("change", Measure(fee, "max"), Measure(fee, "min"), percent=True)
        report = Report(
            Plan("batches", (), (Output(self.fields["material"]), value), order=((1, False),)),
            (),
            False,
            (),
            False,
        )
        [sql] = bind(self.schema, [(report, {})])
        self.assertEqual(self.con.execute(sql).fetchall(), [("Clay", 100), ("Glass", 0)])

    def test_invalid_calculation_rejected(self):
        mass = self.fields["mass"]
        for formula in (
            Formula("rate", Measure(None, "count")),
            Formula("ratio", Measure(mass, "sum")),
            Formula("share", Measure(mass, "raw")),
            Formula("value", Measure(mass, "sum", (("mul", self.fields["material"]),))),
            Formula("value", Measure(mass, "sum", (("anything", mass),))),
            Formula("value", Measure(mass, "not_a_function")),
            Formula("value", Measure(mass, "sum"), digits=-1),
        ):
            with self.subTest(formula=formula), self.assertRaises(InvalidPlan):
                formula.expr()

    def test_unrelated_request_skips_calls(self):
        self.assertEqual(
            list(
                candidates(
                    None,
                    self.schema,
                    "batches",
                    [[]],
                    self.fields,
                    "List batch labels",
                    "List batch labels",
                    {},
                    date.today(),
                )
            ),
            [],
        )
