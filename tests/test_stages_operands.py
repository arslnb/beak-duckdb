"""Typed, bounded comparison menus for wide reports."""

import unittest

import duckdb

from beak.general.algebra import COMPARISONS, Field
from beak.general.stages import _expressions, _tests


class StageOperands(unittest.TestCase):
    def setUp(self):
        self.value = Field("logs", "value", "DOUBLE")
        self.refs = [Field("logs", f"m{i}", "DOUBLE") for i in range(12)]
        self.base = self.refs[-1]
        self.a, self.b = self.value.sql, self.base.sql

    def menu(self, question, values=(), joint=(), operands=None):
        return list(
            _tests(
                self.value, [], question, joint, values, self.refs if operands is None else operands
            )
        )

    def test_small_menu_keeps_original_order_and_no_duplicates(self):
        targets = [self.refs[0], self.base]
        menu = self.menu("Compare values", ["2"], operands=targets)
        expected = []
        for target in targets:
            expected.extend(f"{self.a} {op} {target.sql}" for op in COMPARISONS.values())
            expected.extend(f"{self.a} {op} 2 * {target.sql}" for op in (">", "<", ">=", "<="))
        self.assertEqual(menu, expected)

    def test_many_literals_and_multipliers_leave_every_operand_visible(self):
        literals = [f"{self.a} > {i}" for i in range(225)]
        text = "Values at least 120% of the baseline but below 80% of the goal"
        menu = self.menu(text, [str(i) for i in range(20)], literals)
        self.assertEqual(len(menu), 160)
        self.assertEqual(len(set(menu)), 160)
        self.assertIn(literals[0], menu)
        for target in self.refs:
            for op in COMPARISONS.values():
                self.assertIn(f"{self.a} {op} {target.sql}", menu)
            self.assertIn(f"{self.a} >= 1.2 * {target.sql}", menu)
            self.assertIn(f"{self.a} < 0.8 * {target.sql}", menu)

    def test_explicit_factor_outweighs_dates_and_quoted_words(self):
        menu = self.menu(
            "For 'half' category, above twice the mean in 2020", [str(i) for i in range(2000, 2021)]
        )
        self.assertIn(f"{self.a} > 2 * {self.b}", menu)
        self.assertFalse(any("0.5 *" in expression for expression in menu))

    def test_same_or_incompatible_columns_are_never_operands(self):
        targets = [self.value, Field("logs", "label", "VARCHAR"), Field("logs", "day", "DATE")]
        self.assertEqual(self.menu("Compare with 120% of the mean", operands=targets), [])

    def test_combined_relative_range_and_zero_safe_deviation(self):
        menu = self.menu("Values within 80%–120% of target")
        between = next(test for test in menu if "BETWEEN" in test and self.b in test)
        menu = self.menu("Values differing by more than 20% from the mean")
        relative = next(test for test in menu if "abs(" in test and self.b in test)
        menu = self.menu("Absolute deviations divided by the nonzero mean above 0.2".lower())
        divided = next(test for test in menu if "abs(" in test and self.b in test)
        with duckdb.connect() as con:
            con.execute("CREATE TABLE logs(value DOUBLE, m11 DOUBLE)")
            con.execute("INSERT INTO logs VALUES(8,10),(12,10),(13,10),(1,0),(-13,-10)")
            rows = con.execute(
                f"SELECT {between},{relative},{divided} FROM logs ORDER BY value"
            ).fetchall()
            self.assertEqual(
                rows,
                [
                    (False, True, False),
                    (False, None, None),
                    (True, False, False),
                    (True, False, False),
                    (False, True, True),
                ],
            )

    def test_numeric_statistics_bind_and_protect_zero_means(self):
        text = "sample standard deviation divided by the mean and the spread"
        options = {
            o.op: o.expr() for o in _expressions(self.value, self.refs, text) if o.calc == "plain"
        }
        self.assertNotIn(
            "coefficient", {o.op for o in _expressions(self.value, [], "total per day")}
        )
        with duckdb.connect() as con:
            con.execute("CREATE TABLE logs(value DOUBLE)")
            con.execute("INSERT INTO logs VALUES (2),(-2)")
            row = con.execute(
                f"SELECT {options['coefficient']}, {options['spread']} FROM logs"
            ).fetchone()
            self.assertEqual(row, (None, 4))
