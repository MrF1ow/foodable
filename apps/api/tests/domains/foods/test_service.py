"""The catalog's pure rules, ported from ``domain/foods*.test.ts``,
``quantity.test.ts`` and ``product-*.test.ts``: name identity, same-food, usuals,
nutrition per 100 (null is unknown), units through ``to_grams`` and the OFF quality
columns (``[]`` against ``None``)."""

import json
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import psycopg
import pytest
from psycopg import sql

from foodable_api.core import db, food_source
from foodable_api.core import product_score as ps
from foodable_api.core.actor import UserActor
from foodable_api.core.db import Pools, run
from foodable_api.core.quantity import (
    Factors,
    ServingLine,
    convert_quantity,
    from_grams,
    to_grams,
)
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
from tests.domains.foods.conftest import (
    CREAM_OFF,
    EGG_OFF,
    EGGS,
    KIRKLAND,
    LARGE_EGGS,
    MILK,
    PER_SERVING_OFF,
)
from tests.support.bun_eval import bun_eval
from tests.support.pg import APP_ROLE, TempPostgres, copy_database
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


def test_usual_rows_list_products_by_name_and_the_usual_once_set() -> None:
    """d3bb0311 suggest-usual.test.ts: only foods with products are rows."""
    eggs = new_food(HH, "food", "Eggs")
    milk = new_food(HH, "food", "Milk", calories=50)
    cilantro = new_food(HH, "food", "Cilantro")
    kirkland = _product(eggs, "Kirkland Large Eggs")
    great_value = _product(eggs, "Great Value Eggs")
    listed = [eggs, milk, kirkland, great_value, cilantro]
    rows, addable = usual_product_rows(listed)
    assert [(r.food.name, r.usual) for r in rows] == [("Eggs", None)]
    assert [p.name for p in rows[0].products] == [
        "Great Value Eggs",
        "Kirkland Large Eggs",
    ]
    assert [f.name for f in addable] == ["Cilantro", "Milk"]
    chosen = [replace(eggs, usual_product_id=kirkland.id), *listed[1:]]
    rows, _ = usual_product_rows(chosen)
    assert rows[0].usual is not None
    assert rows[0].usual.name == "Kirkland Large Eggs"
    rows, _ = usual_product_rows([kirkland, great_value])
    assert rows == []


def test_a_scanned_or_barcoded_plain_food_is_not_addable_but_a_typed_one_is() -> None:
    cilantro = new_food(HH, "food", "Cilantro")
    carton = new_food(
        HH, "food", "Cage Free Grade A Large Eggs", off_source_id="070852010016"
    )
    milk = new_food(HH, "food", "Milk")
    _, addable = usual_product_rows(
        [cilantro, carton, milk], barcoded_food_ids={milk.id}
    )
    assert [f.id for f in addable] == [cilantro.id]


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
        "update public.foods set usual_product_id = %(drop2)s, "
        "fallback_product_id = %(drop2)s where id = %(plain)s",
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
    return copy_database(pg, template, "twin")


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
    # The merge did merge: nothing live still names a dropped food. A food's stored
    # fallback product is left as it was (a read treats an archived one as none, so
    # the food reads its own numbers), as the TS server leaves it.
    with psycopg.connect(twins.api.owner_url, autocommit=True) as conn:
        left = [
            key
            for key in _keys_to_foods(conn)
            if key
            not in {
                ("foods", "generic_food_id"),
                ("foods", "usual_product_id"),
                ("foods", "fallback_product_id"),
            }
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


async def test_a_read_only_listing_reads_and_resolves_the_catalog_once(
    real_db: RealDb,
) -> None:
    # The shell view lists the catalog for three notice kinds in one request: inside
    # read_only_listing the household's foods are read and resolved once.
    seed_household(real_db)
    real_db.execute(
        "insert into public.foods (household_id, kind, name, normalized_name, "
        "calories) values (%(h)s, 'food', 'Oats', 'oats', 379), "
        "(%(h)s, 'food', 'Milk', 'milk', 64)",
        {"h": HOUSEHOLD_ID},
    )
    reads = 0

    class Counting(FoodsStore):
        async def list_foods(self, household_id: str) -> list[dict[str, Any]]:
            nonlocal reads
            reads += 1
            return await super().list_foods(household_id)

    async with run(UserActor(OWNER_ID, HOUSEHOLD_ID)) as tx:
        store = Counting(tx)
        with service.read_only_listing():
            first = await service.list_foods(store, HOUSEHOLD_ID)
            again = await service.list_foods(store, HOUSEHOLD_ID)
            first.clear()  # a caller's own list: the next one is whole
            third = await service.list_foods(store, HOUSEHOLD_ID)
            resolved = service.effective_foods_from_listed(again)
            resolved_again = service.effective_foods_from_listed(third)
        assert reads == 1
        assert [f.name for f in again] == [f.name for f in third] == ["Milk", "Oats"]
        assert resolved_again == resolved
        assert next(iter(resolved_again.values())) is next(iter(resolved.values()))
        after = await service.list_foods(store, HOUSEHOLD_ID)
        assert reads == 2
        assert service.effective_foods_from_listed(after) is not resolved


def test_a_copied_food_shares_no_changeable_part_with_its_source() -> None:
    source = service.Food(
        id="00000000-0000-4000-8000-000000000001",
        household_id="00000000-0000-4000-8000-000000000002",
        kind="food",
        name="Milk",
        normalized_name="milk",
        allergens=["milk"],
        off_nutrient_levels={"fat": "low"},
        usual_amount=service.UsualAmount(2.0, "l"),
        off_quality=service.FoodQuality(
            additives=[service.Additive("e330", None)], labels_tags=["en:organic"]
        ),
    )
    copied = service.copy_food(source)
    assert copied == source
    assert copied.usual_amount is not None
    assert copied.off_quality is not None
    assert copied.off_quality.additives is not None
    copied.allergens.append("soy")
    copied.off_nutrient_levels = {**(copied.off_nutrient_levels or {})}
    copied.usual_amount.amount = 3.0
    copied.off_quality.additives[0].risk = "high"
    assert copied.off_quality.labels_tags is not None
    copied.off_quality.labels_tags.append("en:vegan")
    assert source.allergens == ["milk"]
    assert source.usual_amount == service.UsualAmount(2.0, "l")
    assert source.off_quality == service.FoodQuality(
        additives=[service.Additive("e330", None)], labels_tags=["en:organic"]
    )


# ----------------------------------------------------------------------------
# A usual's restock schedule and its last restocked day against the real
# database, ported from d3bb0311's foods-usual-schedule.test.ts
# ("applyUsualSchedulePatch validation", "setUsualSchedule", "markUsualRestocked").
# ----------------------------------------------------------------------------


ME = UserActor(OWNER_ID, HH)


async def mark(food_id: str, on: str) -> service.Food | None:
    async with run(ME) as tx:
        return await service.mark_usual_restocked(FoodsStore(tx), HH, food_id, on)


async def schedule(food_id: str, **form: Any) -> service.Food:
    args: dict[str, Any] = {
        "schedule": None,
        "every_weeks": None,
        "paused": False,
        "low_level": None,
    }
    args.update(form)
    async with run(ME) as tx:
        return await service.set_restock_schedule(FoodsStore(tx), HH, food_id, **args)


def restocked(real: RealDb, food_id: str) -> str | None:
    day = real.scalar(
        "select last_restocked_on::text from public.foods where id = %s", (food_id,)
    )
    return None if day is None else str(day)


async def test_the_restocked_day_stamps_the_plain_food(seeded: RealDb) -> None:
    saved = await mark(EGGS, "2026-11-10")
    assert saved is not None
    assert saved.last_restocked_on == "2026-11-10"
    assert restocked(seeded, EGGS) == "2026-11-10"


async def test_a_product_stamps_its_plain_food_not_itself(seeded: RealDb) -> None:
    saved = await mark(KIRKLAND, "2026-11-10")
    assert saved is not None
    assert saved.id == EGGS
    assert restocked(seeded, EGGS) == "2026-11-10"
    assert restocked(seeded, KIRKLAND) is None


async def test_the_restocked_day_only_moves_forward(seeded: RealDb) -> None:
    same = await mark(EGGS, "2026-11-02")
    assert same is not None
    assert same.last_restocked_on == "2026-11-02"
    older = await mark(EGGS, "2026-10-01")
    assert older is not None
    assert older.last_restocked_on == "2026-11-02"
    assert restocked(seeded, EGGS) == "2026-11-02"


async def test_a_food_with_no_schedule_still_records_the_day(seeded: RealDb) -> None:
    saved = await mark(MILK, "2026-11-10")
    assert saved is not None
    assert (saved.last_restocked_on, saved.restock_schedule) == ("2026-11-10", None)


async def test_an_unknown_or_archived_food_is_none_and_a_bad_day_is_refused(
    seeded: RealDb,
) -> None:
    assert await mark("00000000-0000-4000-8000-0000000000ee", "2026-11-10") is None
    for bad in ("2026-02-31", ""):
        with pytest.raises(
            service.FoodsInputError, match=r"Enter the date as YYYY-MM-DD."
        ):
            await mark(EGGS, bad)
    seeded.execute("update public.foods set archived_at = now() where id = %s", (MILK,))
    assert await mark(MILK, "2026-11-10") is None


async def test_no_schedule_but_every_n_weeks_takes_a_number_of_weeks(
    seeded: RealDb,
) -> None:
    for kind in ("weekly", "monthly", None):
        with pytest.raises(
            service.FoodsInputError,
            match=r"Only an every N weeks schedule takes a number",
        ):
            await schedule(EGGS, schedule=kind, every_weeks="2")
    assert (
        seeded.scalar(
            "select restock_schedule from public.foods where id = %s", (EGGS,)
        )
        is None
    )


async def test_a_schedule_that_changes_nothing_writes_nothing(seeded: RealDb) -> None:
    first = await schedule(EGGS, schedule="weekly")
    again = await schedule(EGGS, schedule="weekly")
    assert again.updated_at == first.updated_at
    assert again.restock_schedule == "weekly"


# ----------------------------------------------------------------------------
# Adding a usual from a scanned or found row against the real database, ported
# from d3bb0311's usual-add.test.ts "addUsualFromProduct" (which ran on the
# memory store).
# ----------------------------------------------------------------------------


async def add(product_id: str, **over: Any) -> service.Food:
    args: dict[str, Any] = {
        "product_id": product_id,
        "food_id": None,
        "new_food_name": None,
        "new_food": False,
        "purchase": None,
        "created_by": OWNER_ID,
        "notify": None,
    }
    args.update(over)
    async with run(ME) as tx:
        return await service.add_usual_from_product(FoodsStore(tx), HH, **args)


def row(real: RealDb, food_id: str) -> tuple[Any, ...]:
    return real.rows(
        "select generic_food_id::text, usual_product_id::text, usual_added_at::text"
        " from public.foods where id = %s",
        (food_id,),
    )[0]


async def test_a_plain_food_named_as_itself_is_the_usual_as_it_is_and_stamped(
    seeded: RealDb,
) -> None:
    food = await add(MILK)
    assert food.id == MILK
    assert (food.generic_food_id, food.usual_product_id) == (None, None)
    assert food.usual_added_at is not None
    generic, usual, stamp = row(seeded, MILK)
    assert (generic, usual) == (None, None)
    assert stamp is not None


async def test_naming_the_plain_food_itself_by_id_or_by_name_is_the_same_self_add(
    seeded: RealDb,
) -> None:
    by_id = await add(MILK, food_id=MILK)
    assert (by_id.id, by_id.generic_food_id) == (MILK, None)
    by_name = await add(MILK, new_food_name="mILK")
    assert by_name.id == MILK
    assert by_name.usual_added_at is not None
    assert (
        seeded.scalar("select count(*) from public.foods where name ilike 'milk'") == 1
    )


async def test_re_adding_a_plain_food_re_stamps_the_usual(seeded: RealDb) -> None:
    await add(MILK)
    seeded.execute(
        "update public.foods set usual_added_at = '2020-01-01T00:00:00Z' where id = %s",
        (MILK,),
    )
    again = await add(MILK)
    assert again.usual_added_at is not None
    assert again.usual_added_at > "2020-01-01T00:00:00"


async def test_naming_another_food_for_a_plain_row_links_it_under_that_food(
    seeded: RealDb,
) -> None:
    food = await add(LARGE_EGGS, food_id=MILK)
    assert (food.id, food.usual_product_id) == (MILK, LARGE_EGGS)
    assert row(seeded, LARGE_EGGS)[0] == MILK
    # Filing a product under a food does not stamp it.
    assert food.usual_added_at is None


async def test_a_product_already_filed_goes_to_its_food_with_no_food_named(
    seeded: RealDb,
) -> None:
    food = await add(KIRKLAND)
    assert (food.id, food.usual_product_id) == (EGGS, KIRKLAND)
    assert row(seeded, KIRKLAND)[0] == EGGS


async def test_a_new_food_with_a_blank_name_is_refused(seeded: RealDb) -> None:
    with pytest.raises(service.UsualInputError, match=r"Name the new food."):
        await add(KIRKLAND, new_food=True, new_food_name="   ")
    assert row(seeded, KIRKLAND)[0] == EGGS


async def _off_row(name: str, barcode: str, brand: str | None) -> service.Food:
    async with run(ME) as tx:
        return await service.insert_food(
            FoodsStore(tx),
            new_food(HH, "food", name, brand=brand, off_source_id=barcode),
        )


async def test_a_scanned_branded_product_is_never_added_as_its_own_usual(
    seeded: RealDb,
) -> None:
    nutella = await _off_row("Nutella", "3017620422003", "Ferrero")
    with pytest.raises(service.UsualInputError) as refused:
        await add(nutella.id, food_id=nutella.id)
    assert refused.value.ext == {"field": "food"}
    assert row(seeded, nutella.id) == (None, None, None)


async def test_an_unbranded_scanned_product_the_household_lacks_is_added_under_its_name(
    seeded: RealDb,
) -> None:
    bananas = await _off_row("Bananas", "00004011", None)
    food = await add(bananas.id, new_food=True, new_food_name="Bananas")
    assert food.id == bananas.id
    assert row(seeded, bananas.id)[:2] == (None, None)
    assert row(seeded, bananas.id)[2] is not None


# ----------------------------------------------------------------------------
# The usual store and amount a food is read with, ported from d3bb0311's
# foods-usual-purchase.test.ts ("parseUsualPurchase / effectiveFood / merge usual
# purchase"; it ran on the memory store, these read effective_food and
# merged_food_fields directly).
# ----------------------------------------------------------------------------


def _usual(
    name: str, store: str | None, amount: tuple[float, str] | None, **over: Any
) -> service.Food:
    return new_food(
        HH,
        "food",
        name,
        usual_store_id=store,
        usual_amount=None if amount is None else service.UsualAmount(*amount),
        **over,
    )


def _pair(eff: service.EffectiveFood) -> tuple[str | None, tuple[float, str] | None]:
    amount = eff.food.usual_amount
    return (
        eff.food.usual_store_id,
        None if amount is None else (amount.amount, amount.unit),
    )


def _read(food: service.Food, *others: service.Food) -> service.EffectiveFood:
    return service.effective_food(food, {f.id: f for f in (food, *others)})


def test_the_usual_product_s_store_and_amount_win_as_a_whole_pair() -> None:
    plain = _usual("Eggs", "store-plain", (6, "g"))
    product = _usual("Kirkland Eggs", "store-k", (24, "each"), generic_food_id=plain.id)
    plain = replace(plain, usual_product_id=product.id)
    assert _pair(_read(plain, product)) == ("store-k", (24, "each"))


def test_each_field_the_product_leaves_blank_falls_back_to_the_plain_food() -> None:
    plain = _usual("Eggs", "s-fallback", None)
    product = _usual("Dozen", None, (12, "each"), generic_food_id=plain.id)
    plain = replace(plain, usual_product_id=product.id)
    assert _pair(_read(plain, product)) == ("s-fallback", (12, "each"))
    plain2 = _usual("Eggs", "s-p", (6, "each"))
    loose = _usual("Loose", "s-prod", None, generic_food_id=plain2.id)
    plain2 = replace(plain2, usual_product_id=loose.id)
    assert _pair(_read(plain2, loose)) == ("s-prod", (6, "each"))
    plain3 = _usual("Eggs", None, (6, "g"))
    kirkland = _usual("Kirkland", "s-b", None, generic_food_id=plain3.id)
    plain3 = replace(plain3, usual_product_id=kirkland.id)
    assert _pair(_read(plain3, kirkland)) == ("s-b", (6, "g"))


def test_a_food_with_no_usual_product_and_a_product_read_their_own_fields() -> None:
    solo = _usual("Solo", "s-s", (3, "L"))
    assert _pair(_read(solo)) == ("s-s", (3, "L"))
    plain = _usual("Eggs", None, (1, "each"))
    brand = _usual("Brand", None, (2, "each"), generic_food_id=plain.id)
    assert _pair(_read(brand, plain)) == (None, (2, "each"))


def test_an_archived_a_foreign_or_a_missing_usual_product_leaves_the_food_its_own() -> (
    None
):
    plain = _usual("Eggs", "s-plain", (6, "g"))
    old = _usual(
        "Old brand",
        "s-arch",
        (99, "each"),
        generic_food_id=plain.id,
        archived_at="2026-11-01T00:00:00.000Z",
    )
    assert _pair(_read(replace(plain, usual_product_id=old.id), old)) == (
        "s-plain",
        (6, "g"),
    )
    milk = _usual("Milk", None, None)
    alien = _usual("Alien milk", None, (1, "L"), generic_food_id=milk.id)
    eggs = _usual("Eggs", None, (6, "each"), usual_product_id=alien.id)
    assert _pair(_read(eggs, alien, milk)) == (None, (6, "each"))
    lost = _usual("Eggs", "s1", (1, "each"), usual_product_id=service.new_id())
    assert _pair(_read(lost)) == ("s1", (1, "each"))


def test_a_merge_keeps_the_kept_food_s_usual_pair_else_takes_the_dropped_one_s() -> (
    None
):
    keep = _usual("Keep", None, None)
    drop = _usual("Drop", "s-d", (2, "lb"))
    merged = service.merged_food_fields(keep, drop)
    assert merged["usual_store_id"] == "s-d"
    assert merged["usual_amount"] == service.UsualAmount(2, "lb")
    keep2 = _usual("Keep", "s-k", (1, "each"))
    drop2 = _usual("Drop", "s-d", (9, "g"))
    merged2 = service.merged_food_fields(keep2, drop2)
    assert merged2["usual_store_id"] == "s-k"
    assert merged2["usual_amount"] == service.UsualAmount(1, "each")


# ----------------------------------------------------------------------------
# Whether a food is a usual, ported from d3bb0311's foods.test.ts "isUsualFood"
# (a counting memory store; here a counting store over the real database).
# ----------------------------------------------------------------------------


class _CountingStore(FoodsStore):
    listings = 0

    async def list_foods(self, household_id: str) -> list[dict[str, Any]]:
        type(self).listings += 1
        return await super().list_foods(household_id)


async def _is_usual(food: service.Food) -> bool:
    async with run(ME) as tx:
        return await service.is_usual_food(_CountingStore(tx), HH, food)


async def _food(food_id: str) -> service.Food:
    async with run(ME) as tx:
        found = await service.find_food_by_id(FoodsStore(tx), HH, food_id)
    return found


async def test_a_stamped_food_or_one_with_a_usual_product_is_decided_from_its_row(
    seeded: RealDb,
) -> None:
    seeded.execute(
        "update public.foods set usual_added_at = '2026-11-01T10:00:00Z' where id = %s",
        (MILK,),
    )
    _CountingStore.listings = 0
    assert await _is_usual(await _food(MILK))
    assert await _is_usual(await _food(EGGS))
    assert _CountingStore.listings == 0


async def test_a_food_with_only_a_product_filed_under_it_is_found_in_the_catalog(
    seeded: RealDb,
) -> None:
    _CountingStore.listings = 0
    assert not await _is_usual(await _food(MILK))
    seeded.execute(
        "update public.foods set generic_food_id = %s where id = %s", (MILK, LARGE_EGGS)
    )
    assert await _is_usual(await _food(MILK))
    assert _CountingStore.listings == 2


async def test_an_archived_product_makes_no_usual_and_a_product_or_archived_food_is_none(
    seeded: RealDb,
) -> None:
    seeded.execute(
        "update public.foods set generic_food_id = %s, archived_at = now() "
        "where id = %s",
        (MILK, LARGE_EGGS),
    )
    milk = await _food(MILK)
    assert not await _is_usual(milk)
    kirkland = await _food(KIRKLAND)
    assert not await _is_usual(
        replace(kirkland, usual_added_at="2026-11-01T10:00:00.000Z")
    )
    assert not await _is_usual(
        replace(
            milk,
            archived_at="2026-11-02T10:00:00.000Z",
            usual_added_at="2026-11-01T10:00:00.000Z",
        )
    )


# ----------------------------------------------------------------------------
# What makes a food a usual, ported from d3bb0311's usual-add.test.ts "usual
# membership" and "a typed usual's grocery line" (which ran on the memory store).
# Its "bulk removeUsuals" case is not here: no bulk Usuals removal is left in the
# web or the api.
# ----------------------------------------------------------------------------


@pytest.fixture
def bare(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    return real_db


async def _foods[T](fn: Callable[[FoodsStore], Awaitable[T]]) -> T:
    async with run(ME) as tx:
        return await fn(FoodsStore(tx))


async def _plain_food(name: str, **over: Any) -> service.Food:
    return await _foods(
        lambda s: service.insert_food(s, new_food(HH, "food", name, **over))
    )


async def _branded(name: str, **over: Any) -> service.Food:
    over.setdefault("brand", "Brand")
    return await _plain_food(name, **over)


async def _listed() -> list[service.Food]:
    return await _foods(lambda s: service.list_foods(s, HH))


async def _membership() -> tuple[list[service.UsualProductRow], list[service.Food]]:
    return service.usual_product_rows(await _listed())


async def _get(food_id: str) -> service.Food:
    return next(f for f in await _listed() if f.id == food_id)


async def _by_hand(name: str = "Half & Half") -> service.Food:
    entry = service.ByHand(
        name=name,
        basis="per_100ml",
        serving_amount=None,
        serving_unit=None,
        calories=130,
        protein_g=3,
        carbs_g=4,
        fat_g=11,
        barcode=None,
        purchase=None,
        created_by=None,
    )
    return await _foods(lambda s: service.add_usual_by_hand(s, HH, entry, None))


async def _link(product_id: str, food_id: str | None) -> service.Food:
    return await _foods(lambda s: service.link_product(s, HH, product_id, food_id))


async def _remove_product(food_id: str, product_id: str) -> None:
    await _foods(lambda s: service.remove_product(s, HH, food_id, product_id))


async def _remove_usual(food_id: str) -> None:
    await _foods(lambda s: service.remove_usual(s, HH, food_id))


async def test_a_food_with_products_is_a_usual_whatever_its_stamp(bare: RealDb) -> None:
    eggs = await _plain_food("Eggs")
    await _branded("Kirkland Eggs", generic_food_id=eggs.id)
    rows, _ = await _membership()
    assert [r.food.id for r in rows] == [eggs.id]
    assert rows[0].food.usual_added_at is None


async def test_a_plain_food_with_no_products_and_no_stamp_stays_addable(
    bare: RealDb,
) -> None:
    salt = await _plain_food("Salt")
    rows, addable = await _membership()
    assert rows == []
    assert [f.id for f in addable] == [salt.id]


async def test_removing_the_only_product_of_a_scanned_usual_takes_it_off_the_list(
    bare: RealDb,
) -> None:
    milk = await _plain_food("Milk")
    scanned = await _branded("Horizon Milk")
    await add(scanned.id, food_id=milk.id)
    await _remove_product(milk.id, scanned.id)
    after = await _get(milk.id)
    assert (after.usual_added_at, after.usual_product_id) == (None, None)
    rows, addable = await _membership()
    assert rows == []
    assert milk.id in [f.id for f in addable]


async def test_removing_a_scanned_plain_food_s_only_stamp_is_remove_usual(
    bare: RealDb,
) -> None:
    oat = await _plain_food("Oat milk")
    await add(oat.id)
    assert [r.food.id for r in (await _membership())[0]] == [oat.id]
    await _remove_usual(oat.id)
    assert (await _get(oat.id)).usual_added_at is None
    assert (await _membership())[0] == []


async def test_moving_the_product_to_another_food_moves_the_usual_with_it(
    bare: RealDb,
) -> None:
    milk = await _plain_food("Milk")
    other = await _plain_food("Whole milk")
    scanned = await _branded("Horizon Milk")
    await add(scanned.id, food_id=milk.id)
    await _link(scanned.id, other.id)
    assert [(r.food.id, len(r.products)) for r in (await _membership())[0]] == [
        (other.id, 1)
    ]


async def test_filing_a_typed_usual_under_another_food_drops_its_stamp(
    bare: RealDb,
) -> None:
    milk = await _plain_food("Milk")
    oat = await _by_hand("Oat milk")
    filed = await _link(oat.id, milk.id)
    assert filed.usual_added_at is None
    assert (await _get(oat.id)).generic_food_id == milk.id
    assert [r.food.name for r in (await _membership())[0]] == ["Milk"]
    await _remove_usual(milk.id)
    assert (await _membership())[0] == []


async def test_linking_a_food_to_the_food_it_already_belongs_to_still_drops_its_stamp(
    bare: RealDb,
) -> None:
    milk = await _plain_food("Milk")
    oat = await _by_hand("Oat milk")
    bare.execute(
        "update public.foods set generic_food_id = %s where id = %s", (milk.id, oat.id)
    )
    same = await _link(oat.id, milk.id)
    assert same.usual_added_at is None
    assert (await _get(oat.id)).usual_added_at is None


async def test_a_typed_usual_that_gains_and_loses_a_product_stays_listed(
    bare: RealDb,
) -> None:
    oat = await _by_hand("Oat milk")
    oatly = await _branded("Oatly")
    await _link(oatly.id, oat.id)
    await _remove_product(oat.id, oatly.id)
    assert [(r.food.id, len(r.products)) for r in (await _membership())[0]] == [
        (oat.id, 0)
    ]
    assert (await _get(oat.id)).usual_added_at is not None


async def test_remove_on_one_of_two_products_keeps_the_food_listed(
    bare: RealDb,
) -> None:
    milk = await _plain_food("Milk")
    a = await _branded("A milk")
    b = await _branded("B milk")
    await add(a.id, food_id=milk.id)
    await _foods(lambda s: service.set_usual_product(s, HH, milk.id, b.id))
    await _remove_product(milk.id, a.id)
    assert [
        (r.food.id, [p.id for p in r.products]) for r in (await _membership())[0]
    ] == [(milk.id, [b.id])]


async def test_a_usual_only_through_its_products_is_addable_once_they_are_gone(
    bare: RealDb,
) -> None:
    eggs = await _plain_food("Eggs")
    kirkland = await _branded("Kirkland Eggs", generic_food_id=eggs.id)
    await _remove_product(eggs.id, kirkland.id)
    rows, addable = await _membership()
    assert rows == []
    assert eggs.id in [f.id for f in addable]


async def test_remove_usual_takes_a_typed_usual_off_the_list_and_clears_its_stamp(
    bare: RealDb,
) -> None:
    food = await _by_hand()
    await _remove_usual(food.id)
    assert (await _get(food.id)).usual_added_at is None
    assert (await _membership())[0] == []


async def test_merging_keeps_the_usual_stamp_from_either_side(bare: RealDb) -> None:
    stamped = await _by_hand()
    other = await _plain_food("Cream")
    merged = await _foods(lambda s: service.merge_foods(s, HH, other.id, stamped.id))
    assert merged.usual_added_at == stamped.usual_added_at


async def test_the_digest_counts_a_typed_usual_at_zero_stock(bare: RealDb) -> None:
    from foodable_api.domains.kitchen import service as kitchen
    from foodable_api.domains.notices import service as notices

    food = await _by_hand()
    listed = await _listed()
    out = notices.usuals_at_zero(
        [],
        listed,
        service.effective_foods_from_listed(listed),
        [kitchen.Store("s1", HH, "Shop", 0)],
        [],
        kitchen.Prefs(),
    )
    assert [s.food_id for s in out] == [food.id]


async def test_a_typed_usual_s_grocery_line_is_tagged_usual_and_a_plain_food_s_not(
    bare: RealDb,
) -> None:
    from foodable_api.domains.kitchen import service as kitchen

    cream = await _plain_food("Cream")
    typed = await _by_hand()
    effective = service.effective_foods_from_listed(await _listed())

    def tagged(food_id: str) -> bool:
        eff = effective[food_id]
        return kitchen.is_usual_line(
            food_id, eff.product.id if eff.product else None, eff.food, None
        )

    assert tagged(typed.id) is True
    assert tagged(cream.id) is False


# ----------------------------------------------------------------------------
# A usual's restock schedule through every write, a merge and the row mapper,
# ported from d3bb0311's foods-usual-schedule.test.ts "writes keep the whole
# usual record", "merging foods keeps the schedule that exists" and "row mapping"
# (which ran on the memory store).
# ----------------------------------------------------------------------------

_SCHEDULED: dict[str, Any] = {
    "restock_schedule": "every_n_weeks",
    "restock_every_weeks": 3,
    "restock_paused": True,
    "restock_when_low": True,
    "restock_low_level": 6,
    "last_restocked_on": "2026-11-02",
}
_NO_SCHEDULE: dict[str, Any] = {
    "restock_schedule": None,
    "restock_every_weeks": None,
    "restock_paused": False,
    "restock_when_low": False,
    "restock_low_level": None,
    "last_restocked_on": None,
}
_SHOP = "00000000-0000-4000-8000-070000000011"
_SHOP_2 = "00000000-0000-4000-8000-070000000012"


def _schedule_of(food: service.Food) -> dict[str, Any]:
    return {key: getattr(food, key) for key in _SCHEDULED}


@pytest.fixture
async def scheduled(bare: RealDb) -> tuple[service.Food, service.Food]:
    bare.execute(
        "insert into public.grocery_stores (id, household_id, name, sort_order) "
        "values (%s, %s, 'Costco', 0), (%s, %s, 'Safeway', 1)",
        (_SHOP, HH, _SHOP_2, HH),
    )
    plain = await _plain_food(
        "Eggs",
        usual_store_id=_SHOP,
        usual_amount=service.UsualAmount(24, "each"),
        **_SCHEDULED,
    )
    product = await _branded(
        "Kirkland Large Eggs",
        brand="Kirkland",
        generic_food_id=plain.id,
        usual_amount=service.UsualAmount(12, "each"),
    )
    bare.execute(
        "update public.foods set usual_product_id = %s where id = %s",
        (product.id, plain.id),
    )
    return await _get(plain.id), product


async def _purchase(food_id: str, **patch: Any) -> service.Food:
    return await _foods(
        lambda s: service.set_usual_purchase(
            s, HH, food_id, service.UsualPurchase(**patch)
        )
    )


async def test_a_usual_purchase_change_or_clear_keeps_the_schedule(
    scheduled: tuple[service.Food, service.Food],
) -> None:
    plain, _ = scheduled
    saved = await _purchase(plain.id, usual_store_id=_SHOP_2, usual_amount=(18, "each"))
    assert saved.usual_store_id == _SHOP_2
    assert saved.usual_amount == service.UsualAmount(18, "each")
    assert _schedule_of(saved) == _SCHEDULED
    assert _schedule_of(await _get(plain.id)) == _SCHEDULED
    cleared = await _purchase(plain.id, usual_store_id=None, usual_amount=None)
    assert (cleared.usual_store_id, cleared.usual_amount) == (None, None)
    assert _schedule_of(cleared) == _SCHEDULED
    assert _schedule_of(await _purchase(plain.id)) == _SCHEDULED


async def test_a_refused_usual_purchase_leaves_the_record_as_it_was(
    scheduled: tuple[service.Food, service.Food],
) -> None:
    plain, _ = scheduled
    with pytest.raises(service.FoodsInputError):
        await _purchase(plain.id, usual_store_id="00000000-0000-4000-8000-0700000000ff")
    assert await _get(plain.id) == plain


async def test_an_edit_keeps_the_schedule_on_a_rename_and_a_usual_change(
    scheduled: tuple[service.Food, service.Food],
) -> None:
    plain, _ = scheduled
    saved = await _foods(
        lambda s: service.update_food(
            s,
            HH,
            plain.id,
            service.FoodPatch(
                name="Free range eggs", usual_amount=(30, "each"), usual_store_id=None
            ),
        )
    )
    assert saved.name == "Free range eggs"
    assert saved.usual_amount == service.UsualAmount(30, "each")
    assert _schedule_of(saved) == _SCHEDULED


async def test_switching_and_clearing_the_usual_product_keeps_the_plain_food_s_schedule(
    scheduled: tuple[service.Food, service.Food],
) -> None:
    plain, product = scheduled
    other = await _plain_food("Great Value Eggs", generic_food_id=plain.id)
    switched = await _foods(
        lambda s: service.set_usual_product(
            s,
            HH,
            plain.id,
            other.id,
            service.UsualPurchase(usual_amount=(18, "each")),
        )
    )
    assert switched.usual_product_id == other.id
    assert _schedule_of(switched) == _SCHEDULED
    cleared = await _foods(
        lambda s: service.set_usual_product(
            s, HH, plain.id, None, service.UsualPurchase(usual_store_id=None)
        )
    )
    assert cleared.usual_product_id is None
    assert _schedule_of(cleared) == _SCHEDULED
    assert _schedule_of(await _get(product.id)) == _NO_SCHEDULE


async def test_linking_and_unlinking_a_product_keep_the_schedule(
    scheduled: tuple[service.Food, service.Food],
) -> None:
    plain, product = scheduled
    await _link(product.id, None)
    assert _schedule_of(await _get(plain.id)) == _SCHEDULED
    await _link(product.id, plain.id)
    assert _schedule_of(await _get(plain.id)) == _SCHEDULED


async def test_the_effective_food_carries_the_plain_food_s_schedule_not_the_product_s(
    scheduled: tuple[service.Food, service.Food], bare: RealDb
) -> None:
    plain, product = scheduled
    bare.execute(
        "update public.foods set restock_schedule = 'weekly', restock_paused = false "
        "where id = %s",
        (product.id,),
    )
    eff = service.effective_foods_from_listed(await _listed())[plain.id]
    assert _schedule_of(eff.food) == _SCHEDULED


async def test_an_unrelated_edit_keeps_the_schedule(
    scheduled: tuple[service.Food, service.Food],
) -> None:
    plain, _ = scheduled
    saved = await _foods(
        lambda s: service.update_food(
            s, HH, plain.id, service.FoodPatch(allergens=["egg"])
        )
    )
    assert _schedule_of(saved) == _SCHEDULED


def _merged(keep: dict[str, Any], drop: dict[str, Any]) -> dict[str, Any]:
    fields = service.merged_food_fields(
        new_food(HH, "food", "Eggs", **keep), new_food(HH, "food", "Egg", **drop)
    )
    return {key: fields[key] for key in _SCHEDULED}


def test_a_merge_keeps_the_kept_food_s_schedule_and_none_of_the_dropped_n() -> None:
    merged = _merged(
        {"restock_schedule": "monthly"},
        {"restock_schedule": "every_n_weeks", "restock_every_weeks": 2},
    )
    assert (merged["restock_schedule"], merged["restock_every_weeks"]) == (
        "monthly",
        None,
    )


def test_a_kept_food_without_a_schedule_takes_the_dropped_one_s_with_its_n() -> None:
    merged = _merged(
        {},
        {
            "restock_schedule": "every_n_weeks",
            "restock_every_weeks": 2,
            "restock_when_low": True,
            "restock_low_level": 4,
            "last_restocked_on": "2026-11-01",
        },
    )
    assert merged == {
        "restock_schedule": "every_n_weeks",
        "restock_every_weeks": 2,
        "restock_paused": False,
        "restock_when_low": True,
        "restock_low_level": 4,
        "last_restocked_on": "2026-11-01",
    }


def test_a_discarded_schedule_s_paused_flag_does_not_pause_the_kept_one() -> None:
    merged = _merged(
        {"restock_schedule": "weekly", "last_restocked_on": "2026-11-09"},
        {
            "restock_schedule": "monthly",
            "restock_paused": True,
            "restock_when_low": True,
            "last_restocked_on": "2026-11-01",
        },
    )
    assert (
        merged["restock_schedule"],
        merged["restock_paused"],
        merged["restock_when_low"],
        merged["last_restocked_on"],
    ) == ("weekly", False, False, "2026-11-09")


def test_a_dropped_schedule_that_wins_brings_its_paused_flag() -> None:
    merged = _merged(
        {"restock_paused": True, "restock_when_low": True},
        {"restock_schedule": "monthly", "last_restocked_on": "2026-11-01"},
    )
    assert (
        merged["restock_schedule"],
        merged["restock_paused"],
        merged["restock_when_low"],
    ) == ("monthly", False, False)


def test_with_no_schedule_on_either_side_either_paused_and_when_low_stand() -> None:
    merged = _merged({"restock_when_low": True}, {"restock_paused": True})
    assert (
        merged["restock_schedule"],
        merged["restock_paused"],
        merged["restock_when_low"],
    ) == (None, True, True)


def _food_row(**over: Any) -> dict[str, Any]:
    row = service.food_to_row(new_food(HH, "food", "Eggs"))
    row.update(over)
    return row


def test_the_six_schedule_columns_are_written_and_read_back() -> None:
    row = service.food_to_row(new_food(HH, "food", "Eggs", **_SCHEDULED))
    assert {key: row[key] for key in _SCHEDULED} == _SCHEDULED
    assert _schedule_of(service.food_from_row(row)) == _SCHEDULED


def test_a_row_from_before_the_migration_reads_as_no_schedule() -> None:
    legacy = {
        k: v
        for k, v in _food_row().items()
        if not k.startswith("restock") and k != "last_restocked_on"
    }
    assert _schedule_of(service.food_from_row(legacy)) == _NO_SCHEDULE


def test_numeric_text_and_date_values_from_postgres_are_read() -> None:
    from datetime import date

    food = service.food_from_row(
        _food_row(
            restock_schedule="weekly",
            restock_every_weeks=None,
            restock_paused=False,
            restock_when_low=True,
            restock_low_level="2.5",
            last_restocked_on=date(2026, 11, 9),
        )
    )
    assert (food.restock_low_level, food.last_restocked_on) == (2.5, "2026-11-09")
    again = service.food_from_row(_food_row(last_restocked_on="2026-11-09"))
    assert again.last_restocked_on == "2026-11-09"


def test_an_unknown_schedule_value_reads_as_none() -> None:
    food = service.food_from_row(
        _food_row(restock_schedule="daily", restock_every_weeks=0)
    )
    assert (food.restock_schedule, food.restock_every_weeks) == (None, None)


# ----------------------------------------------------------------------------
# d3bb0311's ``domain/foods-serving.test.ts``: an OFF hit's per-100 basis and pack
# serving, made into a food, filled into an old one, kept through an edit, a
# re-scan and a merge. The OFF body mapping (``fetchProductFromOFF``) is in
# ``tests/core/test_food_source.py``; logging by the basis in the nutrition tests;
# the per-serving figures (``perServingFromFood``) are still the web's own.
# ----------------------------------------------------------------------------

_HALF = "0193968379117"
_FULL_QUALITY = FoodQuality(
    nutriscore_grade="d",
    nova_group=1,
    additives=[],
    allergens_tags=[],
    traces_tags=[],
    ingredients_analysis_tags=[],
    labels_tags=[],
    fetched_at="2026-11-01T00:00:00.000Z",
)
_NO_PER_100: dict[str, float | None] = {
    "calories": None,
    "protein_g": None,
    "carbs_g": None,
    "fat_g": None,
    "fiber_g": None,
    "sugar_g": None,
    "saturated_fat_g": None,
    "alcohol_g": None,
}


def _hit(**over: Any) -> dict[str, Any]:
    """Members Mark Half & Half as the OFF lookup gives it."""
    return {
        "name": "Half & Half",
        "brand": "Members Mark",
        "serving": "1 portion (30 ml)",
        "serving_size": "1 portion (30 ml)",
        "serving_quantity": 30,
        "serving_quantity_unit": "ml",
        "calories": 40,
        "protein_g": 1,
        "carbs_g": 1,
        "fat_g": 3,
        "fiber_g": None,
        "sugar_g": 1,
        "saturated_fat_g": 2,
        "alcohol_g": None,
        "nutriscore_grade": None,
        "nova_group": None,
        "nutrition_basis": "100ml",
        "per_100": {
            "calories": 133.3,
            "protein_g": 3.3,
            "carbs_g": 3.3,
            "fat_g": 10,
            "fiber_g": None,
            "sugar_g": 3.3,
            "saturated_fat_g": 6.7,
            "alcohol_g": None,
        },
        "source": f"off:{_HALF}",
        "source_name": "openfoodfacts",
        "barcode": _HALF,
        **over,
    }


def _cookies() -> dict[str, Any]:
    return _hit(
        name="Cookies",
        serving="2 cookies (30 g)",
        serving_size="2 cookies (30 g)",
        serving_quantity=30,
        serving_quantity_unit="g",
        nutrition_basis="100g",
        per_100={**_NO_PER_100, "calories": 480},
        barcode="99999999",
        source="off:99999999",
    )


def _negative() -> dict[str, Any]:
    hit = _hit()
    hit["per_100"] = {**hit["per_100"], "protein_g": -0.1, "calories": -5}
    return hit


def _iso_now() -> str:
    return service.iso_now()


async def _from_hit(hit: dict[str, Any], barcode: str = _HALF) -> tuple[Any, bool]:
    return await _foods(
        lambda s: service.find_or_create_food_by_barcode_from_hit(s, HH, barcode, hit)
    )


async def _scanned(name: str = "Half & Half", **over: Any) -> service.Food:
    """A food already filed under the Half & Half barcode."""

    async def go(s: FoodsStore) -> service.Food:
        food = await service.insert_food(s, new_food(HH, "food", name, **over))
        await s.set_barcode(HH, _HALF, food.id)
        return food

    return await _foods(go)


async def _old_filled(**over: Any) -> service.Food:
    """Quality, nutrient levels and saturated fat all set: the old refresh saw
    nothing left to fetch."""
    fields: dict[str, Any] = {
        "calories": 133.3,
        "protein_g": 3.3,
        "fat_g": 10,
        "saturated_fat_g": 6.7,
        "off_nutrient_levels": {"fat": "high"},
        "off_quality": replace(_FULL_QUALITY),
        "nutrition_source": "openfoodfacts",
        "off_source_id": _HALF,
    }
    fields.update(over)
    return await _scanned(**fields)


class _Lookups:
    def __init__(self, answer: Any) -> None:
        self.count = 0
        self.answer = answer

    async def __call__(self, _code: str) -> Any:
        self.count += 1
        return self.answer() if callable(self.answer) else self.answer


async def _scan(look: _Lookups, barcode: str = _HALF) -> service.Food:
    return await _foods(
        lambda s: service.find_or_create_food_by_barcode(s, HH, barcode, look)
    )


async def _edit(food_id: str, **patch: Any) -> service.Food:
    return await _foods(
        lambda s: service.update_food(s, HH, food_id, service.FoodPatch(**patch))
    )


async def _refresh(hit: dict[str, Any]) -> service.Food | None:
    return await _foods(
        lambda s: service.refresh_food_quality_by_barcode(s, HH, _HALF, hit)
    )


async def _merge(keep: str, drop: str) -> service.Food:
    return await _foods(lambda s: service.merge_foods(s, HH, keep, drop))


# ---- creating a food from an OFF hit


async def test_half_and_half_stores_100_ml_nutrition_and_a_30_ml_serving(
    bare: RealDb,
) -> None:
    food, created = await _from_hit(_hit())
    assert created
    assert food.calories == 133.3
    assert food.serving == ServingLine("1 portion (30 ml)", 30, "ml")
    assert food.nutrition_basis == "100ml"
    assert (food.grams_per_each, food.grams_per_ml) == (None, None)


async def test_a_count_serving_still_sets_grams_per_each_and_keeps_its_serving(
    bare: RealDb,
) -> None:
    food = await _scan(_Lookups(_cookies), "99999999")
    assert food.grams_per_each == 15
    assert service.grams_per_each_from_off(_cookies()) == 15
    assert food.serving == ServingLine("2 cookies (30 g)", 30, "g")
    assert food.nutrition_basis == "100g"


async def test_a_hit_with_no_serving_stores_serving_null(bare: RealDb) -> None:
    food, _ = await _from_hit(_hit(serving_size=None, serving_quantity=None))
    assert food.serving is None


# ---- refresh from an OFF hit


async def test_a_refresh_fills_null_serving_basis_and_macros_on_an_existing_barcode_food(
    bare: RealDb,
) -> None:
    existing = await _scanned(off_source_id=_HALF, nutrition_source="openfoodfacts")
    food, created = await _from_hit(_hit())
    assert not created
    assert food.id == existing.id
    assert food.serving is not None
    assert food.serving.amount == 30
    assert food.nutrition_basis == "100ml"
    assert (food.calories, food.fat_g, food.saturated_fat_g) == (133.3, 10, 6.7)


async def test_a_refresh_never_overwrites_a_non_null_value(bare: RealDb) -> None:
    existing = await _scanned(
        off_source_id=_HALF,
        calories=120,
        protein_g=0,
        serving=ServingLine("1 tbsp (15 g)", 15, "g"),
        nutrition_basis="100ml",
        nutrition_source="openfoodfacts",
    )
    assert "serving" not in (
        service.off_nutrition_patch_from_hit(existing, _hit()) or {}
    )
    food, _ = await _from_hit(_hit())
    assert (food.calories, food.protein_g) == (120, 0)
    assert food.serving == ServingLine("1 tbsp (15 g)", 15, "g")
    assert food.nutrition_basis == "100ml"
    # The null columns still fill.
    assert food.fat_g == 10


async def test_a_refresh_does_not_mix_a_different_basis_into_the_stored_numbers(
    bare: RealDb,
) -> None:
    await _scanned(off_source_id=_HALF, calories=120, nutrition_basis="100g")
    food, _ = await _from_hit(_hit())
    assert food.fat_g is None
    assert food.nutrition_basis == "100g"
    # The serving does not depend on the basis.
    assert food.serving is not None
    assert food.serving.unit == "ml"


async def test_typed_in_nutrition_with_no_basis_is_not_relabelled_per_100_ml(
    bare: RealDb,
) -> None:
    await _scanned(off_source_id=_HALF, calories=120, nutrition_source="manual")
    food, _ = await _from_hit(_hit())
    assert food.nutrition_basis is None
    assert food.fat_g is None
    assert food.calories == 120


def test_a_manual_food_with_only_protein_typed_is_not_relabelled_or_filled() -> None:
    cream = new_food(HH, "food", "Cream", protein_g=3, nutrition_source="manual")
    patch = service.off_nutrition_patch_from_hit(cream, _hit()) or {}
    for key in ("nutrition_basis", "calories", "fat_g", "saturated_fat_g"):
        assert key not in patch


def test_a_food_off_made_with_no_nutrition_adopts_the_hit_s_basis_and_fills() -> None:
    empty = new_food(HH, "food", "Cream", nutrition_source="openfoodfacts")
    patch = service.off_nutrition_patch_from_hit(empty, _hit()) or {}
    assert (patch.get("nutrition_basis"), patch.get("calories")) == ("100ml", 133.3)


def test_a_manual_food_with_no_nutrition_is_not_filled_but_saturated_fat_is() -> None:
    empty = new_food(HH, "food", "Cream", nutrition_source="manual")
    patch = service.off_nutrition_patch_from_hit(empty, _hit()) or {}
    assert "calories" not in patch
    assert "sugar_g" not in patch
    # Saturated fat keeps filling, as it did before per-100 capture.
    assert patch.get("saturated_fat_g") == 6.7


async def test_a_nutrient_the_user_cleared_stays_cleared_after_the_next_refresh(
    bare: RealDb,
) -> None:
    # A per-100 g hit, so the cleared food's null basis (per 100 g) matches it and
    # only the source guard stands between it and a refill.
    food, _ = await _from_hit(_hit(nutrition_basis="100g"))
    assert food.sugar_g == 3.3
    edited = await _edit(food.id, sugar_g=None)
    assert edited.sugar_g is None
    assert edited.nutrition_source == "manual"
    refreshed = await _refresh(_hit(nutrition_basis="100g"))
    assert refreshed is not None
    assert refreshed.sugar_g is None
    again, _ = await _from_hit(_hit(nutrition_basis="100g"))
    assert again.sugar_g is None
    assert again.calories == 133.3


async def test_an_off_sourced_food_made_per_serving_with_null_macros_still_backfills(
    bare: RealDb,
) -> None:
    await _scanned(off_source_id=_HALF, nutrition_source="openfoodfacts")
    food, _ = await _from_hit(_hit())
    assert (food.calories, food.sugar_g, food.nutrition_basis) == (133.3, 3.3, "100ml")


# ---- editing nutrition resets the basis


async def test_changing_a_per_100_value_makes_the_food_per_100_g(bare: RealDb) -> None:
    food, _ = await _from_hit(_hit())
    assert food.nutrition_basis == "100ml"
    edited = await _edit(food.id, calories=120)
    assert edited.calories == 120
    assert edited.nutrition_basis is None
    # The serving stays.
    assert edited.serving is not None
    assert edited.serving.unit == "ml"


async def test_resubmitting_the_stored_values_keeps_the_basis(bare: RealDb) -> None:
    food, _ = await _from_hit(_hit())
    same = await _edit(
        food.id,
        calories=food.calories,
        protein_g=food.protein_g,
        carbs_g=food.carbs_g,
        fat_g=food.fat_g,
        fiber_g=food.fiber_g,
        sugar_g=food.sugar_g,
        alcohol_g=food.alcohol_g,
        caffeine_mg=food.caffeine_mg,
        name="Half & Half (edited)",
    )
    assert (same.nutrition_basis, same.calories) == ("100ml", 133.3)


async def test_adding_caffeine_which_off_never_supplies_keeps_the_basis_and_the_source(
    bare: RealDb,
) -> None:
    food, _ = await _from_hit(_hit())
    edited = await _edit(food.id, caffeine_mg=10)
    assert edited.caffeine_mg == 10
    assert (edited.nutrition_basis, edited.nutrition_source) == (
        "100ml",
        "openfoodfacts",
    )
    assert edited.calories == 133.3


async def test_an_edit_that_touches_no_nutrition_keeps_the_basis(bare: RealDb) -> None:
    food, _ = await _from_hit(_hit())
    assert (await _edit(food.id, grams_per_ml=1.03)).nutrition_basis == "100ml"


# ---- re-scanning a barcode food made before the serving and basis columns


async def test_a_rescan_looks_the_barcode_up_again_and_fills_the_serving_and_basis(
    bare: RealDb,
) -> None:
    await _old_filled()
    look = _Lookups(_hit)
    food = await _scan(look)
    assert look.count == 1
    assert food.serving is not None
    assert food.serving.amount == 30
    assert food.nutrition_basis == "100ml"


async def test_a_food_that_already_has_serving_and_basis_is_not_looked_up(
    bare: RealDb,
) -> None:
    await _old_filled(
        serving=ServingLine("1 portion (30 ml)", 30, "ml"), nutrition_basis="100ml"
    )
    look = _Lookups(_hit)
    await _scan(look)
    assert look.count == 0


async def test_typed_in_nutrition_with_a_serving_never_asks_for_a_basis(
    bare: RealDb,
) -> None:
    await _old_filled(nutrition_source="manual", serving=ServingLine("30 g", 30, "g"))
    look = _Lookups(_hit)
    await _scan(look)
    assert look.count == 0


async def test_an_old_miss_stamp_does_not_block_a_fill(bare: RealDb) -> None:
    await _old_filled(
        # A miss stamp an older build wrote: a fetch time and nothing else.
        off_quality=FoodQuality(fetched_at="2026-11-01T00:00:00.000Z")
    )
    look = _Lookups(_hit)
    food = await _scan(look)
    assert look.count == 1
    assert food.serving is not None
    assert food.nutrition_basis == "100ml"


# ---- a barcode food OFF gives no millilitre or gram serving


def _no_serving(*, quality: bool = True) -> dict[str, Any]:
    hit = _hit(
        serving="1 cup",
        serving_size="1 cup",
        serving_quantity=None,
        serving_quantity_unit=None,
    )
    if quality:
        hit["quality"] = {
            "nutriscore_grade": "d",
            "nova_group": 1,
            "ecoscore_grade": None,
            "additives_tags": [],
            "allergens_tags": [],
            "traces_tags": [],
            "ingredients_analysis_tags": [],
            "labels_tags": [],
            "fetched_at": _iso_now(),
        }
    return hit


async def _oats() -> None:
    await _scanned(
        "Oats",
        calories=380,
        saturated_fat_g=1.2,
        off_nutrient_levels={"fat": "low"},
        off_quality=replace(_FULL_QUALITY),
        nutrition_source="openfoodfacts",
        off_source_id=_HALF,
    )


async def test_a_food_with_no_ml_or_g_serving_is_looked_up_at_most_once(
    bare: RealDb,
) -> None:
    await _oats()
    look = _Lookups(_no_serving)
    for _ in range(5):
        await _scan(look)
    assert look.count <= 1


async def test_a_hit_with_no_quality_block_still_closes_the_fill_after_one_lookup(
    bare: RealDb,
) -> None:
    await _oats()
    look = _Lookups(lambda: _no_serving(quality=False))
    for _ in range(5):
        await _scan(look)
    assert look.count == 1


async def test_a_food_an_older_build_refreshed_today_still_gets_its_serving_and_basis(
    bare: RealDb,
) -> None:
    await _old_filled(off_quality=replace(_FULL_QUALITY, fetched_at=_iso_now()))
    look = _Lookups(_hit)
    food = await _scan(look)
    assert look.count == 1
    assert food.serving is not None
    assert food.serving.amount == 30
    assert food.nutrition_basis == "100ml"
    # The basis it now holds is the signal that the ask is done.
    await _scan(look)
    assert look.count == 1


async def test_a_barcode_food_with_typed_in_values_is_never_looked_up_for_a_basis(
    bare: RealDb,
) -> None:
    await _old_filled(nutrition_source="manual")
    look = _Lookups(_hit)
    food = await _scan(look)
    assert look.count == 0
    assert food.nutrition_basis is None


async def test_a_miss_writes_no_stamp_so_a_later_scan_looks_again(bare: RealDb) -> None:
    stamped = "2026-11-01T00:00:00.000Z"
    await _old_filled(off_quality=FoodQuality(fetched_at=stamped))
    look = _Lookups(None)
    food = await _scan(look)
    for _ in range(4):
        food = await _scan(look)
    assert look.count == 5
    assert food.off_quality is not None
    assert food.off_quality.fetched_at.startswith("2026-11-01")


async def test_a_known_food_is_returned_unchanged_while_the_copy_loads(
    bare: RealDb,
) -> None:
    known = await _scanned()

    def loading() -> Any:
        raise food_source.OffCopyNotReadyError()

    look = _Lookups(loading)
    food = await _scan(look)
    assert look.count == 1
    assert (food.id, food.off_quality, food.calories) == (known.id, None, None)


@pytest.mark.parametrize(
    ("error", "words"),
    [
        (food_source.OffCopyNotReadyError, food_source.STILL_LOADING),
        (food_source.OffReadError, food_source.READ_FAILED),
    ],
    ids=["loading", "read-failed"],
)
async def test_an_unknown_barcode_says_why_the_lookup_failed(
    bare: RealDb, error: type[food_source.OffLookupError], words: str
) -> None:
    def fail() -> Any:
        raise error()

    with pytest.raises(service.FoodsInputError) as refused:
        await _scan(_Lookups(fail), barcode="4006381333931")
    assert str(refused.value) == words


# ---- a typed-in edit is not relabelled by the next OFF refresh


async def test_create_from_off_edit_calories_refresh_the_basis_stays_null(
    bare: RealDb,
) -> None:
    food, _ = await _from_hit(_hit())
    assert food.nutrition_source == "openfoodfacts"
    edited = await _edit(food.id, calories=120)
    assert (edited.nutrition_basis, edited.nutrition_source) == (None, "manual")
    refreshed = await _refresh(_hit())
    assert refreshed is not None
    assert (refreshed.nutrition_basis, refreshed.calories) == (None, 120)


async def test_an_edit_that_changes_no_nutrition_keeps_the_source(bare: RealDb) -> None:
    food, _ = await _from_hit(_hit())
    renamed = await _edit(food.id, name="Half & Half 2")
    assert renamed.nutrition_source == "openfoodfacts"


async def test_an_explicit_nutrition_source_in_the_same_patch_wins(
    bare: RealDb,
) -> None:
    food, _ = await _from_hit(_hit())
    edited = await _edit(food.id, calories=120, nutrition_source="estimate")
    assert edited.nutrition_source == "estimate"


async def test_an_estimate_stays_an_estimate_and_a_null_source_stays_null(
    bare: RealDb,
) -> None:
    est = await _plain_food("Soup", calories=80, nutrition_source="estimate")
    plain = await _plain_food("Oat milk")
    assert (await _edit(est.id, calories=90)).nutrition_source == "estimate"
    assert (await _edit(plain.id, calories=45)).nutrition_source is None


# ---- OFF nutrition patch basis (the store's fill)


async def test_the_store_sets_no_basis_on_a_row_that_is_no_longer_off_sourced(
    bare: RealDb,
) -> None:
    food = await _plain_food("Milk", calories=120, nutrition_source="manual")
    row = await _foods(
        lambda s: s.set_food_off_nutrition(
            HH,
            food.id,
            {"nutrition_basis": "100ml", "serving": ServingLine("30 ml", 30, "ml")},
        )
    )
    assert row is not None
    patched = service.food_from_row(row)
    assert patched.serving is not None
    assert patched.serving.amount == 30
    assert patched.nutrition_basis is None


async def test_the_store_still_adopts_a_basis_on_a_food_with_no_per_100_nutrition(
    bare: RealDb,
) -> None:
    food = await _plain_food("Milk")
    row = await _foods(
        lambda s: s.set_food_off_nutrition(HH, food.id, {"nutrition_basis": "100ml"})
    )
    assert row is not None
    assert service.food_from_row(row).nutrition_basis == "100ml"


# ---- a negative per-100 value from OFF


async def test_a_food_created_from_a_negative_per_100_value_holds_null_there(
    bare: RealDb,
) -> None:
    food, _ = await _from_hit(_negative())
    assert (food.protein_g, food.calories, food.fat_g) == (None, None, 10)


async def test_a_refresh_from_a_negative_per_100_value_does_not_store_it(
    bare: RealDb,
) -> None:
    await _scanned(off_source_id=_HALF, nutrition_source="openfoodfacts")
    refreshed = await _refresh(_negative())
    assert refreshed is not None
    assert (refreshed.protein_g, refreshed.calories, refreshed.fat_g) == (
        None,
        None,
        10,
    )


# ---- a merge pairs the serving with the nutrition it carries


async def test_a_merge_does_not_land_a_gram_serving_on_a_per_100_ml_block(
    bare: RealDb,
) -> None:
    keep = await _plain_food("Milk", serving=ServingLine("1 cup (240 g)", 240, "g"))
    drop = await _plain_food(
        "Whole milk",
        calories=133.3,
        nutrition_basis="100ml",
        serving=ServingLine("1 portion (30 ml)", 30, "ml"),
    )
    merged = await _merge(keep.id, drop.id)
    assert merged.nutrition_basis == "100ml"
    assert merged.serving == ServingLine("1 portion (30 ml)", 30, "ml")


async def test_a_merge_drops_a_serving_that_matches_no_block_basis(
    bare: RealDb,
) -> None:
    keep = await _plain_food("Milk", serving=ServingLine("1 cup (240 g)", 240, "g"))
    drop = await _plain_food("Whole milk", calories=133.3, nutrition_basis="100ml")
    merged = await _merge(keep.id, drop.id)
    assert merged.nutrition_basis == "100ml"
    assert merged.serving is None


async def test_a_merge_keeps_the_serving_of_the_food_the_nutrition_came_from(
    bare: RealDb,
) -> None:
    keep = await _plain_food("Milk", serving=ServingLine("1 shot (30 ml)", 30, "ml"))
    drop = await _plain_food(
        "Whole milk",
        calories=133.3,
        nutrition_basis="100ml",
        serving=ServingLine("1 cup (240 ml)", 240, "ml"),
    )
    merged = await _merge(keep.id, drop.id)
    assert merged.serving is not None
    assert merged.serving.amount == 240


# ----------------------------------------------------------------------------
# An imported recipe line links to a food by its narrowed names, ported from
# d3bb0311's foods-ingredient-lookup.test.ts (which ran on the memory store).
# ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "plurals", "variants"),
    [
        ("large eggs (beaten)", False, ["large eggs (beaten)", "large eggs", "eggs"]),
        (
            "fresh basil, chopped",
            False,
            ["fresh basil, chopped", "fresh basil", "basil"],
        ),
        ("extra large eggs", False, ["extra large eggs", "large eggs", "eggs"]),
        ("extra-large eggs", False, ["extra-large eggs", "eggs"]),
        ("large egg", False, ["large egg", "egg"]),
        ("large egg", True, ["large egg", "egg"]),
        ("large tomatoes", False, ["large tomatoes", "tomatoes"]),
        ("large tomatoes", True, ["large tomatoes", "tomatoes", "tomato"]),
    ],
)
def test_lookup_variants_strip_parentheticals_size_and_prep_and_plurals_when_on(
    raw: str, plurals: bool, variants: list[str]
) -> None:
    assert service.ingredient_lookup_variants(raw, plurals=plurals) == variants


def _plurals(db_: RealDb, on: bool) -> None:
    db_.execute(
        "update public.households set plurals_same_food = %s where id = %s", (on, HH)
    )


async def _import_line(name: str) -> service.Food:
    return await _foods(
        lambda s: service.find_or_create_manual_food_for_recipe_import(
            s, HH, "food", name
        )
    )


def _live_foods(db_: RealDb) -> list[str]:
    return [
        r[0]
        for r in db_.rows(
            "select name from public.foods where household_id = %s and archived_at is null",
            (HH,),
        )
    ]


async def test_an_import_line_links_a_stripped_name_without_renaming_the_food(
    bare: RealDb,
) -> None:
    _plurals(bare, False)
    eggs = await _plain_food("Eggs")
    linked = await _import_line("large eggs (beaten)")
    assert (linked.id, linked.name) == (eggs.id, "Eggs")
    assert _live_foods(bare) == ["Eggs"]


async def test_a_singular_large_egg_links_eggs_only_with_the_plurals_setting(
    bare: RealDb,
) -> None:
    _plurals(bare, False)
    eggs = await _plain_food("Eggs")
    off = await _import_line("large egg (beaten)")
    assert off.id != eggs.id
    assert off.name == "large egg (beaten)"
    bare.execute("delete from public.foods where id = %s", (off.id,))
    _plurals(bare, True)
    assert (await _import_line("large egg (beaten)")).id == eggs.id


async def test_a_new_line_is_created_whole_never_from_a_stripped_name(
    bare: RealDb,
) -> None:
    _plurals(bare, False)
    created = await _import_line("large eggs (beaten)")
    assert created.name == "large eggs (beaten)"
    found = await _foods(lambda s: service.find_manual_food(s, HH, "food", "eggs"))
    assert found is None


async def test_the_raw_name_beats_a_later_variant(bare: RealDb) -> None:
    _plurals(bare, False)
    large = await _plain_food("Large eggs")
    await _plain_food("Eggs")
    assert (await _import_line("large eggs")).id == large.id


async def test_prep_is_stripped_gradually_so_a_longer_stored_name_wins(
    bare: RealDb,
) -> None:
    _plurals(bare, False)
    await _plain_food("Mozzarella")
    fresh = await _plain_food("Fresh mozzarella")
    for line in (
        "chopped fresh mozzarella",
        "large fresh mozzarella",
        "fresh mozzarella, diced",
    ):
        linked = await _import_line(line)
        assert (linked.id, linked.name) == (fresh.id, "Fresh mozzarella"), line


async def test_gradual_stripping_links_small_batch_jam_before_creating(
    bare: RealDb,
) -> None:
    _plurals(bare, False)
    jam = await _plain_food("Small batch jam")
    assert (await _import_line("chopped small batch jam")).id == jam.id
    assert _live_foods(bare) == ["Small batch jam"]


async def test_large_olive_oil_links_the_unbranded_oil_beside_a_brand_called_large(
    bare: RealDb,
) -> None:
    _plurals(bare, False)
    plain = await _plain_food("Olive oil")
    await _plain_food("Olive oil", brand="Large")
    assert (await _import_line("large olive oil")).id == plain.id


# ----------------------------------------------------------------------------
# When a usual is due, ported from d3bb0311's restock-schedules.test.ts
# (``usualsDue``). 2026-06-06 is a Saturday (weekday 6).
# ----------------------------------------------------------------------------

_SAT = "2026-06-06"


def _due_usual(**over: Any) -> service.EffectiveFood:
    amount = over.pop("usual_amount", None)
    food = replace(
        new_food(HH, "food", "Eggs"),
        id=over.pop("id", "eggs"),
        usual_amount=None if amount is None else service.UsualAmount(*amount),
        **over,
    )
    return service.EffectiveFood(food, None)


def _held(amount: float, unit: str = "each", food_id: str = "eggs") -> service.StockRow:
    return service.StockRow("food", food_id, amount, unit)


def _due(
    food: service.EffectiveFood,
    stock: list[service.StockRow] | None = None,
    today: str = _SAT,
    restock_day: int = 6,
) -> list[tuple[str, str]]:
    return [
        (d.trigger, d.reason)
        for d in service.usuals_due(
            [food], stock or [], today, restock_day, {food.food.id: food}
        )
    ]


def test_weekly_is_due_7_days_after_the_last_restock_on_the_restock_day() -> None:
    assert _due(
        _due_usual(restock_schedule="weekly", last_restocked_on="2026-05-30")
    ) == [("schedule", "weekly, last bought 7 days ago")]
    assert _due(
        _due_usual(restock_schedule="weekly", last_restocked_on="2026-05-29")
    ) == [("schedule", "weekly, last bought 8 days ago")]
    assert (
        _due(_due_usual(restock_schedule="weekly", last_restocked_on="2026-05-31"))
        == []
    )


def test_a_scheduled_usual_is_not_due_off_the_restock_day() -> None:
    food = _due_usual(restock_schedule="weekly")
    assert _due(food, today="2026-06-05") == []
    assert _due(food, restock_day=5) == []
    assert len(_due(food)) == 1


def test_a_usual_never_restocked_is_due_on_its_first_restock_day() -> None:
    assert _due(_due_usual(restock_schedule="weekly")) == [
        ("schedule", "weekly, not bought yet")
    ]


def test_every_n_weeks_13_days_is_not_due_and_14_is() -> None:
    base = {"restock_schedule": "every_n_weeks", "restock_every_weeks": 2}
    assert _due(_due_usual(**base, last_restocked_on="2026-05-24")) == []
    assert _due(_due_usual(**base, last_restocked_on="2026-05-23")) == [
        ("schedule", "every 2 weeks, last bought 14 days ago")
    ]
    assert _due(_due_usual(**{**base, "restock_every_weeks": None})) == []


def test_monthly_is_due_once_a_calendar_month_has_passed_clamped_to_short_months() -> (
    None
):
    assert (
        _due(_due_usual(restock_schedule="monthly", last_restocked_on="2026-05-07"))
        == []
    )
    assert _due(
        _due_usual(restock_schedule="monthly", last_restocked_on="2026-05-06")
    ) == [("schedule", "monthly, last bought 31 days ago")]
    # Jan 31 + one month lands on Feb 28, a Saturday.
    jan = _due_usual(restock_schedule="monthly", last_restocked_on="2026-01-31")
    assert len(_due(jan, today="2026-02-28")) == 1


def test_the_date_math_does_not_move_across_a_dst_change() -> None:
    food = _due_usual(restock_schedule="weekly", last_restocked_on="2026-03-07")
    assert len(_due(food, today="2026-03-14")) == 1
    assert _due(food, today="2026-03-13", restock_day=5) == []


def test_a_paused_usual_is_never_due_by_schedule_or_by_low_stock() -> None:
    food = _due_usual(
        restock_schedule="weekly",
        restock_when_low=True,
        restock_low_level=6,
        restock_paused=True,
        usual_amount=(12, "each"),
    )
    assert _due(food, [_held(1)]) == []


def test_low_is_strictly_below_the_level_and_empty_stock_is_low_any_day() -> None:
    food = _due_usual(
        restock_when_low=True, restock_low_level=6, usual_amount=(12, "each")
    )
    assert _due(food, [_held(6)]) == []
    assert _due(food, [_held(7)]) == []
    assert _due(food, [_held(3)]) == [("low", "3 left, below 6")]
    assert _due(food, today="2026-06-03") == [("low", "0 left, below 6")]


def test_low_defaults_to_a_quarter_of_the_usual_amount() -> None:
    food = _due_usual(restock_when_low=True, usual_amount=(12, "each"))
    assert _due(food, [_held(3)]) == []
    assert _due(food, [_held(2)]) == [("low", "2 left, below 3")]


def test_low_with_no_level_and_no_usual_amount_is_never_low() -> None:
    assert _due(_due_usual(restock_when_low=True)) == []


def test_low_converts_through_grams_and_a_missing_factor_is_unknown_not_low() -> None:
    food = _due_usual(
        restock_when_low=True, restock_low_level=500, usual_amount=(2000, "g")
    )
    assert _due(food, [_held(1, "lb")]) == [("low", "453.6 left, below 500")]
    assert _due(food, [_held(1, "each")]) == []
    factor = _due_usual(
        restock_when_low=True,
        restock_low_level=500,
        usual_amount=(2000, "g"),
        grams_per_each=60,
    )
    assert _due(factor, [_held(2, "each")]) == [("low", "120 left, below 500")]
    assert _due(food, [_held(900, "g", "other")]) == [("low", "0 left, below 500")]


def test_stock_of_a_product_counts_toward_its_plain_food() -> None:
    plain = _due_usual(
        restock_when_low=True, restock_low_level=6, usual_amount=(12, "each")
    )
    product = _due_usual(id="kirkland", name="Kirkland Eggs", generic_food_id="eggs")
    by_id = {"eggs": plain, "kirkland": product}
    stock = [_held(8, "each", "kirkland")]
    assert service.usuals_due([plain], stock, _SAT, 6, by_id) == []


def test_the_schedule_wins_over_low_when_both_apply() -> None:
    food = _due_usual(
        restock_schedule="weekly",
        restock_when_low=True,
        restock_low_level=6,
        usual_amount=(12, "each"),
        last_restocked_on="2026-05-01",
    )
    assert [t for t, _ in _due(food)] == ["schedule"]


# ----------------------------------------------------------------------------
# The order a plain food's numbers are read in: its usual product, the numbers
# typed on it, its stored fallback, then its own columns.
# ----------------------------------------------------------------------------

_MACROS = ("calories", "protein_g", "carbs_g", "fat_g")
_ALL_MACROS: dict[str, Any] = {
    "calories": 143.0,
    "protein_g": 12.6,
    "carbs_g": 0.7,
    "fat_g": 9.5,
}


def _off_fallback(
    document: dict[str, Any], code: str = "0123456789012"
) -> dict[str, Any]:
    row = food_source.off_fallback_row(document, code)
    assert row is not None
    return {"fallback_off": row, "fallback_off_code": code}


def _plain(**over: Any) -> service.Food:
    return new_food(HH, "food", "Eggs", **over)


def _filed(
    plain: service.Food, name: str = "Happy Hens Eggs", **over: Any
) -> service.Food:
    return new_food(HH, "food", name, generic_food_id=plain.id, **over)


def _resolved(food: service.Food, *others: service.Food) -> service.EffectiveFood:
    return service.effective_food(food, {f.id: f for f in (food, *others)})


@pytest.mark.parametrize(
    ("source", "custom"),
    [
        (None, True),
        ("manual", True),
        ("estimate", True),
        ("recipe", True),
        ("openfoodfacts", False),
    ],
)
def test_numbers_typed_on_a_food_are_custom_unless_they_came_from_open_food_facts(
    source: str | None, custom: bool
) -> None:
    food = _plain(**_ALL_MACROS, nutrition_source=source)
    assert service.has_custom_numbers(food) is custom


@pytest.mark.parametrize("have", [0, 1, 2, 3, 4])
def test_a_food_has_custom_numbers_only_with_all_four_macros(have: int) -> None:
    food = _plain(**{key: 1.0 for key in _MACROS[:have]}, nutrition_source="manual")
    assert service.has_custom_numbers(food) is (have == 4)


@pytest.mark.parametrize("missing", _MACROS)
def test_any_one_missing_macro_leaves_a_food_without_custom_numbers(
    missing: str,
) -> None:
    typed = _plain(**_ALL_MACROS, nutrition_source="manual")
    assert service.has_custom_numbers(typed)
    food = _plain(**(_ALL_MACROS | {missing: None}), nutrition_source="manual")
    assert not service.has_custom_numbers(food)


def test_the_openfoodfacts_source_is_not_custom_with_or_without_a_barcode() -> None:
    scanned = _plain(
        **_ALL_MACROS, nutrition_source="openfoodfacts", off_source_id="0123"
    )
    typed_over = _plain(**_ALL_MACROS, nutrition_source="openfoodfacts")
    assert not service.has_custom_numbers(scanned)
    assert not service.has_custom_numbers(typed_over)
    # The same numbers and barcode under any other source are typed numbers.
    manual = _plain(**_ALL_MACROS, nutrition_source="manual", off_source_id="0123")
    assert service.has_custom_numbers(manual)


def test_a_usual_product_s_numbers_win_over_custom_numbers_and_a_fallback() -> None:
    plain = _plain(**_ALL_MACROS, nutrition_source="manual")
    usual = _filed(plain, calories=200, protein_g=20, nutrition_source="manual")
    fallback = _filed(plain, "Other Eggs", **_ALL_MACROS | {"calories": 90})
    plain = replace(plain, usual_product_id=usual.id, fallback_product_id=fallback.id)
    eff = _resolved(plain, usual, fallback)
    assert (eff.source, eff.food.calories, eff.food.protein_g) == ("usual", 200, 20)
    assert eff.product == service.ProductRef(usual.id, usual.name, usual.brand)


def test_custom_numbers_win_over_a_stored_fallback() -> None:
    fallback_product = _filed(_plain(), "Other Eggs", **_ALL_MACROS | {"calories": 90})
    plain = _plain(**_ALL_MACROS, nutrition_source="manual")
    plain = replace(plain, fallback_product_id=fallback_product.id)
    typed = _resolved(plain, fallback_product)
    assert (typed.source, typed.food.calories) == ("custom", 143)
    plain = replace(plain, fallback_product_id=None, **_off_fallback(EGG_OFF))
    assert (_resolved(plain).source, _resolved(plain).food.calories) == ("custom", 143)


def test_a_fallback_product_gives_a_food_with_none_or_some_numbers_its_own() -> None:
    for own in ({}, {"calories": 100.0, "protein_g": 5.0}):
        plain = _plain(**own, nutrition_source="manual")
        product = _filed(plain, **_ALL_MACROS | {"nutrition_source": "manual"})
        plain = replace(plain, fallback_product_id=product.id)
        eff = _resolved(plain, product)
        assert eff.source == "fallback"
        assert (eff.food.calories, eff.food.fat_g) == (143, 9.5)
        assert eff.food.nutrition_source == "manual"


def test_a_scanned_food_s_own_numbers_do_not_stop_its_fallback() -> None:
    scanned = _plain(
        **_ALL_MACROS,
        nutrition_source="openfoodfacts",
        **_off_fallback(CREAM_OFF),
    )
    eff = _resolved(scanned)
    assert eff.source == "fallback"
    assert (eff.food.calories, eff.food.nutrition_basis) == (133.3, "100ml")
    # The same numbers typed by hand are the food's own, and the fallback waits.
    typed = _plain(**_ALL_MACROS, nutrition_source="manual", **_off_fallback(CREAM_OFF))
    assert _resolved(typed).source == "custom"


def test_an_open_food_facts_fallback_reads_per_100_never_the_serving_values() -> None:
    plain = _plain(**_off_fallback(EGG_OFF))
    eff = _resolved(plain)
    assert eff.source == "fallback"
    assert (eff.food.calories, eff.food.protein_g, eff.food.fat_g) == (143, 12.6, 9.5)
    assert (eff.food.nutrition_source, eff.food.nutrition_basis) == (
        "openfoodfacts",
        "100g",
    )
    # The pack's 50 g egg goes with the numbers, as a scan of it would store it.
    assert eff.food.grams_per_each == 50
    assert (plain.calories, plain.nutrition_source) == (None, None)


def test_a_fallback_row_with_only_per_serving_numbers_is_no_fallback() -> None:
    plain = _plain(**_off_fallback(PER_SERVING_OFF), calories=100.0)
    eff = _resolved(plain)
    assert (eff.source, eff.food.calories) == ("own", 100)


def test_a_fallback_a_food_cannot_use_is_no_fallback_and_it_reads_its_own() -> None:
    plain = _plain(calories=100.0, protein_g=5.0, nutrition_source="manual")
    complete = _filed(plain, **_ALL_MACROS)
    short = _filed(plain, "Short", **_ALL_MACROS | {"fat_g": None})
    archived = _filed(plain, "Old", **_ALL_MACROS, archived_at="2026-11-01T00:00:00Z")
    elsewhere = _filed(_plain(), "Alien", **_ALL_MACROS)
    cases = {
        "missing": (service.new_id(), None),
        "short a macro": (short.id, short),
        "archived": (archived.id, archived),
        "filed under another food": (elsewhere.id, elsewhere),
    }
    assert _resolved(
        replace(plain, fallback_product_id=complete.id), complete
    ).source == ("fallback")
    for label, (fallback_id, held) in cases.items():
        food = replace(plain, fallback_product_id=fallback_id)
        eff = _resolved(food, *([held] if held else []))
        assert (label, eff.source, eff.food.calories) == (label, "own", 100)


def test_a_fallback_product_of_another_household_is_no_fallback() -> None:
    plain = _plain(calories=100.0, nutrition_source="manual")
    product = _filed(plain, **_ALL_MACROS)
    held = replace(plain, fallback_product_id=product.id)
    assert _resolved(held, product).source == "fallback"
    foreign = replace(product, household_id=service.new_id())
    eff = _resolved(held, foreign)
    assert (eff.source, eff.food.calories) == ("own", 100)


def test_a_supply_and_a_product_never_read_a_fallback() -> None:
    plain = _plain()
    product = _filed(plain, **_ALL_MACROS)
    supply = new_food(HH, "supply", "Foil", **_off_fallback(EGG_OFF))
    brand = _filed(plain, "Brand", **_off_fallback(EGG_OFF))
    filed_under = replace(brand, fallback_product_id=product.id)
    assert _resolved(supply).source == "own"
    assert _resolved(supply).food.calories is None
    assert _resolved(filed_under, product, plain).source == "own"
    assert _resolved(brand, plain).food.calories is None


def test_a_usual_with_no_numbers_is_skipped_but_still_named_and_still_gives_factors() -> (
    None
):
    plain = _plain(**_ALL_MACROS, nutrition_source="manual")
    usual = _filed(plain, grams_per_each=64, usual_store_id="s-1")
    plain = replace(plain, usual_product_id=usual.id)
    eff = _resolved(plain, usual)
    assert (eff.source, eff.food.calories) == ("custom", 143)
    assert eff.product == service.ProductRef(usual.id, usual.name, usual.brand)
    assert (eff.food.grams_per_each, eff.food.usual_store_id) == (64, "s-1")
    held = replace(plain, calories=None, **_off_fallback(EGG_OFF))
    held_eff = _resolved(held, usual)
    assert (held_eff.source, held_eff.food.calories) == ("fallback", 143)
    assert held_eff.product == service.ProductRef(usual.id, usual.name, usual.brand)


def test_a_fallback_gives_the_factors_before_the_usual_product_and_the_food() -> None:
    # The usual product has no nutrients, so the numbers are the fallback's; so is
    # the weight of an item. The millilitre, which the fallback does not give, comes
    # from the usual product before the food's own, and the usual stays the food's
    # named product, with its store and amount.
    plain = _plain(grams_per_each=40, grams_per_ml=0.9, calories=1.0)
    usual = _filed(
        plain,
        "Usual",
        grams_per_each=20,
        grams_per_ml=1.1,
        usual_store_id="s-1",
        usual_amount=service.UsualAmount(2, "each"),
    )
    fallback = _filed(plain, "Block", **_ALL_MACROS, grams_per_each=50)
    plain = replace(plain, usual_product_id=usual.id, fallback_product_id=fallback.id)
    eff = _resolved(plain, usual, fallback)
    assert (eff.source, eff.food.calories) == ("fallback", 143)
    assert (eff.food.grams_per_each, eff.food.grams_per_ml) == (50, 1.1)
    assert eff.product == service.ProductRef(usual.id, usual.name, usual.brand)
    assert eff.food.usual_store_id == "s-1"
    assert eff.food.usual_amount == service.UsualAmount(2, "each")
    # Neither the fallback nor the usual gives the item: the food's own does.
    bare = _filed(plain, "Bare Usual", grams_per_each=None, grams_per_ml=None)
    held = replace(plain, usual_product_id=bare.id)
    unweighed = replace(fallback, grams_per_each=None)
    assert _resolved(held, bare, unweighed).food.grams_per_each == 40


def test_an_open_food_facts_fallback_gives_the_item_before_the_usual_product() -> None:
    plain = _plain(grams_per_each=40, **_off_fallback(EGG_OFF))
    usual = _filed(plain, "Usual", grams_per_each=20)
    plain = replace(plain, usual_product_id=usual.id)
    eff = _resolved(plain, usual)
    assert (eff.source, eff.food.calories) == ("fallback", 143)
    # One egg is 50 g in the product's own serving.
    assert eff.food.grams_per_each == 50
    assert eff.product == service.ProductRef(usual.id, usual.name, usual.brand)


def test_a_usual_with_no_nutrients_gives_the_factors_when_no_fallback_gives_the_numbers() -> (
    None
):
    plain = _plain(grams_per_each=40, calories=1.0)
    usual = _filed(plain, "Usual", grams_per_each=20)
    broken = _filed(plain, "Archived", **_ALL_MACROS, grams_per_each=50)
    broken = replace(broken, archived_at="2026-01-01T00:00:00Z")
    held = replace(plain, usual_product_id=usual.id, fallback_product_id=broken.id)
    eff = _resolved(held, usual, broken)
    assert (eff.source, eff.food.grams_per_each) == ("own", 20)
    typed = replace(held, **_ALL_MACROS, nutrition_source="manual")
    custom = _resolved(typed, usual, broken)
    assert (custom.source, custom.food.grams_per_each) == ("custom", 20)


def _factor_cases() -> dict[str, tuple[service.Food, tuple[service.Food, ...]]]:
    plain = _plain(grams_per_each=40, grams_per_ml=0.9)
    usual = _filed(plain, "Usual", grams_per_each=20, grams_per_ml=1.1)
    stocked = _filed(plain, "Stocked", calories=5.0, grams_per_each=21)
    block = _filed(plain, "Block", **_ALL_MACROS, grams_per_each=50)
    typed = {**_ALL_MACROS, "nutrition_source": "manual"}
    ids = {"usual_product_id": usual.id, "fallback_product_id": block.id}
    return {
        "a fallback beside a usual with no nutrients": (
            replace(plain, **ids),
            (usual, block),
        ),
        "a fallback beside a usual with nutrients": (
            replace(plain, usual_product_id=stocked.id, fallback_product_id=block.id),
            (stocked, block),
        ),
        "custom numbers beside a fallback": (
            replace(plain, **ids, **typed),
            (usual, block),
        ),
        "a fallback alone": (replace(plain, fallback_product_id=block.id), (block,)),
        "an open food facts fallback beside a usual": (
            replace(plain, usual_product_id=usual.id, **_off_fallback(EGG_OFF)),
            (usual,),
        ),
        "no fallback": (replace(plain, usual_product_id=usual.id), (usual,)),
        "a product": (usual, (plain,)),
    }


@pytest.mark.parametrize("case", list(_factor_cases()))
def test_the_effective_food_carries_the_factors_resolved_factors_reads_and_names_no_fallback(
    case: str,
) -> None:
    food, others = _factor_cases()[case]
    catalog = {f.id: f for f in (food, *others)}
    eff = service.effective_food(food, catalog)
    factors = service.resolved_factors(food, service.resolve_product(food, catalog))
    assert factors.grams_per_each is not None
    assert factors.grams_per_each.value == eff.food.grams_per_each
    assert (factors.grams_per_ml.value if factors.grams_per_ml else None) == (
        eff.food.grams_per_ml
    )
    # Nothing a conversion names is the fallback: the food's own id and name, or the
    # usual product the food stands by.
    named = {factors.grams_per_each.food_id, factors.grams_per_ml.food_id}  # pyright: ignore[reportOptionalMemberAccess]
    assert named <= {food.id, food.usual_product_id}


def test_with_no_fallback_a_food_reads_what_it_always_read() -> None:
    for own in (
        {},
        {"calories": 100.0},
        _ALL_MACROS | {"nutrition_source": "manual"},
        _ALL_MACROS | {"nutrition_source": "openfoodfacts"},
    ):
        plain = _plain(**own)
        eff = _resolved(plain)
        assert eff.product is None
        assert eff.food.calories == plain.calories
        assert eff.food.nutrition_source == plain.nutrition_source
        assert eff.source == ("custom" if service.has_custom_numbers(plain) else "own")


def test_a_fallback_never_names_a_product_and_the_food_keeps_its_own_identity() -> None:
    plain = _plain(usual_added_at="2026-11-01T00:00:00Z")
    product = _filed(plain, **_ALL_MACROS, grams_per_each=61)
    by_product = _resolved(replace(plain, fallback_product_id=product.id), product)
    by_off = _resolved(replace(plain, **_off_fallback(EGG_OFF)))
    for eff in (by_product, by_off):
        assert eff.source == "fallback"
        assert eff.product is None
        assert (eff.food.id, eff.food.name) == (plain.id, "Eggs")
        assert eff.food.usual_product_id is None
        assert eff.food.generic_food_id is None
    assert by_product.food.grams_per_each == 61


def test_the_serving_of_a_fallback_product_goes_with_its_numbers() -> None:
    plain = _plain(grams_per_each=40)
    product = _filed(plain, **_ALL_MACROS, grams_per_each=61, grams_per_ml=1.03)
    eff = _resolved(replace(plain, fallback_product_id=product.id), product)
    assert (eff.food.grams_per_each, eff.food.grams_per_ml) == (61, 1.03)
    own = _resolved(replace(plain, calories=None))
    assert own.food.grams_per_each == 40


def test_a_fallback_fills_the_saturated_fat_the_food_lacks_on_the_same_basis() -> None:
    plain = _plain(saturated_fat_g=3.1)
    product = _filed(plain, **_ALL_MACROS, saturated_fat_g=None)
    eff = _resolved(replace(plain, fallback_product_id=product.id), product)
    assert (eff.source, eff.food.saturated_fat_g) == ("fallback", 3.1)
    per_ml = _filed(plain, "Cream", **_ALL_MACROS, nutrition_basis="100ml")
    other = _resolved(replace(plain, fallback_product_id=per_ml.id), per_ml)
    assert (other.food.nutrition_basis, other.food.saturated_fat_g) == ("100ml", None)


def test_a_usual_with_no_nutrients_adds_nothing_to_the_numbers_a_fallback_gives() -> (
    None
):
    plain = _plain()
    usual = _filed(plain, "Usual", saturated_fat_g=2.0)
    product = _filed(plain, **_ALL_MACROS, saturated_fat_g=None)
    held = replace(plain, usual_product_id=usual.id, fallback_product_id=product.id)
    eff = _resolved(held, usual, product)
    assert (eff.source, eff.food.saturated_fat_g) == ("fallback", None)
    # Where no fallback gives the numbers the usual fills it, as it always did.
    none = _resolved(replace(held, fallback_product_id=None), usual)
    assert (none.source, none.food.saturated_fat_g) == ("own", 2.0)


def test_the_stored_fallback_is_read_from_the_columns_the_row_holds() -> None:
    row = {
        "id": service.new_id(),
        "household_id": HH,
        "kind": "food",
        "name": "Eggs",
        "normalized_name": "eggs",
        "fallback_product_id": None,
        "fallback_off_code": "0123456789012",
        "fallback_off": json.dumps(EGG_OFF),
    }
    food = service.food_from_row(row)
    assert food.fallback_off_code == "0123456789012"
    assert food.fallback_off is not None
    assert food.fallback_off["per_100"]["calories"] == 143
    assert (
        service.food_to_row(food)
        .keys()
        .isdisjoint({"fallback_product_id", "fallback_off_code", "fallback_off"})
    )
    assert (
        service.food_from_row(row | {"fallback_off": "not json"}).fallback_off is None
    )
    assert service.food_from_row(row | {"fallback_off": None}).fallback_off is None
    product = service.new_id()
    held = service.food_from_row(
        row
        | {
            "fallback_product_id": product,
            "fallback_off_code": None,
            "fallback_off": None,
        }
    )
    assert (held.fallback_product_id, held.fallback_off_code, held.fallback_off) == (
        product,
        None,
        None,
    )
