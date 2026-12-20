"""Synthetic checks of the expression menus, binder, and executed SQL."""

import unittest
from datetime import date
from unittest.mock import Mock

import duckdb

from beak.general.algebra import Field, bind
from beak.general.extrema import candidates
from beak.general.schema import Schema


class Offered:
    """Return one deterministic distribution over a menu the planner actually offered."""

    def __init__(self, picks):
        self.picks = picks

    def decide(self, state, tasks):
        answers = {}
        for key, (_, options) in tasks.items():
            value = self.picks.get(key)
            if value is None:
                value = next(
                    k for k in ("none", "stop", "one", "0", "and", "rank", "desc") if k in options
                )
            if value not in options:
                matches = [k for k, label in options.items() if label == value]
                if len(matches) != 1:
                    raise AssertionError(f"{key} did not offer {value}")
                value = matches[0]
            answers[key] = {
                "choice": value,
                "probabilities": {k: float(k == value) for k in options},
            }
        return answers


class TestExtrema(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect(":memory:", config={"threads": 1})
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TABLE chambers(chamber VARCHAR PRIMARY KEY, site VARCHAR);
            INSERT INTO chambers VALUES ('A','east'),('B','east'),('C','east'),('D','west'),
                                        ('E','west'),('F','west'),('G','north');
            CREATE TABLE readings(chamber_id VARCHAR REFERENCES chambers(chamber), sensor VARCHAR,
                                  watts INTEGER, observed DATE, accepted BOOLEAN);
            INSERT INTO readings VALUES
                ('A','a',4,'2037-03-01',true),('A','b',5,'2037-04-01',true),
                ('A','a',1,'2037-04-02',true),('B','c',4,'2037-05-01',true),
                ('B','d',6,'2037-05-02',true),('C','e',50,'2037-03-14',true),
                ('C','f',150,'2037-03-10',false),('D','g',5,'2037-02-01',true),
                ('D','h',6,'2037-03-15',true),('E','i',5,'2037-04-02',true),
                ('E','j',4,'2037-04-01',true),('F','k',0,'2037-03-11',true),
                ('G','l',NULL,'2037-05-01',true)
        """)
        self.schema = Schema.from_connection(self.con)
        self.fields = {
            name: Field(table, name, kind)
            for table, columns in self.schema.tables.items()
            for name, kind in columns.items()
        }

    def generate(self, question, width, client, **shape):
        return candidates(
            client,
            self.schema,
            "readings",
            self.schema.trees("readings", set(self.schema.tables)),
            self.fields,
            question,
            question,
            {"width": width, "sorts": 3, **shape},
            date(2041, 9, 23),
        )

    def run_query(self, question, outputs, *, layout, **picks):
        client = Offered(
            {"layout": layout, **{f"out{i}": out for i, out in enumerate(outputs, 1)}, **picks}
        )
        plans = bind(self.schema, self.generate(question, len(outputs), client))
        self.assertEqual(len(plans), 1)
        return self.con.execute(next(iter(plans))).fetchall()

    def test_grouped_ties_after_global_filter_and_two_thresholds(self):
        rows = self.run_query(
            "Among chambers with at least two distinct sensors and a total above 8 watts in accepted readings, show every chamber tied for highest total watts within its site. Return site, chamber and sensor count, ordered by site then chamber descending.",
            ['"chambers"."site"', '"chambers"."chamber"', 'count(DISTINCT "readings"."sensor")'],
            layout="groups",
            score='sum("readings"."watts")',
            part1='"chambers"."site"',
            filter_accepted='"readings"."accepted" = TRUE',
            thresholds="2",
            metric1='count(DISTINCT "readings"."sensor")',
            bound1=">= 2",
            metric2='sum("readings"."watts")',
            bound2="> 8",
            s1="1asc",
            s2="2desc",
        )
        self.assertEqual(rows, [("east", "B", 2), ("east", "A", 2), ("west", "D", 2)])

    def test_repeated_threshold_slots_keep_the_same_single_constraint(self):
        client = Offered(
            {
                "layout": "having",
                "out1": '"chambers"."chamber"',
                "thresholds": "2",
                "metric1": 'count(DISTINCT "readings"."sensor")',
                "bound1": ">= 2",
                "metric2": 'count(DISTINCT "readings"."sensor")',
                "bound2": ">= 2",
            }
        )
        queries = bind(
            self.schema,
            self.generate(
                "List chambers with at least two distinct sensors.", 1, client, having="yes"
            ),
        )
        sql = next(iter(queries))
        self.assertEqual(queries[sql]["thresholds"], 1)
        self.assertEqual(sql.count(">= 2"), 1)
        self.assertEqual(self.con.execute(sql).fetchall(), [("A",), ("B",), ("C",), ("D",), ("E",)])

    def test_hidden_aggregate_thresholds_and_strict_upper_bound(self):
        rows = self.run_query(
            "List chamber identifiers with at least 2 readings but fewer than 3 and total watts over 9. Sort identifiers descending.",
            ['"chambers"."chamber"'],
            layout="having",
            thresholds="3",
            metric1="count(*)",
            bound1=">= 2",
            metric2="count(*)",
            bound2="< 3",
            metric3='sum("readings"."watts")',
            bound3="> 9",
            s1="1desc",
        )
        self.assertEqual(rows, [("D",), ("C",), ("B",)])

    def test_implicit_repetitions_and_date_span(self):
        rows = self.run_query(
            "For chambers observed at least twice show chamber and days between first and last reading.",
            [
                '"chambers"."chamber"',
                """date_diff('day', min("readings"."observed"), max("readings"."observed"))""",
            ],
            layout="having",
            thresholds="1",
            metric1="count(*)",
            bound1=">= 2",
            s1="1asc",
        )
        self.assertEqual(rows, [("A", 32), ("B", 1), ("C", 4), ("D", 42), ("E", 1)])

    def test_detail_extreme_can_hide_score_and_preserve_ties(self):
        rows = self.run_query(
            "List the site and sensor of each accepted reading tied for lowest watts within each site, sorting by descending site and then ascending sensor.",
            ['"chambers"."site"', '"readings"."sensor"'],
            layout="raw",
            part1='"chambers"."site"',
            score='"readings"."watts"',
            direction="asc",
            filter_accepted='"readings"."accepted" = TRUE',
            s1="1desc",
            s2="2asc",
        )
        self.assertEqual(rows, [("west", "k"), ("east", "a")])
        # Add an equally low measurement but avoid making a hidden unique key part of ranking.
        self.con.execute("INSERT INTO readings VALUES ('A','m',1,'2037-05-01',true)")
        rows = self.run_query(
            "Show the lowest non-null readings per site with all ties, returning sensor and watts by ascending sensor.",
            ['"readings"."sensor"', '"readings"."watts"'],
            layout="raw",
            part1='"chambers"."site"',
            score='"readings"."watts"',
            direction="asc",
            s1="1asc",
        )
        self.assertEqual(rows, [("a", 1), ("k", 0), ("m", 1)])

    def test_date_extreme_and_hidden_partition(self):
        rows = self.run_query(
            "For each site, list all sensors tied for the latest observation in March 2037, sorted by sensor.",
            ['"readings"."sensor"'],
            layout="raw",
            score='"readings"."observed"',
            filter_observed="""("readings"."observed" >= DATE '2037-03-01' AND "readings"."observed" < DATE '2037-04-01')""",
            part1='"chambers"."site"',
            s1="1asc",
        )
        self.assertEqual(rows, [("e",), ("h",)])

    def test_top_two_distinct_scores_and_competition_cutoff(self):
        picks = {
            "layout": "raw",
            "score": '"readings"."watts"',
            "filter_accepted": '"readings"."accepted" = TRUE',
            "places": "2",
            "s1": "2desc",
            "s2": "1asc",
        }
        self.con.execute("INSERT INTO readings VALUES ('E','p',50,'2037-03-19',true)")
        question = (
            "Top two accepted measurements by watts, including ties, sorted by watts then sensor."
        )
        columns = ['"readings"."sensor"', '"readings"."watts"']
        self.assertEqual(self.run_query(question, columns, **picks), [("e", 50), ("p", 50)])
        self.assertEqual(
            self.run_query(question, columns, **picks, dense="dense"),
            [("e", 50), ("p", 50), ("d", 6), ("h", 6)],
        )

    def test_duplicate_labels_or_partitioning_by_score_do_not_bind(self):
        for outputs, partition in [
            (['"readings"."sensor"', '"readings"."sensor"'], "none"),
            (['"readings"."sensor"'], '"readings"."watts"'),
        ]:
            client = Offered(
                {
                    "layout": "raw",
                    "score": '"readings"."watts"',
                    "part1": partition,
                    **{f"out{i}": out for i, out in enumerate(outputs, 1)},
                }
            )
            self.assertFalse(
                bind(
                    self.schema,
                    self.generate("Highest measurement with ties", len(outputs), client),
                )
            )

    def test_unrelated_request_never_calls_provider(self):
        client = Mock()
        self.assertFalse(list(self.generate("Show sensor names alphabetically", 1, client)))
        client.decide.assert_not_called()
