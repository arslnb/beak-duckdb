"""Run bounded expression choices against a synthetic scheduling database."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, bind
from beak.general.report import candidates
from beak.general.schema import Schema


class Picks:
    """Choose only offered options, by key or visible label, without a provider."""

    def __init__(self, choices):
        self.choices = choices

    def decide(self, state, tasks):
        answers = {}
        for key, (_, options) in tasks.items():
            # A predicate is chosen once, then assigned a scope in a later batch.
            slot = "scope_" + key if "where" in options else key
            wanted = self.choices.get(slot)
            if wanted is None:
                wanted = next(k for k in ("none", "stop", "no", "inner") if k in options)
            if wanted not in options:
                matches = [k for k, label in options.items() if label == wanted]
                if not matches:
                    raise AssertionError(f"{slot} did not offer {wanted!r}")
                wanted = matches[0]
            answers[key] = {
                "choice": wanted,
                "probabilities": {k: float(k == wanted) for k in options},
            }
        return answers


class ExpressionSearch(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect(":memory:", config={"threads": 1})
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE halls (code VARCHAR PRIMARY KEY);
            INSERT INTO halls VALUES ('A'), ('B'), ('C'), ('D');
            CREATE TABLE shifts (
                hall VARCHAR REFERENCES halls(code), ticket INTEGER,
                opens DATE, closes DATE, price INTEGER, evening BOOLEAN
            );
            INSERT INTO shifts VALUES
                ('A', 17, '2032-01-01', '2032-01-03', 4, true),
                ('A', 22, '2032-06-30', '2032-07-03', 7, false),
                ('A', 14, '2032-07-01', '2032-07-02', 7, true),
                ('A', 30, '2033-01-01', NULL, 7, false),
                ('B', 45, '2032-12-31', '2033-01-04', 0, true),
                ('B', 33, '2032-02-29', NULL, NULL, false),
                ('C', 11, '2031-12-31', '2032-01-06', 6, false)
        """)
        self.schema = Schema.from_connection(self.con)

    def results(self, question, outputs, *, include_halls=False, **choices):
        tables = {"shifts", "halls"} if include_halls else {"shifts"}
        fields = {
            col: Field(table, col, kind)
            for table, columns in self.schema.tables.items()
            if table in tables
            for col, kind in columns.items()
        }
        picks = {f"o{i}": col for i, col in enumerate(outputs, 1)}
        proposals = candidates(
            Picks({"layout": "groups", "s1": "1asc", **picks, **choices}),
            self.schema,
            "shifts",
            self.schema.trees("shifts", tables),
            fields,
            question,
            question,
            {"width": len(outputs), "sorts": 2},
            date(2048, 11, 10),
        )
        queries = bind(self.schema, proposals)
        self.assertTrue(queries, "No generated query bound to the empty schema")
        return self.con.execute(next(iter(queries))).fetchall()

    def test_split_month_filter_applies_both_components(self):
        self.con.execute("""
            ALTER TABLE shifts ADD COLUMN sale_year INTEGER;
            ALTER TABLE shifts ADD COLUMN sale_month INTEGER;
            UPDATE shifts SET sale_year = year(opens), sale_month = month(opens)
        """)
        self.schema = Schema.from_connection(self.con)
        rows = self.results(
            "Total prices per hall from December 2032 through January 2033",
            ['"shifts"."hall"', 'sum("shifts"."price")'],
            psale_year="v0",
            scope_psale_year="where",
        )
        self.assertEqual(rows, [("A", 7), ("B", 0)])

    def test_half_years_share_reporting_year_but_not_boundary_days(self):
        rows = self.results(
            "For shifts opening in 2032, total prices per hall in the first half and second half. Show zero for missing totals.",
            ['"shifts"."hall"', 'sum("shifts"."price")', 'sum("shifts"."price")'],
            popens="""("shifts"."opens" >= DATE '2032-01-01' AND "shifts"."opens" < DATE '2033-01-01')""",
            scope_popens="where",
            local2="""("shifts"."opens" >= DATE '2032-01-01' AND "shifts"."opens" < DATE '2032-07-01')""",
            local3="""("shifts"."opens" >= DATE '2032-07-01' AND "shifts"."opens" < DATE '2033-01-01')""",
            zero="yes",
        )
        self.assertEqual(rows, [("A", 11, 7), ("B", 0, 0)])

    def test_qualify_breaks_ties_then_orders_the_display_independently(self):
        rows = self.results(
            "For each hall pick the two most expensive shifts, breaking ties by lowest ticket. Show hall then ticket, sorted by hall and descending ticket.",
            ['"shifts"."hall"', '"shifts"."ticket"'],
            layout="rank",
            part="hall",
            r1="pricedesc",
            r2="ticketasc",
            limit="Limit to 2",
            s2="2desc",
        )
        self.assertEqual(rows, [("A", 22), ("A", 14), ("B", 45), ("B", 33), ("C", 11)])

    def test_zero_price_does_not_mean_missing_price(self):
        rows = self.results(
            "For each hall count shifts with a missing price and count those with a zero price.",
            ['"shifts"."hall"', "count(*)", "count(*)"],
            local2='"shifts"."price" IS NULL',
            local3='"shifts"."price" = 0',
        )
        self.assertEqual(rows, [("A", 0, 0), ("B", 1, 1), ("C", 0, 0)])

    def test_condition_applies_to_measure_and_preserves_unbooked_hall(self):
        for zero, absent in (("yes", 0), ("no", None)):
            with self.subTest(zero=zero):
                rows = self.results(
                    "Show all hall codes and the sum of evening shift prices, including halls with no shifts."
                    + (" Replace missing totals with zero." if zero == "yes" else ""),
                    ['"halls"."code"', 'sum("shifts"."price")'],
                    include_halls=True,
                    keep="left",
                    zero=zero,
                    pevening='"shifts"."evening" = TRUE',
                    scope_pevening="where",
                )
                self.assertEqual(rows, [("A", 11), ("B", 0), ("C", absent), ("D", absent)])

    def test_interval_spanning_month_end_and_elapsed_days(self):
        rows = self.results(
            "For shifts opening from 2032-06-30 through 2032-07-01, give average duration in days and count those closing more than 2 days after opening.",
            ["""avg(date_diff('day', "shifts"."opens", "shifts"."closes"))""", "count(*)"],
            layout="total",
            s1="stop",
            popens="""("shifts"."opens" >= DATE '2032-06-30' AND "shifts"."opens" < DATE '2032-07-02')""",
            scope_popens="where",
            local2="""date_diff('day', "shifts"."opens", "shifts"."closes") > 2""",
        )
        self.assertEqual(rows, [(2.0, 1)])

    def test_temporal_superlative_precedes_numeric_tie_breakers(self):
        rows = self.results(
            "For each hall show hall, opening date and ticket of its earliest shift (highest price breaks ties).",
            ['"shifts"."hall"', '"shifts"."opens"', '"shifts"."ticket"'],
            layout="rank",
            part="hall",
            r1="pricedesc",
            r2="opensasc",
        )
        self.assertEqual([row[2] for row in rows], [17, 33, 11])

    def test_quarter_inside_year_does_not_imply_comparison(self):
        from beak.general.comparison import _pair

        today = date(2034, 2, 9)
        self.assertFalse(_pair("Only the fourth quarter of 2032, highest first", today)[0])
        self.assertFalse(_pair("In 2032 show only the fourth quarter", today)[0])
        self.assertEqual(len(_pair("Compare 2032 vs 2033", today)[0]), 2)

    def test_tie_break_date_preserves_primary_metric(self):
        rows = self.results(
            "For each hall show hall, opening date and ticket of the costliest shift (earliest opening date breaks ties).",
            ['"shifts"."hall"', '"shifts"."opens"', '"shifts"."ticket"'],
            layout="rank",
            part="hall",
            r1="pricedesc",
            r2="opensasc",
        )
        self.assertEqual([row[2] for row in rows], [22, 45, 11])
