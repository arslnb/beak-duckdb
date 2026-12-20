"""Membership of named tuples from independent measurement logs."""

import unittest
from datetime import date

import duckdb

from beak.general.algebra import Field, bind
from beak.general.schema import Schema
from beak.general.sets import _role_options, candidates

LOGS = ("arrivals", "assays", "inspections", "departures")


class Select:
    """Deliberately misalign each independent vote to exercise shared decisions."""

    def __init__(self, picks):
        self.picks = picks
        self.tasks = {}

    def decide(self, state, tasks):
        self.tasks.update(tasks)
        result = {}
        for name, (_, options) in tasks.items():
            pick = self.picks.get(name, next(iter(options)))
            if name.startswith("role"):
                goal = "finished_day_id" if "diary" in tasks[name][0] else "collector_site_id"
                pick = next(k for k, text in options.items() if goal in text)
            elif name == "shared_where_diary_local_day":
                pick = next(k for k, text in options.items() if "2025-01-01" in text)
            elif name.startswith("field") and name not in self.picks:
                # Valid choices incompatible with the requested tuple.
                pick = "diary_day_id" if name.startswith("field0") else "sites_site_id"
            if pick not in options:
                pick = next(k for k, label in options.items() if label == pick)
            result[name] = {"choice": pick, "probabilities": {pick: 1.0}}
        return result


class SetAlignment(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE diary(day_id INT PRIMARY KEY, local_day DATE, month_label VARCHAR);
            INSERT INTO diary VALUES (1, '2025-01-03', 'Jan'), (2, '2025-02-04', 'Feb'),
                                     (3, '2024-01-03', 'Jan'), (4, '2025-01-03', 'Jan');
            CREATE TABLE sites(site_id INT PRIMARY KEY, nickname VARCHAR, district VARCHAR, active BOOLEAN);
            INSERT INTO sites VALUES (1,'Ember','N',true), (2,'Slate','S',true),
                (3,'Moss','N',true), (4,'Dock','E',false), (5,'Ember','N',false), (6,'Kiln','S',true);
        """)
        # Equal lookup labels can have different surrogate keys. Repeated
        # event records and the previous year must not inflate the counts.
        samples = (
            [(1, 1), (1, 1), (2, 2), (3, 1), (1, 3), (6, 1)],
            [(5, 4), (2, 2), (1, 3), (3, 2)],
            [(5, 4), (2, 2), (1, 3)],
            [(2, 2), (1, 3), (6, 1)],
        )
        for i, (table, rows) in enumerate(zip(LOGS, samples, strict=True)):
            columns = [
                "started_day_id INT REFERENCES diary(day_id)",
                "finished_day_id INT REFERENCES diary(day_id)",
                "origin_site_id INT REFERENCES sites(site_id)",
                "collector_site_id INT REFERENCES sites(site_id)",
            ]
            if i % 2:
                columns.reverse()
            columns.append(("batch" if i % 2 else "lot") + " INT DEFAULT 9")
            self.db.execute(f"CREATE TABLE {table} ({', '.join(columns)})")
            self.db.executemany(
                f"INSERT INTO {table} (started_day_id, origin_site_id, collector_site_id, finished_day_id) VALUES (3,4,?,?)",
                rows,
            )
        self.schema = Schema.from_connection(self.db)
        self.fields = {
            f"{t}_{c}": Field(t, c, kind)
            for t, cols in self.schema.tables.items()
            for c, kind in cols.items()
        }

    def run_query(self, question, n, keys, outputs=(), **picks):
        client = Select(
            {
                **dict(zip("abcd", LOGS[:n], strict=False)),
                "mode": "counts" if outputs else "list",
                "keys": str(len(keys)),
                **{f"shared{i}": key for i, key in enumerate(keys)},
                **{f"out{i}": out for i, out in enumerate(outputs)},
                **picks,
            }
        )
        width = len(outputs or keys)
        selected = {*LOGS[:n], "diary", "sites"}
        # Force an unrelated first-tree role for both dimensions.
        tree = [
            e
            for e in self.schema.edges
            if e.left == LOGS[0] and e.pairs[0][0] in {"origin_site_id", "started_day_id"}
        ]
        plans = list(
            candidates(
                client,
                self.schema,
                LOGS[0],
                [tree],
                {k: f for k, f in self.fields.items() if f.table in selected},
                question,
                question,
                {"width": str(width)},
                date(2026, 1, 1),
            )
        )
        [sql] = bind(self.schema, plans)
        for t in LOGS[:n]:
            for col in ("finished_day_id", "collector_site_id"):
                self.assertIn(f'"{t}"."{col}"', sql)
        self.assertNotIn("started_day_id", sql)
        self.assertNotIn("origin_site_id", sql)
        self.assertEqual(sql.count("2025-01-01"), n)
        return self.db.execute(sql).fetchall(), client

    def test_two_shared_lookup_fields_after_independent_role_guesses(self):
        rows, client = self.run_query(
            "List collector nicknames and local finish dates common to arrivals and assays in 2025, alphabetically.",
            2,
            ("sites.nickname", "diary.local_day"),
            match="all_ab",
            s1="1asc",
        )
        self.assertEqual(rows, [("Ember", date(2025, 1, 3)), ("Slate", date(2025, 2, 4))])
        roles = [choices for name, (_, choices) in client.tasks.items() if name.startswith("role")]
        self.assertEqual(len(roles), 2)
        for choices in roles:
            self.assertEqual(len(choices), 2)
            for text in choices.values():
                self.assertEqual(len({part.split(".")[1] for part in text.split(", ")}), 1)

    def test_three_cohorts_grouped_by_one_component(self):
        rows, _ = self.run_query(
            "By collector district, count distinct collector nickname and local finish day pairs common to arrivals, assays and inspections in 2025 and count their union.",
            3,
            ("sites.district", "sites.nickname", "diary.local_day"),
            ("k1", "all_abc", "any_abc"),
            s1="1asc",
        )
        self.assertEqual(rows, [("N", 1, 3), ("S", 1, 2)])

    def test_four_cohorts_four_fields_and_an_exclusion(self):
        rows, _ = self.run_query(
            "Across arrivals, assays, inspections and departures in 2025 count distinct collector district, nickname, finish day and month label tuples in the first three only, all four, and exactly two.",
            4,
            ("sites.district", "sites.nickname", "diary.local_day", "diary.month_label"),
            ("all_abc_except_d", "all_abcd", "exact2"),
        )
        self.assertEqual(rows, [(1, 1, 1)])

    def test_keep_separate_filters_on_a_shared_entity(self):
        rows, _ = self.run_query(
            "In 2025 list collector nicknames and local finish dates common to active sites for arrivals and inactive sites for assays.",
            2,
            ("sites.nickname", "diary.local_day"),
            match="all_ab",
            shared_where_sites_active="separate",
            where0_sites_active='"sites"."active" = TRUE',
            where1_sites_active='"sites"."active" = FALSE',
        )
        self.assertEqual(rows, [("Ember", date(2025, 1, 3))])

    def test_local_columns_can_complete_a_shared_tuple(self):
        rows, _ = self.run_query(
            "List collector nickname, local finish day and lot (batch in assays) shared between arrivals and assays in 2025, sorted by nickname.",
            2,
            ("sites.nickname", "diary.local_day", "separate"),
            field0_2="arrivals_lot",
            field1_2="assays_batch",
            match="all_ab",
            s1="1asc",
        )
        self.assertEqual(rows, [("Ember", date(2025, 1, 3), 9), ("Slate", date(2025, 2, 4), 9)])

    def test_partial_role_name_overlap_keeps_composite_foreign_keys_intact(self):
        self.db.execute("""
            CREATE TABLE racks(room INT, slot INT, PRIMARY KEY(room, slot));
            CREATE TABLE pickups(
                old_room INT, old_slot INT, new_room INT, new_slot INT,
                FOREIGN KEY(old_room,old_slot) REFERENCES racks(room,slot),
                FOREIGN KEY(new_room,new_slot) REFERENCES racks(room,slot));
            CREATE TABLE deposits(
                dest_room INT, dest_slot INT, old_room INT, old_slot INT,
                FOREIGN KEY(dest_room,dest_slot) REFERENCES racks(room,slot),
                FOREIGN KEY(old_room,old_slot) REFERENCES racks(room,slot));
        """)
        schema = Schema.from_connection(self.db)
        options = dict(_role_options(schema, ["pickups", "deposits"], {"racks"}))
        self.assertEqual(
            {
                tuple(tuple(a for a, _ in edge.pairs) for edge in bundle)
                for bundle in options["racks"].values()
            },
            {
                (("old_room", "old_slot"), ("old_room", "old_slot")),
                (("new_room", "new_slot"), ("dest_room", "dest_slot")),
            },
        )


class DuplicateInterval(unittest.TestCase):
    def test_lookup_attribute_interval_does_not_filter_foreign_keys(self):
        from beak.general.schema import Edge
        from beak.general.sets import _remove_echo
        from beak.general.streams import Stream

        link = Edge("samples", "cycles", (("cycle", "id"),), 1.0)
        where = ('"samples"."cycle" BETWEEN 7 AND 10', '"cycles"."phase" BETWEEN 7 AND 10')
        branch = Stream("samples", (link,), (), where)
        self.assertEqual(_remove_echo(branch, "phases 7 through 10").where, where[1:])
        self.assertEqual(_remove_echo(branch, "phase and cycle IDs 7 through 10").where, where)
        self.assertEqual(_remove_echo(branch, "both fields between 7 and 10").where, where)
