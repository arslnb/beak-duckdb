"""Offline decision scripts over an invented sound archive."""

import unittest
from dataclasses import replace
from itertools import product

import duckdb

from beak.general.algebra import Field, Output, Plan, Test, bind
from beak.general.entities import Resolutions, candidates
from beak.general.literals import Literal
from beak.general.schema import Schema


class Votes:
    def __init__(self, picks):
        self.calls = []
        self.picks = picks

    def decide(self, state, tasks):
        self.calls.append((state, tasks))
        reply = {}
        for key, (_, options) in tasks.items():
            label, confidence = self.picks.get(key, ("none", 1.0))
            choice = (
                "none" if label == "none" else next(k for k, v in options.items() if v == label)
            )
            probs = {k: 0.0 for k in options}
            probs[choice] = confidence
            if choice != "none":
                probs["none"] = 1 - confidence
            reply[key] = {"choice": choice, "probabilities": probs}
        return reply


class CountryOnly(Votes):
    """Confirm exactly one field when several independent menus are presented."""

    def decide(self, state, tasks):
        if "field0" in tasks and "clips.country" not in tasks["field0"][1].values():
            other = Votes({})
            result = other.decide(state, tasks)
            self.calls.extend(other.calls)
            return result
        return super().decide(state, tasks)


class SemanticCategories(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(config={"threads": 1, "enable_external_access": False})
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE clips (country VARCHAR, language_code VARCHAR, duration INTEGER,
                                curator_name VARCHAR, region_id VARCHAR, category VARCHAR);
            INSERT INTO clips VALUES
                ('Switzerland','de',3,'Anne','AJ','Bird'),
                ('Japan','ja',4,'Boris','BK','Wind'),
                ('Japan','ja',9,'Anne','CT','Wind'),
                ('Côte d''Ivoire','fr',8,'Boris','AJ','Bird');
        """)
        self.schema = Schema.from_connection(self.db).index_categories(self.db)
        self.fields = {
            k: Field("clips", k, kind) for k, kind in self.schema.tables["clips"].items()
        }
        self.base = Plan("clips", (), (Output(None, "count"),))
        self.picks = {"field0": ("clips.country", 1), "value0": ('"Switzerland"', 1)}

    def condition(self, name, word, *, quoted=False, op="eq", scope="where"):
        return Test(self.fields[name], op, Literal(word, "text", word, quoted=quoted), scope)

    def repair(self, text, *, base=None, picks=None, enabled=True):
        self.client = Votes(self.picks if picks is None else picks)
        plans = candidates(
            self.client, self.schema, self.fields, text, text, base or self.base, enabled=enabled
        )
        return bind(self.schema, plans)

    def rows(self, *args, **kwargs):
        plans = self.repair(*args, **kwargs)
        self.assertEqual(len(plans), 1)
        self.sql = next(iter(plans))
        return self.db.execute(self.sql).fetchall()

    def test_unresolved_demonym_and_other_tests(self):
        condition = self.condition("country", "Swiss")
        threshold = Test(self.fields["duration"], "gt", Literal("2", "number", "2"))
        plan = replace(self.base, tests=(condition, threshold))
        self.assertEqual(self.rows("Count Swiss clips longer than 2.", base=plan), [(1,)])
        self.assertIn('"duration" > 2', self.sql)
        self.assertIn("'Switzerland'", self.sql)
        self.assertEqual(len(self.client.calls), 2)
        self.assertNotIn("Switzerland", str(self.client.calls[0]))
        for secret in ["Bird", "Anne", "Boris", '"ja"']:
            self.assertNotIn(secret, str(self.client.calls))

    def test_spelled_name_selects_a_code_on_the_relevant_field_only(self):
        plan = replace(self.base, tests=(self.condition("language_code", "German"),))
        picks = {"field0": ("clips.language_code", 1), "value0": ('"de"', 1)}
        self.assertEqual(self.rows("How many clips are in German?", base=plan, picks=picks), [(1,)])
        self.assertIn("'de'", self.sql)
        self.assertNotIn("Switzerland", str(self.client.calls))

    def test_omitted_restriction_and_escaped_existing_value(self):
        picks = {"field0": ("clips.country", 1), "value0": ('"Côte d\'Ivoire"', 1)}
        self.assertEqual(self.rows("Count Ivorian clips.", picks=picks), [(1,)])
        self.assertIn("'Côte d''Ivoire'", self.sql)

    def test_negation_and_conditional_scope_survive_replacement(self):
        plan = replace(
            self.base,
            outputs=(Output(None, "count"), Output(None, "count")),
            tests=(self.condition("country", "Swiss", op="ne", scope="metric2"),),
        )
        rows = self.rows("Count all clips and all non-Swiss clips.", base=plan)
        self.assertEqual(rows, [(4, 3)])
        self.assertIn("FILTER (WHERE", self.sql)
        self.assertIn("<>", self.sql)

    def test_coordinated_clauses_and_sort_are_preserved(self):
        plan = replace(
            self.base,
            outputs=(Output(self.fields["duration"]),),
            tests=(self.condition("country", "Swiss"), self.condition("country", "Japanese")),
            combine="values",
            order=((1, True),),
            limit=2,
        )
        picks = self.picks | {"field1": ("clips.country", 1), "value1": ('"Japan"', 1)}
        self.assertEqual(
            self.rows("The two longest Swiss or Japanese clips.", base=plan, picks=picks),
            [(9,), (4,)],
        )
        self.assertIn(" OR ", self.sql)
        self.assertEqual(len(self.client.calls), 2)

    def test_no_opt_in_or_index_never_calls_client(self):
        self.assertFalse(self.repair("Count Swiss clips.", enabled=False))
        self.assertFalse(self.client.calls)
        self.schema.terms.clear()
        self.assertFalse(self.repair("Count Swiss clips."))
        self.assertFalse(self.client.calls)

    def test_no_broadening_explicit_or_known_spelling(self):
        for field, word, quoted, op in [
            ("country", "Swiss", True, "eq"),
            ("country", "Switzerland", False, "eq"),
            ("country", "Swiss", False, "starts_with"),
            ("category", "Birds", False, "eq"),
            ("curator_name", "Swiss", False, "eq"),
            ("region_id", "Swiss", False, "eq"),
        ]:
            with self.subTest(word=word, field=field, op=op):
                plan = replace(
                    self.base, tests=(self.condition(field, word, quoted=quoted, op=op),)
                )
                self.assertFalse(self.repair("Count " + word + " clips.", base=plan))
                self.assertFalse(self.client.calls)

    def test_skip_ambiguous_unrelated_or_exact_missing_mentions(self):
        for text in [
            "Count clips by country.",
            "Count clips in December 2025.",
            "Count Swiss or Japanese clips.",
            "Count clips in Japan.",
            "Count 'Swiss' clips.",
        ]:
            with self.subTest(text=text):
                self.assertFalse(self.repair(text))
                self.assertFalse(self.client.calls)

    def test_low_confidence_and_no_equivalent_abstain(self):
        for key, vote, calls in [
            ("field0", ("none", 1), 1),
            ("field0", ("clips.country", 0.65), 1),
            ("value0", ("none", 1), 2),
            ("value0", ('"Switzerland"', 0.70), 2),
        ]:
            self.assertFalse(self.repair("Count Swiss clips.", picks=self.picks | {key: vote}))
            self.assertEqual(len(self.client.calls), calls)
            if calls == 1:
                self.assertNotIn("Japan", str(self.client.calls))

    def test_no_unverified_or_unsafe_vocabulary(self):
        plan = replace(self.base, tests=(self.condition("country", "Swiss"),))
        many = tuple("".join(w) for w in product("ABCDEFGHI", repeat=2))
        for terms in [
            ("A",),
            ("A1", "B1"),
            ("France", "France\n"),
            ("A; DROP TABLE clips", "Belgium"),
            ("Sun", "sun"),
            ("Geneva", "a@example.org"),
            many,
        ]:
            self.schema.terms["clips", "country"] = terms
            self.assertFalse(self.repair("Count Swiss clips.", base=plan))
            self.assertFalse(self.client.calls)
        self.schema.terms["clips", "country"] = ("France", "Switzerland")
        self.schema.unique_keys["clips"] = (("country",),)
        self.assertFalse(self.repair("Count Swiss clips.", base=plan))
        self.assertFalse(self.client.calls)

    def test_lookup_names_only_and_explicit_opt_in(self):
        self.db.execute("""
            CREATE TABLE languages(name VARCHAR, director_name VARCHAR);
            INSERT INTO languages VALUES ('German','Carla'),('French','Devin');
        """)
        self.schema = Schema.from_connection(self.db).index_categories(self.db)
        self.fields = {k: Field("languages", k, "VARCHAR") for k in ("name", "director_name")}
        self.base = Plan("languages", (), (Output(None, "count"),))
        client = Votes({})
        text = "Count languages for Deutsch."
        self.assertFalse(list(candidates(client, self.schema, self.fields, text, text, self.base)))
        self.assertFalse(client.calls)
        picks = {"field0": ("languages.name", 1), "value0": ('"German"', 1)}
        self.assertEqual(self.rows(text, picks=picks), [(1,)])
        self.assertNotIn("director_name", str(self.client.calls))
        self.assertNotIn("Carla", str(self.client.calls))

    def test_shared_resolver_carries_into_nested_criteria_and_does_not_reask(self):
        client = Votes(self.picks)
        text = "Show duration totals for Swiss clips."
        resolver = Resolutions(client, self.schema, self.fields, text, text, enabled=True)
        test = self.condition("country", "Swiss").sql()
        query = f"""WITH selected AS (SELECT * FROM clips WHERE {test})
            SELECT '🕊', sum(duration) FROM selected /* {test} */"""
        [(revised, meta)] = resolver.alternatives({query: {"scope": "inner"}}).items()
        self.assertIn(f"/* {test} */", revised)
        self.assertEqual(self.db.execute(revised).fetchall(), [("🕊", 3)])
        self.assertEqual(meta, {"scope": "inner", "resolved_categories": 1})
        self.assertEqual(len(client.calls), 2)
        query = f"SELECT sum(duration) FILTER (WHERE {test}) FROM clips"
        [other] = resolver.alternatives({query: {}})
        self.assertEqual(self.db.execute(other).fetchall(), [(3,)])
        self.assertEqual(len(client.calls), 2)

    def test_resolve_after_sql_roundtrip_inside_a_group_filter(self):
        client = Votes(self.picks)
        text = "Count Swiss clips with a long recording."
        resolver = Resolutions(client, self.schema, self.fields, text, text, enabled=True)
        sql = """SELECT count(*) FROM clips WHERE lower(clips.country) = lower('Swiss')
                 AND EXISTS (SELECT 1 FROM clips AS other WHERE other.country=clips.country
                             AND other.duration >= 3)"""
        [revised] = resolver.alternatives({sql: {}})
        self.assertEqual(self.db.execute(revised).fetchall(), [(1,)])
        self.assertIn("other.country=clips.country", revised)
        evidence = resolver.evidence([sql, revised])
        self.assertIn("Switzerland", evidence)
        self.assertNotIn("Japan", evidence)
        self.assertFalse(resolver.evidence([sql]))
        self.assertEqual(len(client.calls), 2)

    def test_cannot_resolve_against_alias_or_cte_shadowing_a_physical_name(self):
        client = Votes(self.picks)
        text = "Count Swiss clips."
        resolver = Resolutions(client, self.schema, self.fields, text, text, enabled=True)
        clause = " WHERE lower(clips.country) = lower('Swiss')"
        for sql in (
            "SELECT count(*) FROM (SELECT 'Swiss' AS country) AS clips",
            "WITH clips AS (SELECT 'Swiss' AS country) SELECT count(*) FROM clips",
        ):
            self.assertFalse(resolver.alternatives({sql + clause: {}}))
        self.assertFalse(client.calls)

    def test_quoted_values_and_disabled_menus_stay_local(self):
        client = Votes(self.picks)
        for text, enabled in (("Count 'Swiss' clips", True), ("Count Swiss clips", False)):
            query = (
                f"""SELECT count(*) FROM clips WHERE {self.condition("country", "Swiss").sql()}"""
            )
            resolver = Resolutions(client, self.schema, self.fields, text, text, enabled=enabled)
            self.assertFalse(resolver.alternatives({query: {}}))
        self.assertFalse(client.calls)

    def test_one_confirmed_label_can_compete_with_duplicate_attribute_guesses(self):
        text = "Show durations for Swiss clips longer than two."
        client = CountryOnly(self.picks)
        resolver = Resolutions(client, self.schema, self.fields, text, text, enabled=True)
        plan = replace(
            self.base,
            outputs=(Output(self.fields["duration"]),),
            tests=(
                self.condition("country", "Swiss"),
                self.condition("category", "Swiss"),
                self.condition("language_code", "Swiss"),
                Test(self.fields["duration"], "gt", Literal("Two", "number", "2")),
            ),
            order=((1, True),),
            limit=4,
        )
        alternatives = resolver.alternatives({plan.sql(): {}})
        self.assertEqual(len(alternatives), 2)
        [focused] = [sql for sql, meta in alternatives.items() if meta.get("focused")]
        self.assertEqual(self.db.execute(focused).fetchall(), [(3,)])
        self.assertNotIn("category", focused)
        self.assertIn("duration > 2", focused)
        self.assertIn("ORDER BY 1 DESC", focused)
        self.assertTrue(focused.endswith("LIMIT 4"))
        self.assertEqual(len(client.calls), 4)
        self.assertTrue(any("category" in sql for sql in alternatives))

    def test_resolved_label_cannot_drop_explicit_joint_or_nested_tests(self):
        a = self.condition("country", "Swiss").sql()
        b = self.condition("category", "Swiss").sql()
        for question, where in [
            ("Count Swiss clips.", f"{a} OR {b}"),
            ("Count Swiss clips.", f"{a} AND ({b} OR duration > 5)"),
            ("Count clips with Swiss country and category.", f"{a} AND {b}"),
            ("Count clips where both equal Swiss.", f"{a} AND {b}"),
            ("Count Swiss clips also tagged Swiss.", f"{a} AND {b}"),
            ("Count Swiss clips.", f"{a} AND NOT ({b})"),
        ]:
            with self.subTest(question=question, where=where):
                resolver = Resolutions(
                    CountryOnly(self.picks),
                    self.schema,
                    self.fields,
                    question,
                    question,
                    enabled=True,
                )
                sql = f"SELECT count(*) FROM clips WHERE {where}"
                [proposal] = resolver.alternatives({sql: {}})
                self.assertIn(b, proposal)

    def test_known_literal_on_second_attribute_is_preserved(self):
        self.schema.terms["clips", "category"] = ("Swiss", "Other")
        text = "Count Swiss clips."
        resolver = Resolutions(
            Votes(self.picks), self.schema, self.fields, text, text, enabled=True
        )
        tests = (self.condition("country", "Swiss"), self.condition("category", "Swiss"))
        query = replace(self.base, tests=tests).sql()
        [revised] = resolver.alternatives({query: {}})
        self.assertIn(tests[1].sql(), revised)

    def test_single_letter_code_can_use_request_initial_without_sending_labels(self):
        self.db.execute("UPDATE clips SET category = left(category, 1)")
        self.schema.index_categories(self.db)
        client = Votes({})
        phrase = "Count Wind clips."
        resolver = Resolutions(client, self.schema, self.fields, phrase, phrase)
        query = f"""SELECT count(*) FROM clips WHERE {self.condition("category", "Wind").sql()}"""
        [other] = resolver.alternatives({query: {}})
        self.assertIn("left(lower('Wind'), 1)", other)
        self.assertNotIn("'W'", other)
        self.assertEqual(self.db.execute(other).fetchall(), [(2,)])
        self.assertFalse(client.calls)

    def test_single_short_code_still_requires_a_confirmed_match(self):
        self.schema.terms["clips", "country"] = ("BR",)
        plan = replace(self.base, tests=(self.condition("country", "Brazil"),))
        picks = {"field0": ("clips.country", 1), "value0": ('"BR"', 1)}
        [sql] = self.repair("Count clips from Brazil", base=plan, picks=picks)
        self.assertIn("'BR'", sql)
        picks["value0"] = ("none", 1)
        self.assertFalse(self.repair("Count clips from Brazil", base=plan, picks=picks))
        self.schema.terms["clips", "country"] = ("Australia",)
        self.assertFalse(self.repair("Count clips from Brazil", base=plan, picks=picks))
        self.assertFalse(self.client.calls)

    def test_recover_compound_adjective_in_specialist_filter(self):
        text = "Summarize Wind-powered clips"
        client = Votes({})
        resolver = Resolutions(client, self.schema, self.fields, text, text)
        query = f"""SELECT count(*) FROM clips WHERE {self.condition("category", "Wind-powered").sql()}"""
        [other] = resolver.alternatives({query: {}})
        self.assertEqual(self.db.execute(other).fetchall(), [(2,)])
        self.assertFalse(client.calls)
