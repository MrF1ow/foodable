"""The catalog's pure rules, ported from ``domain/foods*.test.ts``,
``quantity.test.ts`` and ``product-*.test.ts``: name identity, same-food, usuals,
nutrition per 100 (null is unknown), units through ``to_grams`` and the OFF quality
columns (``[]`` against ``None``)."""

import json
import random
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import psycopg
import pytest
from psycopg import sql

from foodable_api.core import db
from foodable_api.core import product_score as ps
from foodable_api.core.actor import UserActor
from foodable_api.core.db import Pools, run
from foodable_api.core.quantity import Factors, convert_quantity, from_grams, to_grams
from foodable_api.domains.foods import service
from foodable_api.domains.foods.repository import FoodsStore
from foodable_api.domains.foods.service import (
    FoodQuality,
    new_food,
    normalize_food_name,
    off_quality_row_fields,
    same_food,
    usual_product_rows,
)
from tests.core.conftest import (
    HOUSEHOLD_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    seed_household,
)
from tests.support.bun_eval import bun_eval
from tests.support.pg import APP_ROLE, TempPostgres
from tests.support.ts_server import run_ts, user_actor

HH = "00000000-0000-4000-8000-020000000001"


# ---- names and identity


def test_normalize_food_name_trims_lowercases_and_collapses_spaces() -> None:
    assert normalize_food_name("  Large   EGGS ") == "large eggs"
    assert normalize_food_name("Eggs") == normalize_food_name("EGGS")


def test_same_food_compares_the_food_id_alone() -> None:
    eggs = new_food(HH, "food", "Eggs")
    renamed = replace(eggs, name="Hen eggs", brand="Kirkland")
    twin = new_food(HH, "food", "Eggs")
    assert same_food(eggs, renamed)
    assert same_food(eggs, eggs.id)
    assert not same_food(eggs, twin)


# ---- usuals: usual_product_rows is the one rule


def _product(plain: service.Food, name: str) -> service.Food:
    return new_food(HH, "food", name, generic_food_id=plain.id, calories=100)


def test_a_plain_food_with_a_live_product_or_added_by_hand_is_a_usual() -> None:
    eggs = new_food(HH, "food", "Eggs")
    milk = new_food(HH, "food", "Milk", usual_added_at="2026-11-01T00:00:00.000Z")
    rice = new_food(HH, "food", "Rice")
    kirkland = _product(eggs, "Kirkland Large Eggs")
    eggs = replace(eggs, usual_product_id=kirkland.id)
    rows, addable = usual_product_rows([eggs, milk, rice, kirkland])
    assert [(r.food.name, r.usual.name if r.usual else None) for r in rows] == [
        ("Eggs", "Kirkland Large Eggs"),
        ("Milk", None),
    ]
    assert [f.name for f in addable] == ["Rice"]


def test_usual_rows_exclude_barcoded_and_off_linked_plain_foods_from_addable() -> None:
    eggs = new_food(HH, "food", "Eggs")
    scanned = new_food(HH, "food", "Cage Free Eggs", off_source_id="070852010016")
    milk = new_food(HH, "food", "Milk")
    rows, addable = usual_product_rows(
        [eggs, scanned, milk, _product(eggs, "Kirkland Large Eggs")],
        barcoded_food_ids={milk.id},
    )
    assert [r.food.name for r in rows] == ["Eggs"]
    assert addable == []


def test_an_archived_product_does_not_make_a_usual() -> None:
    eggs = new_food(HH, "food", "Eggs")
    gone = replace(_product(eggs, "Old Eggs"), archived_at="2026-11-01T00:00:00Z")
    rows, addable = usual_product_rows([eggs, gone])
    assert rows == []
    assert [f.name for f in addable] == ["Eggs"]


# ---- nutrition per 100: null is unknown, never zero


def test_an_unknown_nutrient_stays_none_and_a_zero_stays_zero() -> None:
    assert service.parse_optional_nutrient(None) is None
    assert service.parse_optional_nutrient(0) == 0
    food = new_food(HH, "food", "Water", calories=0)
    assert food.calories == 0
    assert food.protein_g is None
    assert not service.has_any_nutrient(new_food(HH, "food", "Mystery"))
    assert service.has_any_nutrient(food)


def test_the_usual_s_nutrition_block_wins_whole_and_unknown_stays_none() -> None:
    eggs = new_food(HH, "food", "Eggs", calories=143, protein_g=12.6)
    usual = new_food(HH, "food", "Kirkland", generic_food_id=eggs.id, calories=150)
    eggs = replace(eggs, usual_product_id=usual.id)
    eff = service.effective_food(eggs, {eggs.id: eggs, usual.id: usual})
    assert eff.food.calories == 150
    # The usual's block is read as one: its unknown protein is unknown, never 0
    # and never the plain food's number.
    assert eff.food.protein_g is None
    bare = replace(usual, calories=None)
    eff = service.effective_food(eggs, {eggs.id: eggs, bare.id: bare})
    assert (eff.food.calories, eff.food.protein_g) == (143, 12.6)


# ---- units: to_grams is the one path, a missing factor is None


def test_to_grams_converts_mass_and_refuses_to_guess_a_density() -> None:
    assert to_grams(48, "oz", None) == pytest.approx(1360.8, abs=0.1)
    assert to_grams(1, "cup", None) is None
    assert to_grams(2, "each", Factors()) is None
    assert to_grams(2, "each", Factors(grams_per_each=50)) == 100
    assert to_grams(250, "ml", Factors(grams_per_ml=1.03)) == pytest.approx(257.5)


def test_from_grams_and_convert_quantity_stay_inside_a_dimension() -> None:
    assert convert_quantity(1, "lb", "g") == pytest.approx(453.6)
    assert from_grams(100, "each", Factors(grams_per_each=50)) == 2
    assert from_grams(100, "each", None) is None
    with pytest.raises(ValueError, match="Cannot convert"):
        convert_quantity(1, "cup", "g")


# ---- OFF quality: [] is "OFF listed none", None is "OFF said nothing"


def test_an_empty_additive_list_is_written_as_empty_and_none_as_null() -> None:
    listed_none = off_quality_row_fields(
        FoodQuality(additives=[], allergens_tags=[], fetched_at="2026-11-01T00:00:00Z")
    )
    unknown = off_quality_row_fields(
        FoodQuality(additives=None, fetched_at="2026-11-01T00:00:00Z")
    )
    assert listed_none["additives_tags"] == []
    assert listed_none["allergens_tags"] == []
    assert unknown["additives_tags"] is None
    assert unknown["allergens_tags"] is None


def test_the_additives_part_scores_an_empty_list_and_skips_an_unknown_one() -> None:
    weights = ps.SCORE_PRESETS["balanced"]
    none_listed = ps.score_product(ps.ScoreQuality(additives=[]), weights)
    unknown = ps.score_product(ps.ScoreQuality(additives=None), weights)
    assert none_listed.breakdown[2].value == 100
    assert none_listed.breakdown[2].source == "no additives listed"
    assert unknown.breakdown[2].known is False
    assert "additives" in unknown.missing


def test_food_quality_from_hit_keeps_an_empty_list_apart_from_none() -> None:
    hit: dict[str, Any] = {
        "quality": {"additives_tags": [], "fetched_at": "2026-11-01T00:00:00Z"}
    }
    q = service.food_quality_from_hit(hit)
    assert q is not None
    assert q.additives == []
    assert q.allergens_tags is None
    assert service.food_quality_from_hit({"name": "x"}) is None


# ---- the product score (product-score.test.ts)


def test_a_fully_known_product_scores_with_the_preset_weights() -> None:
    quality = ps.ScoreQuality(
        nutriscore_grade="a",
        nova_group=1,
        ecoscore_grade="b",
        additives=[],
    )
    scored = ps.score_product(quality, ps.SCORE_PRESETS["balanced"])
    # 100*.40 + 100*.25 + 100*.20 + 70*.15 = 95.5 -> 96
    assert (scored.score, scored.label) == (96, "good")
    assert scored.parts_used == 4


def test_under_half_the_weight_known_is_not_enough_data() -> None:
    scored = ps.score_product(
        ps.ScoreQuality(ecoscore_grade="a"), ps.SCORE_PRESETS["balanced"]
    )
    assert scored.score is None
    assert scored.label == "not_enough_data"


def test_a_high_risk_additive_caps_the_part_at_40() -> None:
    scored = ps.score_product(
        ps.ScoreQuality(additives=[ps.ScoreAdditive("en:e250", "high")]),
        {"nutrition": 0, "processing": 0, "additives": 100, "environment": 0},
    )
    assert scored.breakdown[2].value == 40
    assert scored.breakdown[2].source == "1 additive(s), 1 high risk"
    assert scored.label == "middling"


def test_a_stored_choice_falls_back_member_then_household_then_balanced() -> None:
    custom = ps.parse_score_choice(
        {"preset": "custom", "weights": {"nutrition": 0, "processing": 0, "additives": 0, "environment": 0}}
    )  # fmt: skip
    assert custom == ps.ScoreChoice("custom", None)
    planet = ps.ScoreChoice("planet", None)
    assert ps.resolve_weights(custom, planet) == dict(ps.SCORE_PRESETS["planet"])
    assert ps.resolve_weights(None, None) == dict(ps.SCORE_PRESETS["balanced"])
    assert ps.parse_score_choice({"preset": "household"}) is None
    settings = ps.viewer_score_settings(
        ps.member_score_settings_from_row(
            {"preset": "household", "weights": None, "warn_traces": False}
        ),
        planet,
    )
    assert (settings.preset, settings.warn_traces, settings.compare_goals) == (
        "planet",
        False,
        True,
    )


# ---- product checks (product-checks.test.ts)


def _member(**kw: object) -> ps.ProductCheckMember:
    fields: dict[str, object] = {
        "id": "m1",
        "name": "Mia",
        "allergens": [],
        "dislikes": [],
    }
    fields.update(kw)
    return ps.ProductCheckMember(**fields)  # pyright: ignore[reportArgumentType]


def _product_check(**kw: object) -> ps.ProductCheckInput:
    fields: dict[str, object] = {
        "id": "f1",
        "name": "Peanut Cookies",
        "allergens_tags": None,
        "traces_tags": None,
    }
    fields.update(kw)
    return ps.ProductCheckInput(**fields)  # pyright: ignore[reportArgumentType]


def test_an_allergen_blocks_and_comes_first() -> None:
    notices = ps.check_product_for_member(
        _product_check(allergens_tags=["en:peanuts"], traces_tags=["en:milk"]),
        _member(allergens=["milk", "peanut"], dislikes=["peanuts"]),
        {},
    )
    assert [n.code for n in notices] == [
        "food.product_allergen",
        "food.product_trace",
        "food.product_dislike",
    ]
    assert ps.member_product_verdict(notices) == "avoid"
    assert ps.member_reason_line(notices) == "Contains Peanut · listed as an allergy"
    wire = ps.notice_wire(notices[0])
    assert wire["message"] == "Contains peanut — Mia."
    assert (wire["can_dismiss"], wire["dismiss"]) == (False, None)


def test_gluten_alone_is_a_possible_wheat_warning() -> None:
    notices = ps.check_product_for_member(
        _product_check(allergens_tags=["en:gluten"]), _member(allergens=["wheat"]), {}
    )
    assert [n.code for n in notices] == ["food.product_gluten"]
    assert ps.member_product_verdict(notices) == "careful"


def test_traces_are_skipped_when_the_member_turned_them_off() -> None:
    notices = ps.check_product_for_member(
        _product_check(traces_tags=["en:milk"]),
        _member(allergens=["milk"], warn_traces=False),
        {},
    )
    assert notices == []


def test_a_goal_notice_needs_a_serving_and_a_known_value() -> None:
    eggs = _product_check(
        name="Eggs", per_100g={"calories": 143, "protein_g": None}, serving_grams=50
    )
    notices = ps.check_product_for_member(
        eggs, _member(), {"calories": 1780.0, "protein_g": 100.0}
    )
    assert [n.params["nutrient"] for n in notices] == ["calories"]
    assert ps.notice_wire(notices[0])["message"] == (
        "71.5 calories, 1780 calories left today"
    )
    assert ps.member_reason_line(notices) == (
        "Fits today · 71.5 cal toward your 1852 cal"
    )
    unweighed = replace(eggs, serving_grams=None)
    assert ps.check_product_for_member(unweighed, _member(), {"calories": 1.0}) == []


def test_a_dislike_matches_whole_singular_words_only() -> None:
    product = _product_check(name="Blueberries & Cream")
    assert ps.product_matches_dislike(product, "blueberry")
    assert ps.product_matches_dislike(product, "berries and cream") is False
    assert ps.product_matches_dislike(product, "blueberries and cream")
    assert not ps.product_matches_dislike(product, "blue")


# ---- against the TypeScript originals in Bun, over a generated corpus


SEED = 20261202
WORDS = [
    "eggs", "egg", "large", "Grade A", "brown", "rice", "rolled", "oats", "berries",
    "blueberry", "half", "&", "half-and-half", "crème", "fraîche", "jalapeño",
    "O'Brien", "tomatoes", "potato", "squashes", "boxes", "molasses", "hummus",
    "glass", "cheese", "2%", "milk", "Ñame", "straße", "İstanbul", "ǅemal",
]  # fmt: skip
SPACES = [" ", "  ", "\t", chr(0xA0), chr(0x2003), chr(0xFEFF), "\n", ""]


def _name(rng: random.Random) -> str:
    words = rng.sample(WORDS, rng.randint(1, 4))
    out = rng.choice(SPACES)
    for word in words:
        out += (word.upper() if rng.random() < 0.2 else word) + rng.choice(SPACES[:-1])
    return out


def test_name_keys_match_typescript() -> None:
    rng = random.Random(SEED)  # noqa: S311 - a repeatable corpus, not a secret
    names = [_name(rng) for _ in range(400)]
    got = bun_eval(
        """
const src = server + "/src";
const f = await import(src + "/domain/foods.ts");
return input.map((n) => [f.normalizeFoodName(n), f.looseFoodKey(n),
    f.pluralFreeFoodKey(n), f.foodNameTokens(n)]);
""",
        names,
    )
    ours = [
        [
            service.normalize_food_name(n),
            service.loose_food_key(n),
            service.plural_free_food_key(n),
            service.food_name_tokens(n),
        ]
        for n in names
    ]
    assert ours == got


def test_the_word_search_ranks_as_typescript_does() -> None:
    rng = random.Random(SEED + 3)  # noqa: S311 - a repeatable corpus
    foods: list[dict[str, Any]] = []
    for i in range(60):
        foods.append(
            {
                "id": f"00000000-0000-4000-8000-{i:012d}",
                "name": " ".join(rng.sample(WORDS, rng.randint(1, 3))),
                "brand": rng.choice([None, "Kirkland", "Quaker", "Trader Joe's"]),
                "archivedAt": None if rng.random() < 0.9 else "2026-11-01T00:00:00Z",
                "aliases": [] if rng.random() < 0.7 else [rng.choice(WORDS)],
            }
        )
    queries = [
        rng.choice(WORDS)[: rng.randint(1, 6)] if rng.random() < 0.5 else _name(rng)
        for _ in range(120)
    ]
    got = bun_eval(
        """
const src = server + "/src";
const f = await import(src + "/domain/foods.ts");
const aliases = new Map(input.foods.map((x) => [x.id, x.aliases]));
return input.queries.map((q) => f.matchFoodsByWords(q, input.foods, aliases).map((x) => x.id));
""",
        {"foods": foods, "queries": queries},
    )
    catalog = [
        service.new_food(
            "h", "food", x["name"], brand=x["brand"], archived_at=x["archivedAt"]
        )
        for x in foods
    ]
    for row, x in zip(catalog, foods, strict=True):
        row.id = x["id"]
        row.name = x["name"]
    aliases = {x["id"]: x["aliases"] for x in foods}
    ours = [
        [f.id for f in service.match_foods_by_words(q, catalog, aliases)]
        for q in queries
    ]
    assert ours == got


# ---- a merge on twin databases
# A merge on two copies of one seed: the TypeScript server's ``mergeFoods`` on one,
# the api's on the other, then every public table compared row for row.
#
# The dropped food is referenced from every column that has a foreign key to
# ``public.foods`` (read off the catalog, so a new key fails the seed check until the
# seed covers it). Two merges run on each copy: a plain food with a product and
# every kind of reference, and a product that is another food's usual (the only way
# ``foods.usual_product_id`` can name a food).


def _id(table: int, n: int) -> str:
    return f"00000000-0000-4000-8{table:03d}-{n:012d}"


KEEP, DROP, PRODUCT = _id(950, 1), _id(950, 2), _id(950, 3)
PLAIN, KEEP2, DROP2 = _id(950, 4), _id(950, 5), _id(950, 6)
RECIPE, INGREDIENT, LOCATION = _id(951, 1), _id(951, 2), _id(951, 3)
STORE, SECTION, MEAL, ITEM = _id(951, 4), _id(951, 5), _id(951, 6), _id(951, 7)

MERGES = [(KEEP, DROP), (KEEP2, DROP2)]
DROPPED = {DROP, DROP2}


def _seed(conn: psycopg.Connection) -> None:
    p: dict[str, Any] = {
        "h": HOUSEHOLD_ID,
        "o": OWNER_ID,
        "m": MEMBER_ID,
        "keep": KEEP,
        "drop": DROP,
        "product": PRODUCT,
        "plain": PLAIN,
        "keep2": KEEP2,
        "drop2": DROP2,
        "recipe": RECIPE,
        "ingredient": INGREDIENT,
        "location": LOCATION,
        "store": STORE,
        "section": SECTION,
        "meal": MEAL,
        "item": ITEM,
    }
    statements = [
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "calories, protein_g, nutrition_source) values "
        "(%(keep)s, %(h)s, 'food', 'Eggs', 'eggs', 143, null, 'manual'), "
        "(%(drop)s, %(h)s, 'food', 'Large Eggs', 'large eggs', 150, 12.5, 'manual'), "
        "(%(plain)s, %(h)s, 'food', 'Oats', 'oats', null, null, null)",
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "generic_food_id, grams_per_each) values "
        "(%(product)s, %(h)s, 'food', 'Farm Large Eggs', 'farm large eggs', "
        "%(drop)s, 55), "
        "(%(keep2)s, %(h)s, 'food', 'Quaker Oats', 'quaker oats', null, null), "
        "(%(drop2)s, %(h)s, 'food', 'Quaker Rolled Oats', 'quaker rolled oats', "
        "%(plain)s, null)",
        "update public.foods set usual_product_id = %(drop2)s where id = %(plain)s",
        "insert into public.food_barcodes (household_id, barcode, food_id) values "
        "(%(h)s, '12345678', %(drop)s), (%(h)s, '87654321', %(drop2)s)",
        "insert into public.food_aliases (household_id, food_id, alias) values "
        "(%(h)s, %(drop)s, 'jumbo eggs')",
        "insert into public.fridge_locations (id, household_id, name) "
        "values (%(location)s, %(h)s, 'Fridge')",
        "insert into public.fridge_items (id, household_id, location_id, kind, "
        "display_name, amount, unit, food_id) values "
        "(%(item)s, %(h)s, %(location)s, 'food', 'Large eggs', 6, 'each', %(drop)s)",
        "insert into public.stock_movements (household_id, food_id, fridge_item_id, "
        "delta, unit, reason) values (%(h)s, %(drop)s, %(item)s, 6, 'each', "
        "'purchase')",
        "insert into public.grocery_stores (id, household_id, name) "
        "values (%(store)s, %(h)s, 'Main')",
        "insert into public.grocery_sections (id, household_id, store_id, name) "
        "values (%(section)s, %(h)s, %(store)s, 'Dairy')",
        "insert into public.grocery_lines (household_id, store_id, section_id, kind, "
        "display_name, amount, unit, food_id) values (%(h)s, %(store)s, "
        "%(section)s, 'food', 'Large eggs', 12, 'each', %(drop)s)",
        "insert into public.recipes (id, household_id, creator_id, name, "
        "yield_portions, verification) values (%(recipe)s, %(h)s, %(o)s, "
        "'Omelette', 2, 'verified')",
        "insert into public.recipe_ingredients (id, household_id, recipe_id, kind, "
        "display_name, amount, unit, food_id) values (%(ingredient)s, %(h)s, "
        "%(recipe)s, 'food', 'Large eggs', 3, 'each', %(drop)s)",
        "insert into public.recipe_variant_overrides (household_id, recipe_id, "
        "user_id, ingredient_id, action, food_id, display_name) values "
        "(%(h)s, %(recipe)s, %(m)s, null, 'add', %(drop)s, 'Large eggs')",
        "insert into public.member_dislikes (household_id, user_id, display_name, "
        "food_id) values (%(h)s, %(m)s, 'Large eggs', %(drop)s)",
        "insert into public.meals (id, user_id, description) "
        "values (%(meal)s, %(m)s, 'Omelette')",
        "insert into public.meal_items (meal_id, user_id, household_id, food_id, "
        "label) values (%(meal)s, %(m)s, %(h)s, %(drop)s, 'Large eggs')",
    ]
    for statement in statements:
        conn.execute(cast("Any", statement), p)


def _keys_to_foods(conn: psycopg.Connection) -> list[tuple[str, str]]:
    found = conn.execute(
        "select c.conrelid::regclass::text, a.attname::text "
        "from pg_constraint c "
        "join pg_attribute a on a.attrelid = c.conrelid and a.attnum = any(c.conkey) "
        "where c.contype = 'f' and c.confrelid = 'public.foods'::regclass "
        "order by 1, 2"
    ).fetchall()
    return [(str(t).removeprefix("public."), str(c)) for t, c in found]


def _uncovered(conn: psycopg.Connection) -> list[tuple[str, str]]:
    """Every column with a foreign key to foods that names no dropped food."""
    missing: list[tuple[str, str]] = []
    for table, column in _keys_to_foods(conn):
        query = sql.SQL(
            "select count(*) from public.{} where {}::text = any(%s)"
        ).format(sql.Identifier(table), sql.Identifier(column))
        row = conn.execute(query, (sorted(DROPPED),)).fetchone()
        if not row or not row[0]:
            missing.append((table, column))
    return missing


@dataclass(frozen=True, slots=True)
class Twins:
    api: RealDb
    ts_owner_url: str
    ts_app_url: str
    seed_url: str


def _database(pg: TempPostgres, template: str) -> str:
    import uuid

    name = f"twin_{uuid.uuid4().hex[:10]}"
    with pg.admin() as conn:
        conn.execute(
            sql.SQL("create database {} template {}").format(
                sql.Identifier(name), sql.Identifier(template)
            )
        )
    return name


def _drop(pg: TempPostgres, name: str) -> None:
    with pg.admin() as conn:
        conn.execute(
            sql.SQL("drop database if exists {} with (force)").format(
                sql.Identifier(name)
            )
        )


@pytest.fixture
async def twins(pg: TempPostgres, migrated_core_template: str) -> AsyncIterator[Twins]:
    seed = _database(pg, migrated_core_template)
    names = [seed]
    pools: Pools | None = None
    try:
        seed_url = pg.url_for("postgres", seed)
        seed_household(RealDb(seed_url, "", cast("Pools", None)))
        with psycopg.connect(seed_url, autocommit=True) as conn:
            _seed(conn)
        api_name, ts_name = _database(pg, seed), _database(pg, seed)
        names += [api_name, ts_name]
        api_owner = pg.url_for("postgres", api_name)
        api_app = pg.url_for(APP_ROLE, api_name)
        pools = await Pools.open(api_owner, api_app)
        db.install(pools)
        yield Twins(
            api=RealDb(owner_url=api_owner, app_url=api_app, pools=pools),
            ts_owner_url=pg.url_for("postgres", ts_name),
            ts_app_url=pg.url_for(APP_ROLE, ts_name),
            seed_url=seed_url,
        )
    finally:
        if pools is not None:
            db.uninstall()
            await pools.close()
        for name in reversed(names):
            _drop(pg, name)


def _snapshot(url: str, since: datetime) -> dict[str, list[str]]:
    """Every public table's rows as sorted JSON; a time written during the merge
    reads ``<during>`` (each server stamps its own clock)."""
    out: dict[str, list[str]] = {}
    with psycopg.connect(url, autocommit=True) as conn:
        tables = [
            str(t)
            for (t,) in conn.execute(
                "select tablename from pg_tables where schemaname = 'public' order by 1"
            ).fetchall()
        ]
        for table in tables:
            times = {
                str(c)
                for (c,) in conn.execute(
                    "select column_name from information_schema.columns "
                    "where table_schema = 'public' and table_name = %s "
                    "and data_type like 'timestamp%%'",
                    (table,),
                ).fetchall()
            }
            query = sql.SQL("select to_jsonb(t) from public.{} t").format(
                sql.Identifier(table)
            )
            rows: list[str] = []
            for (row,) in conn.execute(query).fetchall():
                record = cast("dict[str, Any]", row)
                for column in times:
                    value = record.get(column)
                    if value is not None and datetime.fromisoformat(value) >= since:
                        record[column] = "<during>"
                rows.append(json.dumps(record, sort_keys=True))
            out[table] = sorted(rows)
    return out


def _now(url: str) -> datetime:
    with psycopg.connect(url, autocommit=True) as conn:
        row = conn.execute("select clock_timestamp()").fetchone()
    assert row is not None
    return cast("datetime", row[0])


_TS_MERGE = """
const { liveFoodsStore } = await import(src + "/db/foods.ts");
const { mergeFoods } = await import(src + "/domain/foods.ts");
for (const [keep, drop] of input.merges) {
    await mergeFoods(liveFoodsStore(), input.householdId, keep, drop);
}
return null;
"""


async def test_a_merge_leaves_the_same_rows_on_both_servers(
    twins: Twins, tmp_path: Path
) -> None:
    with psycopg.connect(twins.seed_url, autocommit=True) as conn:
        assert _uncovered(conn) == [], (
            "a column with a foreign key to foods names no dropped food: seed it"
        )
    since = _now(twins.api.owner_url)
    run_ts(
        twins.ts_owner_url,
        twins.ts_app_url,
        tmp_path,
        _TS_MERGE,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        merges=MERGES,
    )
    for keep, drop in MERGES:
        async with run(UserActor(OWNER_ID, HOUSEHOLD_ID)) as tx:
            await service.merge_foods(FoodsStore(tx), HOUSEHOLD_ID, keep, drop)
    ts = _snapshot(twins.ts_owner_url, since)
    api = _snapshot(twins.api.owner_url, since)
    differences = {
        table: {
            "ts_only": sorted(set(rows) - set(api.get(table, []))),
            "api_only": sorted(set(api.get(table, [])) - set(rows)),
        }
        for table, rows in ts.items()
        if rows != api.get(table)
    }
    assert differences == {}
    # The merge did merge: nothing live still names a dropped food.
    with psycopg.connect(twins.api.owner_url, autocommit=True) as conn:
        left = [
            key
            for key in _keys_to_foods(conn)
            if key not in {("foods", "generic_food_id"), ("foods", "usual_product_id")}
            and conn.execute(
                sql.SQL(
                    "select count(*) from public.{} where {}::text = any(%s)"
                ).format(sql.Identifier(key[0]), sql.Identifier(key[1])),
                (sorted(DROPPED),),
            ).fetchone()
            != (0,)
        ]
    assert left == []


async def test_a_fold_rounds_a_half_step_up_as_math_round_does(
    real_db: RealDb,
) -> None:
    # One member added both foods to a recipe: the kept row takes the sum, rounded
    # to 1e-6 by Math.round, so 0.5 + 0.0000025 is 0.500003 (Python's round,
    # halves to even, gives 0.500002).
    seed_household(real_db)
    p = {"h": HOUSEHOLD_ID, "o": OWNER_ID, "m": MEMBER_ID, "keep": KEEP}
    p |= {"drop": DROP, "recipe": RECIPE}
    for statement in (
        "insert into public.foods (id, household_id, kind, name, normalized_name) "
        "values (%(keep)s, %(h)s, 'food', 'Salt', 'salt'), "
        "(%(drop)s, %(h)s, 'food', 'Sea Salt', 'sea salt')",
        "insert into public.recipes (id, household_id, creator_id, name, "
        "yield_portions, verification) values (%(recipe)s, %(h)s, %(o)s, "
        "'Brine', 2, 'verified')",
        "insert into public.recipe_variant_overrides (household_id, recipe_id, "
        "user_id, ingredient_id, action, food_id, display_name, amount, unit) values "
        "(%(h)s, %(recipe)s, %(m)s, null, 'add', %(keep)s, 'Salt', 0.5, 'g'), "
        "(%(h)s, %(recipe)s, %(m)s, null, 'add', %(drop)s, 'Sea salt', 0.0000025, 'g')",
    ):
        real_db.execute(statement, p)
    async with run(UserActor(OWNER_ID, HOUSEHOLD_ID)) as tx:
        await service.merge_foods(FoodsStore(tx), HOUSEHOLD_ID, KEEP, DROP)
    assert real_db.rows(
        "select food_id::text, amount::text, unit from public.recipe_variant_overrides"
    ) == [(KEEP, "0.500003", "g")]
