"""The catalog's pure rules, ported from ``domain/foods*.test.ts``,
``quantity.test.ts`` and ``product-*.test.ts``: name identity, same-food, usuals,
nutrition per 100 (null is unknown), units through ``to_grams`` and the OFF quality
columns (``[]`` against ``None``)."""

import asyncio
import itertools
import json
import random
import re
import time
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Mapping,
    Sequence,
)
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, LiteralString, cast

import psycopg
import pytest
from psycopg import sql

from foodable_api.cli import merge_duplicate_foods as job
from foodable_api.core import (
    clock,
    db,
    food_source,
    js_number,
    off_sync,
    permissions,
    recipe_follow,
)
from foodable_api.core import product_score as ps
from foodable_api.core.actor import SystemActor, UserActor
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.db import Pools, run
from foodable_api.core.errors import ApiError, Code, to_tool_result
from foodable_api.core.flags import CACHE
from foodable_api.core.guard import undo_agent_action
from foodable_api.core.quantity import (
    Factors,
    ServingLine,
    convert_quantity,
    from_grams,
    nutrition_scale_amount,
    to_grams,
)
from foodable_api.domains.foods import service
from foodable_api.domains.foods.repository import FoodsStore
from foodable_api.domains.foods.service import (
    Food,
    FoodPatch,
    FoodQuality,
    new_food,
    normalize_food_name,
    off_quality_row_fields,
    same_food,
    usual_product_rows,
)
from foodable_api.domains.kitchen import service as kitchen_service
from foodable_api.domains.nutrition import service as nutrition
from foodable_api.domains.recipes import service as recipes_service
from tests.core.conftest import (
    HOUSEHOLD_ID,
    MEMBER_ID,
    OTHER_HOUSEHOLD_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    seed_household,
    served,
)
from tests.domains.foods.conftest import (
    COPY_NOT_WHOLE,
    CREAM_CODE,
    CREAM_OFF,
    EGG_CODE,
    EGG_OFF,
    EGGS,
    HELD_BARE,
    HELD_CREAM,
    KIRKLAND,
    LARGE_EGGS,
    MILK,
    PER_SERVING_OFF,
    call_tool,
    recorded_statements,
    seed_import_copy,
    seed_macro_foods,
    set_strict_macros,
    table_state,
    text,
)
from tests.domains.foods.test_routes import call
from tests.domains.kitchen.conftest import FRIDGE, kitchen
from tests.domains.kitchen.conftest import STORE as KITCHEN_STORE
from tests.support.bun_eval import bun_eval
from tests.support.pg import APP_ROLE, TempPostgres, copy_database
from tests.support.ts_server import run_ts, user_actor

__all__ = ["kitchen"]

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


async def test_a_scan_that_lands_on_a_quick_log_adds_no_number_per_100_g(
    bare: RealDb,
) -> None:
    async def scanned(**over: Any) -> service.Food:
        await _foods(
            lambda s: service.insert_food(
                s,
                new_food(
                    HH,
                    "food",
                    "Half & Half",
                    calories=850,
                    protein_g=30,
                    carbs_g=90,
                    fat_g=35,
                    nutrition_source="manual",
                    **over,
                ),
            )
        )
        food, created = await _from_hit(_hit(nutrition_basis="100g"))
        assert created is False
        return food

    quick = await scanned(quick_logged=True)
    assert (quick.quick_logged, quick.saturated_fat_g) == (True, None)
    assert (quick.calories, quick.sugar_g, quick.nutrition_basis) == (850, None, None)
    # What is no number of the food's still comes from the scan.
    assert quick.serving == ServingLine("1 portion (30 ml)", 30, "ml")
    bare.execute("delete from public.foods where id = %s", (quick.id,))
    # The same food unmarked is per 100 g, and fills as it always did.
    assert (await scanned()).saturated_fat_g == 6.7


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


async def test_adding_caffeine_which_off_never_supplies_makes_the_numbers_custom_and_keeps_the_basis(
    bare: RealDb,
) -> None:
    food, _ = await _from_hit(_hit())
    edited = await _edit(food.id, caffeine_mg=10)
    assert edited.caffeine_mg == 10
    assert (edited.nutrition_basis, edited.nutrition_source) == ("100ml", "manual")
    assert edited.calories == 133.3
    assert service.has_custom_numbers(edited)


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


# ---- an edit of an OFF-sourced food's numbers makes them custom, whoever says so


async def test_an_edit_that_also_sends_the_off_source_still_makes_new_numbers_custom(
    bare: RealDb,
) -> None:
    food, _ = await _from_hit(_hit())
    edited = await _edit(food.id, calories=120, nutrition_source="openfoodfacts")
    assert (edited.calories, edited.nutrition_source) == (120, "manual")
    assert service.has_custom_numbers(edited)
    # The same for a nutrient OFF never supplies.
    other, _ = await _from_hit(_cookies(), "99999999")
    assert other.nutrition_source == "openfoodfacts"
    sent = await _edit(other.id, caffeine_mg=5, nutrition_source="openfoodfacts")
    assert (sent.caffeine_mg, sent.nutrition_source) == (5, "manual")


async def test_sending_the_off_source_with_the_numbers_it_already_has_changes_nothing(
    bare: RealDb,
) -> None:
    food, _ = await _from_hit(_hit())
    same = await _edit(
        food.id, calories=food.calories, nutrition_source="openfoodfacts"
    )
    assert (same.calories, same.nutrition_source) == (133.3, "openfoodfacts")


async def test_clearing_all_four_macros_behaves_as_it_did(bare: RealDb) -> None:
    cleared = {"calories": None, "protein_g": None, "carbs_g": None, "fat_g": None}
    food, _ = await _from_hit(_hit())
    quiet = await _edit(food.id, **cleared)
    assert (quiet.calories, quiet.nutrition_source) == (None, "manual")
    kept, _ = await _from_hit(_cookies(), "99999999")
    sent = await _edit(kept.id, nutrition_source="openfoodfacts", **cleared)
    assert (sent.calories, sent.nutrition_source) == (None, "openfoodfacts")


@pytest.mark.parametrize("before", [None, "manual", "estimate", "recipe"])
@pytest.mark.parametrize(
    "typed", [{"calories": 90}, {"caffeine_mg": 3}], ids=["calories", "caffeine"]
)
@pytest.mark.parametrize("product", [False, True], ids=["plain food", "product"])
async def test_a_nutrient_edit_that_would_end_openfoodfacts_ends_manual_whatever_the_food_was(
    bare: RealDb, before: str | None, typed: dict[str, float], product: bool
) -> None:
    parent = await _plain_food("Soup")
    over: dict[str, Any] = {"generic_food_id": parent.id} if product else {}
    food = await _plain_food("Broth", calories=80, nutrition_source=before, **over)
    edited = await _edit(food.id, nutrition_source="openfoodfacts", **typed)
    assert edited.nutrition_source == "manual"
    # and an edit that sends no source ends as it always did: the food's own
    quiet = await _plain_food("Stew", calories=80, nutrition_source=before, **over)
    assert (await _edit(quiet.id, **typed)).nutrition_source == before


@pytest.mark.parametrize("named", ["estimate", "recipe"])
async def test_a_source_named_next_to_typed_numbers_other_than_openfoodfacts_stays_as_sent(
    bare: RealDb, named: str
) -> None:
    food = await _plain_food("Soup", **_ALL_MACROS, nutrition_source="manual")
    edited = await _edit(food.id, calories=90, nutrition_source=named)
    assert (edited.calories, edited.nutrition_source) == (90, named)
    assert service.has_custom_numbers(edited)


async def test_the_source_sent_stands_when_no_number_changes_or_all_four_macros_are_cleared(
    bare: RealDb,
) -> None:
    cleared = {"calories": None, "protein_g": None, "carbs_g": None, "fat_g": None}
    same = await _plain_food("Soup", calories=80, nutrition_source="manual")
    assert (
        await _edit(same.id, calories=80, nutrition_source="openfoodfacts")
    ).nutrition_source == "openfoodfacts"
    gone = await _plain_food("Broth", calories=80, nutrition_source="manual")
    sent = await _edit(gone.id, nutrition_source="openfoodfacts", **cleared)
    assert (sent.calories, sent.nutrition_source) == (None, "openfoodfacts")


async def test_caffeine_typed_on_an_off_food_without_macros_is_typed_not_cleared(
    bare: RealDb,
) -> None:
    food = await _plain_food("Tea", nutrition_source="openfoodfacts")
    edited = await _edit(food.id, caffeine_mg=50, nutrition_source="openfoodfacts")
    assert edited.nutrition_source == "manual"


@pytest.mark.parametrize("pick_kept", [True, False])
async def test_a_weight_the_person_picks_stands_when_the_kept_food_has_no_numbers(
    bare: RealDb, pick_kept: bool
) -> None:
    keep, quick = await _two("none", "quick")
    await _edit(keep.id, grams_per_each=50)
    assert quick.grams_per_each not in (None, 50)
    picks = {"grams_per_each": keep.id if pick_kept else quick.id}
    merged = await _in(
        lambda s: service.merge_food_pair(s, HH, keep.id, quick.id, picks)
    )
    assert merged.grams_per_each == (50 if pick_kept else quick.grams_per_each)
    assert (merged.calories, merged.quick_logged) == (quick.calories, True)


_LONG = 33.333333333333336


async def _hold_a_long_number(real: RealDb, food_id: str) -> float:
    """Calories with more digits than a float write leaves, as a numeric made from
    text holds them."""
    real.execute(
        "update public.foods set calories = '33.333333333333336'::numeric where id = %s",
        (food_id,),
    )
    assert (await _reread(food_id)).calories == _LONG
    return _LONG


async def test_a_long_number_the_food_already_holds_is_no_edit_when_sent_back(
    bare: RealDb,
) -> None:
    food = await _plain_food("Soup", **_ALL_MACROS, nutrition_source="openfoodfacts")
    held = await _hold_a_long_number(bare, food.id)
    assert (await _edit(food.id, calories=held)).nutrition_source == "openfoodfacts"
    assert (await _edit(food.id, calories=34)).nutrition_source == "manual"


@pytest.mark.parametrize("kind", ["quick", "off"])
async def test_a_pair_merge_that_keeps_a_long_number_changes_neither_source_nor_mark(
    bare: RealDb, kind: str
) -> None:
    keep, drop = await _two(kind, "custom")
    await _hold_a_long_number(bare, keep.id)
    before = await _reread(keep.id)
    merged = await _in(lambda s: service.merge_food_pair(s, HH, keep.id, drop.id, {}))
    assert (merged.nutrition_source, merged.quick_logged) == (
        before.nutrition_source,
        before.quick_logged,
    )


async def test_the_largest_float_is_stored_finite(bare: RealDb) -> None:
    food = await _plain_food("Soup", calories=80, nutrition_source="manual")
    await _edit(food.id, fiber_g=1.7976931348623157e308)
    assert bare.scalar(
        "select fiber_g < 'Infinity' from public.foods where id = %s", (food.id,)
    )


async def test_an_edit_of_a_quick_logged_food_s_numbers_ends_its_mark(
    bare: RealDb,
) -> None:
    quick = await _plain_food("Lunch", calories=500, nutrition_source="manual")
    bare.execute(
        "update public.foods set quick_logged = true where id = %s", (quick.id,)
    )
    assert (await _edit(quick.id, name="Lunch 2")).quick_logged is True
    assert (await _edit(quick.id, caffeine_mg=0)).quick_logged is True
    assert (await _edit(quick.id, protein_g=0)).quick_logged is False
    again = await _plain_food("Dinner", calories=600, nutrition_source="manual")
    bare.execute(
        "update public.foods set quick_logged = true where id = %s", (again.id,)
    )
    assert (await _edit(again.id, calories=650)).quick_logged is False


async def test_add_usual_by_hand_over_an_off_sourced_food_ends_as_manual(
    bare: RealDb,
) -> None:
    await _scanned(
        "Half & Half",
        off_source_id=_HALF,
        nutrition_source="openfoodfacts",
        nutrition_basis="100ml",
        calories=130,
    )
    typed = await _by_hand("Half & Half")
    assert (typed.calories, typed.protein_g, typed.fat_g, typed.nutrition_source) == (
        130,
        3,
        11,
        "manual",
    )
    assert service.has_custom_numbers(typed)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (None, "manual"),
        ("manual", "manual"),
        ("estimate", "estimate"),
        ("openfoodfacts", "manual"),
    ],
)
async def test_add_usual_by_hand_over_a_quick_logged_food_ends_its_mark_as_typing_a_number_does(
    bare: RealDb, before: str | None, after: str
) -> None:
    quick = await _plain_food(
        "Half & Half",
        calories=130,
        nutrition_source=before,
        nutrition_basis="100ml",
        quick_logged=True,
    )
    typed = await _by_hand("Half & Half")
    assert (typed.id, typed.protein_g, typed.fat_g) == (quick.id, 3, 11)
    assert (typed.nutrition_source, typed.quick_logged) == (after, False)
    held = bare.scalar(
        "select quick_logged from public.foods where id = %s", (quick.id,)
    )
    assert held is False


async def test_add_usual_by_hand_that_types_no_new_number_leaves_a_quick_log_s_mark(
    bare: RealDb,
) -> None:
    quick = await _plain_food(
        "Half & Half",
        calories=130,
        protein_g=3,
        carbs_g=4,
        fat_g=11,
        nutrition_source="manual",
        nutrition_basis="100ml",
        quick_logged=True,
    )
    typed = await _by_hand("Half & Half")
    assert (typed.id, typed.quick_logged) == (quick.id, True)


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


@pytest.mark.parametrize(
    ("own_numbers_in_use", "due"),
    [(True, []), (False, [("low", "3 left, below 5")])],
    ids=["its own numbers in use", "a usual's numbers in use"],
)
def test_low_counts_a_weight_in_stock_of_a_quick_log_only_when_its_own_numbers_are_not_in_use(
    own_numbers_in_use: bool, due: list[tuple[str, str]]
) -> None:
    """2 each and 340 g of a burrito that weighs 340 g, added when under 5: the 340 g
    is one more each when the weight is read, and no amount of it when the numbers are
    one serving's (the stock is then unknown, not low)."""
    burrito = _due_usual(
        restock_when_low=True,
        restock_low_level=5,
        default_unit="each",
        grams_per_each=340,
        quick_logged=own_numbers_in_use,
    )
    assert _due(burrito, [_held(2), _held(340, "g")]) == due


@pytest.mark.parametrize(
    ("quick_logged", "usual", "left"),
    [
        (True, True, "0.5 left, below 1"),
        (False, True, "0.5 left, below 1"),
        (True, False, None),
    ],
    ids=[
        "a quick log under a usual with numbers",
        "the same food that is not a quick log",
        "a quick log whose own numbers are in use",
    ],
)
def test_low_reads_a_burrito_row_by_the_numbers_in_use_whatever_its_own_mark_says(
    quick_logged: bool, usual: bool, left: str | None
) -> None:
    """170 g of a burrito that weighs 340 g, usual amount 4 each (low below 1): half an
    each where its usual's numbers are in use or it is no quick log; no amount of each
    when its own numbers, one serving's, are (the stock is then unknown, not low). The
    row's own mark says the same in all three, so it is read through the effective
    food."""
    burrito = replace(
        new_food(HH, "food", "Burrito"),
        id="burrito",
        calories=850,
        protein_g=30,
        carbs_g=90,
        fat_g=35,
        nutrition_source="manual",
        quick_logged=quick_logged,
        grams_per_each=340,
        default_unit="each",
        usual_amount=service.UsualAmount(4, "each"),
        usual_product_id="deli" if usual else None,
    )
    deli = replace(
        new_food(HH, "food", "Deli burrito"),
        id="deli",
        generic_food_id="burrito",
        calories=200,
        protein_g=8,
        carbs_g=20,
        fat_g=9,
        nutrition_source="manual",
    )
    by_id = service.effective_foods_from_listed([burrito, deli])
    reason = service._low_reason(  # pyright: ignore[reportPrivateUsage]
        burrito, [_held(170, "g", "burrito")], by_id
    )
    assert reason == left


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


@pytest.mark.parametrize(("usual_basis", "saturated"), [("100g", None), ("100ml", 2.0)])
def test_a_usual_products_saturated_fat_fills_a_block_only_on_its_own_basis(
    usual_basis: str, saturated: float | None
) -> None:
    plain = _plain(**_ALL_MACROS, nutrition_source="manual", nutrition_basis="100ml")
    usual = _filed(plain, "Usual", saturated_fat_g=2.0, nutrition_basis=usual_basis)
    eff = _resolved(replace(plain, usual_product_id=usual.id), usual)
    # The usual has no nutrients, so the numbers stay the ones typed per 100 ml.
    assert (eff.source, eff.food.nutrition_basis) == ("custom", "100ml")
    assert eff.food.saturated_fat_g == saturated


def test_merging_allergens_keeps_the_order_of_first_appearance_and_drops_repeats() -> (
    None
):
    plain = ["en:milk", "en:eggs"]
    usual = ["en:soy", "en:eggs", "en:soy", "en:gluten", "en:milk"]
    merged = service.merge_allergens(plain, usual)
    assert merged == ["en:milk", "en:eggs", "en:soy", "en:gluten"]
    # Neither list is written to, and the answer is a list of its own.
    assert plain == ["en:milk", "en:eggs"]
    assert usual == ["en:soy", "en:eggs", "en:soy", "en:gluten", "en:milk"]
    assert merged is not plain
    assert service.merge_allergens([], usual) == [
        "en:soy",
        "en:eggs",
        "en:gluten",
        "en:milk",
    ]
    assert service.merge_allergens(plain, []) == ["en:milk", "en:eggs"]


def _allergens_of(food: service.Food, *others: service.Food) -> list[str]:
    return _resolved(food, *others).food.allergens


def test_a_food_lists_its_own_allergens_then_its_usual_s_then_its_fallback_s_once_each() -> (
    None
):
    plain = _plain(allergens=["egg", "soy"])
    usual = _filed(plain, "Usual", allergens=["milk", "egg"])
    block = _filed(plain, "Block", **_ALL_MACROS, allergens=["soy", "sesame", "milk"])
    food = replace(plain, usual_product_id=usual.id, fallback_product_id=block.id)
    # The usual has no nutrients, so the fallback gives the numbers and both add theirs.
    eff = _resolved(food, usual, block)
    assert eff.source == "fallback"
    assert eff.food.allergens == ["egg", "soy", "milk", "sesame"]
    # Read again, or read from a copy of the rows, it is the same list in the same order.
    assert _allergens_of(food, block, usual) == ["egg", "soy", "milk", "sesame"]
    # Nothing is written onto the food: its own list and the products' are as they were.
    assert (food.allergens, usual.allergens, block.allergens) == (
        ["egg", "soy"],
        ["milk", "egg"],
        ["soy", "sesame", "milk"],
    )


def test_a_fallback_s_allergens_join_only_while_its_numbers_are_the_ones_in_use() -> (
    None
):
    plain = _plain(allergens=["egg"])
    usual = _filed(plain, "Usual", allergens=["milk"])
    with_numbers = _filed(plain, "Usual", **_ALL_MACROS, allergens=["soy"])
    block = _filed(plain, "Block", **_ALL_MACROS, allergens=["sesame"])
    typed = {**_ALL_MACROS, "nutrition_source": "manual"}
    held = replace(plain, fallback_product_id=block.id)
    assert _allergens_of(held, block) == ["egg", "sesame"]
    # A usual with numbers is where the numbers come from: its allergens, not the fallback's.
    under_usual = replace(held, usual_product_id=with_numbers.id)
    assert _allergens_of(under_usual, with_numbers, block) == ["egg", "soy"]
    # Typed numbers mean no fallback, so it adds none; a usual with no numbers still adds its own.
    custom = replace(held, **typed, usual_product_id=usual.id)
    eff = _resolved(custom, usual, block)
    assert (eff.source, eff.food.allergens) == ("custom", ["egg", "milk"])
    # The fallback goes (or the product is archived, or filed elsewhere): so do its allergens.
    gone = replace(held, fallback_product_id=None)
    assert _allergens_of(gone) == ["egg"]
    archived = replace(block, archived_at="2026-01-01T00:00:00Z")
    assert _allergens_of(held, archived) == ["egg"]
    assert _allergens_of(plain) == ["egg"]


_OFF_ALLERGEN_TAGS: list[tuple[str, Any, list[str]]] = [
    ("milk and gluten", ["en:milk", "en:gluten"], ["milk", "wheat"]),
    ("a repeat and a synonym", ["en:milk", "en:lactose", "en:milk"], ["milk"]),
    (
        "another language and an unknown tag",
        ["fr:lait", "en:made-up", "en:eggs"],
        ["egg"],
    ),
    (
        "spaces, case and underscores",
        [" EN:Tree_Nuts ", "en:sesame-seeds"],
        ["tree_nut", "sesame"],
    ),
    ("odd entries among good ones", [None, 3, {"x": 1}, "en:soy"], ["soy"]),
    ("not a list", "en:milk", []),
    ("a number", 5, []),
    ("an object", {"en:milk": 1}, []),
    ("null", None, []),
    ("an empty list", [], []),
]


@pytest.mark.parametrize(
    ("label", "tags", "expected"),
    _OFF_ALLERGEN_TAGS,
    ids=[c[0] for c in _OFF_ALLERGEN_TAGS],
)
def test_an_open_food_facts_fallback_adds_the_allergens_a_scan_of_it_would_store(
    label: str, tags: Any, expected: list[str]
) -> None:
    document = {**EGG_OFF, "allergens_tags": tags}
    plain = _plain(allergens=["fish"], **_off_fallback(document))
    eff = _resolved(plain)
    assert eff.source == "fallback"
    assert eff.food.allergens == ["fish", *(a for a in expected if a != "fish")]
    # The one mapping a scan reads: the same product scanned stores the same list.
    scanned = food_source.normalize_off_product(document, EGG_CODE, "")
    assert service.allergens_of_hit(scanned) == expected
    assert service.allergens_of_hit(plain.fallback_off or {}) == expected


def test_an_open_food_facts_document_without_allergens_adds_none() -> None:
    plain = _plain(allergens=["fish"], **_off_fallback(EGG_OFF))
    assert "allergens_tags" not in (plain.fallback_off or {})
    assert _allergens_of(plain) == ["fish"]


def test_a_hit_that_lists_its_own_allergens_is_read_as_a_scan_reads_it() -> None:
    assert service.allergens_of_hit(
        {"allergens": ["milk", 7], "allergens_tags": ["en:egg"]}
    ) == [
        "milk",
        "7",
    ]
    assert service.allergens_of_hit(
        {"allergens": "milk", "allergens_tags": ["en:egg"]}
    ) == ["egg"]


async def test_a_scan_stores_the_allergens_a_fallback_of_the_same_product_adds(
    bare: RealDb,
) -> None:
    document = {**EGG_OFF, "allergens_tags": ["en:milk", "en:gluten", "fr:lait"]}
    hit = food_source.normalize_off_product(document, EGG_CODE, "2026-11-01T00:00:00Z")
    scanned, created = await _from_hit(hit, EGG_CODE)
    assert created
    held = _plain(**_off_fallback(document))
    assert scanned.allergens == ["milk", "wheat"]
    assert _allergens_of(held) == scanned.allergens


def test_rating_a_product_reads_only_the_food_s_own_allergens_not_its_fallback_s() -> (
    None
):
    document = {**EGG_OFF, "allergens_tags": ["en:milk", "en:eggs"]}
    plain = _plain(allergens=["fish"], **_off_fallback(document))
    assert _allergens_of(plain) == ["fish", "milk", "egg"]
    assert service.allergen_tags_for_food(plain) == ["en:fish"]
    assert service.product_check_from_food(plain).allergens_tags == ["en:fish"]


def _effective_cases() -> dict[
    str, tuple[service.Food, tuple[service.Food, ...], str, float | None, float]
]:
    """Each way a food's numbers are read, as (food, the rows it reads beside it, the
    source, the calories and the grams per each the answer carries)."""
    plain = _plain(
        calories=1.0,
        grams_per_each=40,
        allergens=["en:eggs"],
        usual_amount=service.UsualAmount(12, "each"),
    )
    usual = _filed(
        plain, "Usual", **_ALL_MACROS, grams_per_each=20, allergens=["en:milk"]
    )
    block = _filed(plain, "Block", **_ALL_MACROS, grams_per_each=50)
    typed = {**_ALL_MACROS, "nutrition_source": "manual"}
    return {
        "a usual product": (
            replace(plain, usual_product_id=usual.id),
            (usual,),
            "usual",
            143.0,
            20,
        ),
        "a fallback product": (
            replace(plain, fallback_product_id=block.id),
            (block,),
            "fallback",
            143.0,
            50,
        ),
        "an open food facts fallback": (
            replace(plain, **_off_fallback(EGG_OFF)),
            (),
            "fallback",
            143.0,
            50,
        ),
        "custom numbers": (replace(plain, **typed), (), "custom", 143.0, 40),
        "its own columns": (plain, (), "own", 1.0, 40),
    }


@pytest.mark.parametrize("case", list(_effective_cases()))
def test_the_effective_food_is_a_copy_of_its_own_and_changes_no_row_it_read(
    case: str,
) -> None:
    food, others, source, calories, grams = _effective_cases()[case]
    catalog = {f.id: f for f in (food, *others)}
    before = deepcopy(catalog)
    eff = service.effective_food(food, catalog)
    assert (eff.source, eff.food.calories, eff.food.grams_per_each) == (
        source,
        calories,
        grams,
    )
    assert all(eff.food is not row for row in catalog.values())
    assert eff.food.allergens is not food.allergens
    assert eff.food.usual_amount is not food.usual_amount
    assert catalog == before
    # Writing to the answer reaches none of the rows it was read from.
    eff.food.allergens.append("en:sesame")
    assert eff.food.usual_amount is not None
    eff.food.usual_amount.amount = 99
    eff.food.calories = -1.0
    assert catalog == before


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


# ============================================================================
# Which numbers a merged food keeps
#
# Which numbers a merged food ends with.
#
# One rule for every merge: a kept food with custom numbers keeps them; one without
# takes the dropped food's custom numbers when only that food has them; and when
# neither food has them it keeps the numbers it has, else takes the dropped food's. A
# quick-logged food is the exception, because its numbers are per serving: they never
# pass to the other food. The web's pair merge leaves the numbers to the person's
# picks.
#
# Each table below has a row per kept food and a column per dropped food: ``none`` (no
# numbers), ``stray`` (one macro), ``off`` (Open Food Facts' four macros), ``custom``
# (four macros typed on the food, with a weight for one piece) and ``quick`` (a quick
# log's per-serving numbers, 100 g to the piece, marked). A cell is what the kept food
# ends with: calories, protein, carbs, fat, source, ``grams_per_each`` and the mark.
# ============================================================================

Cell = tuple[
    float | None,
    float | None,
    float | None,
    float | None,
    str | None,
    float | None,
    bool,
]

NO_NUMBERS: Cell = (None, None, None, None, None, None, False)
STRAY: Cell = (100, None, None, None, "manual", None, False)
OFF: Cell = (150, 5, 10, 6, "openfoodfacts", None, False)
CUSTOM: Cell = (200, 10, 20, 8, "manual", 50, False)
QUICK: Cell = (250, 12, 30, 9, "manual", 100, True)
KINDS = ("none", "stray", "off", "custom", "quick")


def _fields(kind: str, off_code: str) -> dict[str, Any]:
    """The fields that make a food of this kind (see the cells above)."""
    if kind == "none":
        return {}
    if kind == "stray":
        return {"calories": 100, "nutrition_source": "manual"}
    if kind == "off":
        return {
            "calories": 150,
            "protein_g": 5,
            "carbs_g": 10,
            "fat_g": 6,
            "nutrition_source": "openfoodfacts",
            "off_source_id": off_code,
            "nutrition_basis": "100g",
        }
    numbers: dict[str, Any] = {
        "protein_g": 10,
        "carbs_g": 20,
        "fat_g": 8,
        "nutrition_source": "manual",
        "nutrition_basis": "100g",
    }
    if kind == "custom":
        return {**numbers, "calories": 200, "grams_per_each": 50}
    assert kind == "quick"
    return {
        "calories": 250,
        "protein_g": 12,
        "carbs_g": 30,
        "fat_g": 9,
        "nutrition_source": "manual",
        "nutrition_basis": "100g",
        "grams_per_each": 100,
        "quick_logged": True,
    }


async def _in[T](fn: Callable[[FoodsStore], Awaitable[T]]) -> T:
    async with run(ME) as tx:
        return await fn(FoodsStore(tx))


async def _make_of_kind(
    name: str, kind: str, off_code: str = "1000000000001", **over: Any
) -> service.Food:
    food = new_food(HH, "food", name, **{**_fields(kind, off_code), **over})
    return await _in(lambda s: service.insert_food(s, food))


async def _two(keep_kind: str, drop_kind: str) -> tuple[service.Food, service.Food]:
    """The kept food, then the dropped one: two names for one food."""
    keep = await _make_of_kind("Brown rice", keep_kind, "1000000000001")
    drop = await _make_of_kind("Brown-rice", drop_kind, "1000000000002")
    return keep, drop


def _cell(food: service.Food) -> Cell:
    return (
        food.calories,
        food.protein_g,
        food.carbs_g,
        food.fat_g,
        food.nutrition_source,
        food.grams_per_each,
        food.quick_logged,
    )


async def _reread(food_id: str) -> service.Food:
    found = await _in(lambda s: service.get_food(s, HH, food_id))
    assert found is not None
    return found


# A kept food by a dropped food, merged by an agent or on the Foods page (one
# ``merge_foods``). Where only the dropped food has custom numbers the kept one takes
# them with their weight for one piece; a quick log's numbers and weight never leave
# it, and it gives them up only to custom numbers.
AGENT_MERGE: dict[tuple[str, str], Cell] = {
    ("none", "none"): NO_NUMBERS,
    ("none", "stray"): STRAY,
    ("none", "off"): OFF,
    ("none", "custom"): CUSTOM,
    ("none", "quick"): NO_NUMBERS,
    ("stray", "none"): STRAY,
    ("stray", "stray"): STRAY,
    ("stray", "off"): STRAY,
    ("stray", "custom"): CUSTOM,
    ("stray", "quick"): STRAY,
    ("off", "none"): OFF,
    ("off", "stray"): OFF,
    ("off", "off"): OFF,
    ("off", "custom"): CUSTOM,
    ("off", "quick"): OFF,
    ("custom", "none"): CUSTOM,
    ("custom", "stray"): CUSTOM,
    ("custom", "off"): CUSTOM,
    ("custom", "custom"): CUSTOM,
    ("custom", "quick"): CUSTOM,
    ("quick", "none"): QUICK,
    ("quick", "stray"): QUICK,
    ("quick", "off"): QUICK,
    ("quick", "custom"): CUSTOM,
    ("quick", "quick"): QUICK,
}


@pytest.mark.parametrize(("keep_kind", "drop_kind"), list(AGENT_MERGE))
async def test_a_merge_keeps_the_numbers_the_rule_says(
    bare: RealDb, keep_kind: str, drop_kind: str
) -> None:
    keep, drop = await _two(keep_kind, drop_kind)
    merged = await _in(lambda s: service.merge_foods(s, HH, keep.id, drop.id))
    assert _cell(merged) == AGENT_MERGE[keep_kind, drop_kind]
    assert _cell(await _reread(keep.id)) == AGENT_MERGE[keep_kind, drop_kind]


# The same pairs in the web's pair merge with every pick left on the kept food (what
# the compare page proposes): the picks stand, so no other food's numbers replace the
# kept food's own, custom or not. A kept food with none still takes what the other has,
# a quick log's included, with its mark and its weight for one piece. A weight the kept
# food lacks is filled from the other food, a quick log's too (the weight is never part
# of the numbers picked).
PAIR_MERGE: dict[tuple[str, str], Cell] = {
    ("none", "none"): NO_NUMBERS,
    ("none", "stray"): STRAY,
    ("none", "off"): OFF,
    ("none", "custom"): CUSTOM,
    ("none", "quick"): QUICK,
    ("stray", "none"): STRAY,
    ("stray", "stray"): STRAY,
    ("stray", "off"): STRAY,
    ("stray", "custom"): (100, None, None, None, "manual", 50, False),
    ("stray", "quick"): (100, None, None, None, "manual", 100, False),
    ("off", "none"): OFF,
    ("off", "stray"): OFF,
    ("off", "off"): OFF,
    ("off", "custom"): (150, 5, 10, 6, "openfoodfacts", 50, False),
    ("off", "quick"): (150, 5, 10, 6, "openfoodfacts", 100, False),
    ("custom", "none"): CUSTOM,
    ("custom", "stray"): CUSTOM,
    ("custom", "off"): CUSTOM,
    ("custom", "custom"): CUSTOM,
    ("custom", "quick"): CUSTOM,
    ("quick", "none"): QUICK,
    ("quick", "stray"): QUICK,
    ("quick", "off"): QUICK,
    ("quick", "custom"): QUICK,
    ("quick", "quick"): QUICK,
}


@pytest.mark.parametrize(("keep_kind", "drop_kind"), list(PAIR_MERGE))
async def test_a_pair_merge_leaves_the_numbers_to_the_picks(
    bare: RealDb, keep_kind: str, drop_kind: str
) -> None:
    keep, drop = await _two(keep_kind, drop_kind)
    merged = await _in(lambda s: service.merge_food_pair(s, HH, keep.id, drop.id, {}))
    assert _cell(merged) == PAIR_MERGE[keep_kind, drop_kind]
    assert _cell(await _reread(keep.id)) == PAIR_MERGE[keep_kind, drop_kind]


# The job's merge of the same pairs, the older food with more references first: a
# pair whose numbers differ is left alone (as it always was), and an ordinary food is
# kept over a quick log whatever the references say. ``None``: both foods stay.
AUTOMATIC_MERGE: dict[tuple[str, str], Cell | None] = {
    ("none", "none"): NO_NUMBERS,
    ("none", "stray"): STRAY,
    ("none", "off"): OFF,
    ("none", "custom"): CUSTOM,
    ("none", "quick"): NO_NUMBERS,
    ("stray", "none"): STRAY,
    ("stray", "stray"): STRAY,
    ("stray", "off"): None,
    ("stray", "custom"): None,
    ("stray", "quick"): None,
    ("off", "none"): OFF,
    ("off", "stray"): None,
    ("off", "off"): OFF,
    ("off", "custom"): None,
    ("off", "quick"): None,
    ("custom", "none"): CUSTOM,
    ("custom", "stray"): None,
    ("custom", "off"): None,
    ("custom", "custom"): CUSTOM,
    ("custom", "quick"): None,
    ("quick", "none"): NO_NUMBERS,
    ("quick", "stray"): None,
    ("quick", "off"): None,
    ("quick", "custom"): None,
    ("quick", "quick"): QUICK,
}


def _refer_to(real: RealDb, food_id: str, times: int) -> None:
    """``times`` meal items naming the food: its references."""
    meal = "00000000-0000-4000-8000-0e0000000001"
    real.execute(
        "insert into public.meals (id, user_id, description) values (%s, %s, 'Rice') "
        "on conflict do nothing",
        (meal, OWNER_ID),
    )
    for _ in range(times):
        real.execute(
            "insert into public.meal_items (meal_id, user_id, household_id, food_id, "
            "label) values (%s, %s, %s, %s, 'Rice')",
            (meal, OWNER_ID, HH, food_id),
        )


async def _live(real: RealDb, ids: tuple[str, str]) -> list[service.Food]:
    live = [
        str(i)
        for (i,) in real.rows(
            "select id::text from public.foods where archived_at is null "
            "and id = any(%s::uuid[]) order by created_at",
            (list(ids),),
        )
    ]
    return [await _reread(i) for i in live]


@pytest.mark.parametrize(("keep_kind", "drop_kind"), list(AUTOMATIC_MERGE))
async def test_the_duplicate_job_merges_the_pair_the_rule_says(
    bare: RealDb, keep_kind: str, drop_kind: str
) -> None:
    older, newer = await _two(keep_kind, drop_kind)
    bare.execute(
        "update public.foods set created_at = '2026-01-01T00:00:00Z' where id = %s",
        (older.id,),
    )
    bare.execute(
        "update public.foods set created_at = '2026-01-02T00:00:00Z' where id = %s",
        (newer.id,),
    )
    _refer_to(bare, older.id, 2)
    report = await job.run_job(apply=True)
    mine = next(h for h in report.households if h.household_id == HH)
    live = await _live(bare, (older.id, newer.id))
    expected = AUTOMATIC_MERGE[keep_kind, drop_kind]
    if expected is None:
        assert (len(mine.merges), len(mine.skipped)) == (0, 1)
        assert [_cell(f) for f in live] == [_cell(older), _cell(newer)]
    else:
        assert (len(mine.merges), len(mine.skipped)) == (1, 0)
        assert [_cell(f) for f in live] == [expected]


# ---- what goes with the numbers


def _quality(grade: str | None, nova: int | None) -> FoodQuality:
    return FoodQuality(
        nutriscore_grade=grade, nova_group=nova, fetched_at="2026-11-01T00:00:00Z"
    )


async def test_custom_numbers_that_win_bring_their_basis_serving_saturated_fat_and_labels(
    bare: RealDb,
) -> None:
    keep = await _make_of_kind(
        "Brown rice",
        "off",
        calories=133.3,
        nutrition_basis="100ml",
        serving=ServingLine("1 portion (30 ml)", 30, "ml"),
        saturated_fat_g=6.7,
        off_nutrient_levels={"fat": "high"},
        off_quality=_quality("c", 3),
    )
    drop = await _make_of_kind(
        "Brown-rice",
        "custom",
        serving=ServingLine("1 slice (40 g)", 40, "g"),
        saturated_fat_g=3,
        off_quality=_quality("b", None),
    )
    merged = await _in(lambda s: service.merge_foods(s, HH, keep.id, drop.id))
    assert (merged.calories, merged.nutrition_source) == (200, "manual")
    assert merged.nutrition_basis == "100g"
    assert merged.serving == ServingLine("1 slice (40 g)", 40, "g")
    assert merged.saturated_fat_g == 3
    assert merged.off_nutrient_levels is None
    # The product's grade and groups are not its numbers: the winner's come first
    # and the other's fill what it lacks.
    assert merged.off_quality is not None
    assert (merged.off_quality.nutriscore_grade, merged.off_quality.nova_group) == (
        "b",
        3,
    )
    # It keeps the product it was made from and no longer follows its numbers.
    assert merged.off_source_id == keep.off_source_id
    assert service.has_custom_numbers(merged)


@pytest.mark.parametrize(("typed", "expected"), [(3, 3), (None, None)])
async def test_custom_numbers_that_win_bring_the_saturated_fat_typed_with_them_or_none(
    bare: RealDb, typed: float | None, expected: float | None
) -> None:
    keep = await _make_of_kind("Brown rice", "off", saturated_fat_g=6.7)
    drop = await _make_of_kind("Brown-rice", "custom", saturated_fat_g=typed)
    merged = await _in(lambda s: service.merge_foods(s, HH, keep.id, drop.id))
    assert (merged.calories, merged.saturated_fat_g) == (200, expected)


async def test_a_kept_food_that_keeps_custom_numbers_takes_no_labels_from_the_other(
    bare: RealDb,
) -> None:
    keep = await _make_of_kind("Brown rice", "custom")
    drop = await _make_of_kind("Brown-rice", "off", off_nutrient_levels={"fat": "high"})
    merged = await _in(lambda s: service.merge_foods(s, HH, keep.id, drop.id))
    assert merged.off_nutrient_levels is None
    assert (merged.calories, merged.nutrition_source) == (200, "manual")


async def test_a_kept_food_with_no_numbers_takes_the_others_labels_with_them(
    bare: RealDb,
) -> None:
    keep = await _make_of_kind("Brown rice", "none")
    drop = await _make_of_kind("Brown-rice", "off", off_nutrient_levels={"fat": "high"})
    merged = await _in(lambda s: service.merge_foods(s, HH, keep.id, drop.id))
    assert merged.off_nutrient_levels == {"fat": "high"}


@pytest.mark.parametrize(
    ("serving", "expected"),
    [
        (
            ServingLine("1 cup (240 g)", 240, "g"),
            ServingLine("1 cup (240 g)", 240, "g"),
        ),
        (ServingLine("1 shot (30 ml)", 30, "ml"), None),
    ],
    ids=["per the same unit stays", "per another unit goes"],
)
async def test_the_kept_foods_serving_stays_only_when_it_is_per_the_winners_unit(
    bare: RealDb, serving: ServingLine, expected: ServingLine | None
) -> None:
    keep = await _make_of_kind("Brown rice", "off", serving=serving)
    drop = await _make_of_kind("Brown-rice", "custom")
    merged = await _in(lambda s: service.merge_foods(s, HH, keep.id, drop.id))
    assert (merged.nutrition_source, merged.serving) == ("manual", expected)


# ---- the pair merge's picks


async def test_a_pair_merge_that_picks_only_the_caffeine_makes_an_off_food_manual(
    bare: RealDb,
) -> None:
    keep = await _make_of_kind("Brown rice", "off", "1000000000001", caffeine_mg=10)
    drop = await _make_of_kind("Brown-rice", "off", "1000000000002", caffeine_mg=20)
    merged = await _in(
        lambda s: service.merge_food_pair(
            s, HH, keep.id, drop.id, {"caffeine_mg": drop.id}
        )
    )
    assert (merged.caffeine_mg, merged.nutrition_source) == (20, "manual")
    assert (merged.calories, merged.protein_g) == (150, 5)


async def test_a_pair_merge_that_picks_only_the_caffeine_keeps_a_typed_foods_source(
    bare: RealDb,
) -> None:
    keep = await _make_of_kind(
        "Brown rice", "custom", caffeine_mg=10, nutrition_source="estimate"
    )
    drop = await _make_of_kind("Brown-rice", "custom", caffeine_mg=20)
    merged = await _in(
        lambda s: service.merge_food_pair(
            s, HH, keep.id, drop.id, {"caffeine_mg": drop.id}
        )
    )
    assert (merged.caffeine_mg, merged.nutrition_source) == (20, "estimate")


async def test_a_pair_merge_that_keeps_the_caffeine_of_the_same_product_makes_it_manual(
    bare: RealDb,
) -> None:
    """Every number but the caffeine is picked from the food of the same product,
    which is OFF's own: the caffeine the kept food holds is typed, so it is no
    longer OFF's numbers."""
    keep = await _make_of_kind(
        "Brown rice",
        "off",
        caffeine_mg=10,
        calories=99,
        protein_g=1,
        carbs_g=2,
        fat_g=3,
    )
    drop = await _make_of_kind("Brown-rice", "off", off_source_id=keep.off_source_id)
    merged = await _in(
        lambda s: service.merge_food_pair(
            s,
            HH,
            keep.id,
            drop.id,
            {
                "calories": drop.id,
                "protein_g": drop.id,
                "carbs_g": drop.id,
                "fat_g": drop.id,
            },
        )
    )
    assert (merged.calories, merged.caffeine_mg, merged.nutrition_source) == (
        150,
        10,
        "manual",
    )


MACROS = ("calories", "protein_g", "carbs_g", "fat_g")
NUTRIENTS = (*MACROS, "fiber_g", "sugar_g", "alcohol_g", "caffeine_mg")


async def test_numbers_picked_from_a_quick_log_bring_its_mark_along_and_fill_an_empty_weight(
    bare: RealDb,
) -> None:
    keep = await _make_of_kind("Brown rice", "custom", grams_per_each=None)
    drop = await _make_of_kind("Brown-rice", "quick")
    picks = {w: drop.id for w in MACROS}
    merged = await _in(
        lambda s: service.merge_food_pair(s, HH, keep.id, drop.id, picks)
    )
    assert _cell(merged) == QUICK


async def test_the_weight_picked_for_one_piece_stands_over_a_quick_logs_with_its_numbers(
    bare: RealDb,
) -> None:
    keep = await _make_of_kind("Brown rice", "custom")
    drop = await _make_of_kind("Brown-rice", "quick")
    picks = {w: drop.id for w in MACROS} | {"grams_per_each": keep.id}
    merged = await _in(
        lambda s: service.merge_food_pair(s, HH, keep.id, drop.id, picks)
    )
    assert _cell(merged) == (250, 12, 30, 9, "manual", 50, True)


@pytest.mark.parametrize(
    ("keep_kind", "drop_kind", "weight_pick", "expected"),
    [
        # the numbers come from the quick log: the kept food's own weight stays ...
        ("custom", "quick", None, (250, 12, 30, 9, "manual", 50, True)),
        # ... and from the ordinary food: the kept quick log's typed weight stays
        ("quick", "custom", None, (200, 10, 20, 8, "manual", 100, False)),
        # a weight the request picks stands, whichever food it is picked from
        ("custom", "quick", "drop", (250, 12, 30, 9, "manual", 100, True)),
        ("custom", "quick", "keep", (250, 12, 30, 9, "manual", 50, True)),
        ("quick", "custom", "drop", (200, 10, 20, 8, "manual", 50, False)),
        ("quick", "custom", "keep", (200, 10, 20, 8, "manual", 100, False)),
    ],
)
async def test_the_weight_for_one_piece_stays_with_the_kept_food_unless_the_request_picks_the_other_s(
    bare: RealDb,
    keep_kind: str,
    drop_kind: str,
    weight_pick: str | None,
    expected: Cell,
) -> None:
    """The compare page posts a pick only for the rows a person clicked, and shows a
    "Grams per each" row when the two weights differ: a person who picks the numbers
    of one food and leaves the weight alone sends no pick for it, and the kept food's
    own weight stays: it is never one of the numbers picked."""
    keep = await _make_of_kind("Brown rice", keep_kind)
    drop = await _make_of_kind("Brown-rice", drop_kind)
    picks = {w: drop.id for w in MACROS}
    if weight_pick is not None:
        picks["grams_per_each"] = drop.id if weight_pick == "drop" else keep.id
    merged = await _in(
        lambda s: service.merge_food_pair(s, HH, keep.id, drop.id, picks)
    )
    assert _cell(merged) == expected


async def test_numbers_picked_from_an_ordinary_food_end_a_quick_logs_mark_and_keep_its_typed_weight(
    bare: RealDb,
) -> None:
    keep = await _make_of_kind("Brown rice", "quick")
    drop = await _make_of_kind("Brown-rice", "custom", grams_per_each=None)
    picks = {w: drop.id for w in MACROS}
    merged = await _in(
        lambda s: service.merge_food_pair(s, HH, keep.id, drop.id, picks)
    )
    assert _cell(merged) == (200, 10, 20, 8, "manual", 100, False)


async def test_numbers_picked_from_the_kept_quick_log_leave_its_mark_and_weight(
    bare: RealDb,
) -> None:
    keep = await _make_of_kind("Brown rice", "quick")
    drop = await _make_of_kind("Brown-rice", "custom", grams_per_each=None)
    merged = await _in(lambda s: service.merge_food_pair(s, HH, keep.id, drop.id, {}))
    assert _cell(merged) == QUICK


# ---- a quick log's numbers never pass, whichever way the merge is made


async def _merge_by_service(keep: str, drop: str) -> None:
    await _in(lambda s: service.merge_foods(s, HH, keep, drop))


async def _merge_by_tool(keep: str, drop: str) -> None:
    done = await call_tool(ME, "merge_foods", {"keep_id": keep, "drop_id": drop})
    assert done.get("isError") is not True, text(done)


async def _merge_by_job(keep: str, drop: str) -> None:
    report = await job.run_job(apply=True)
    mine = next(h for h in report.households if h.household_id == HH)
    assert [m.result for m in mine.merges] == [("merged", None)]


@pytest.mark.parametrize(
    ("merge", "kept"),
    [
        pytest.param(_merge_by_service, "none", id="service-none"),
        pytest.param(_merge_by_service, "custom", id="service-custom"),
        pytest.param(_merge_by_tool, "none", id="tool-none"),
        pytest.param(_merge_by_tool, "custom", id="tool-custom"),
        pytest.param(_merge_by_job, "none", id="job-none"),
    ],
)
async def test_a_quick_logs_numbers_and_weight_never_reach_the_food_it_is_merged_into(
    bare: RealDb, merge: Callable[[str, str], Awaitable[None]], kept: str
) -> None:
    bare.execute("update public.household_members set agents_can_delete = true")
    keep, quick = await _two(kept, "quick")
    # Its references outnumber the kept food's; that decides nothing.
    _refer_to(bare, quick.id, 3)
    await merge(keep.id, quick.id)
    assert _cell(await _reread(keep.id)) == (NO_NUMBERS if kept == "none" else CUSTOM)
    assert (await _reread(quick.id)).archived_at is not None


# What a pair merge and an agent's merge leave of the mark, the weight per piece and a
# nutrient other than the four macros, worked out from the rule rather than read from
# the code. In the web's pair merge the mark follows the four macros: a pick of any of
# them from the other food gives the kept food that food's mark (none when it is an
# ordinary food), a pick of only fiber, sugar, alcohol or caffeine changes no mark. The
# kept food's weight stays unless the other's is picked, and an empty one is filled from
# the other food. In an agent's merge the other food never takes a quick log's numbers
# or weight, and a kept quick log that takes the other's custom numbers loses its mark,
# takes that food's weight when it has one and otherwise keeps the one it holds.
# The cell: calories, mark, weight per piece, fiber.
Result = tuple[float | None, bool, float | None, float | None]
OTHER_MACROS = ("calories", "protein_g", "carbs_g", "fat_g")

PAIR_PICKS: list[
    tuple[str, str, str, dict[str, Any], dict[str, Any], dict[str, str], Result]
] = [
    # ordinary kept, quick log dropped, its four macros picked
    (
        "an ordinary food with no weight takes a quick log's macros and its weight",
        "custom",
        "quick",
        {"grams_per_each": None},
        {"grams_per_each": 340},
        dict.fromkeys(OTHER_MACROS, "drop"),
        (250, True, 340, None),
    ),
    (
        "an ordinary food with 340 g takes a quick log's macros and keeps 340 g",
        "custom",
        "quick",
        {"grams_per_each": 340},
        {"grams_per_each": None},
        dict.fromkeys(OTHER_MACROS, "drop"),
        (250, True, 340, None),
    ),
    (
        "the kept weight stands over the quick log's when the weight is not picked",
        "custom",
        "quick",
        {"grams_per_each": 50},
        {"grams_per_each": 340},
        dict.fromkeys(OTHER_MACROS, "drop"),
        (250, True, 50, None),
    ),
    (
        "the quick log's weight stands when it is picked",
        "custom",
        "quick",
        {"grams_per_each": 50},
        {"grams_per_each": 340},
        {**dict.fromkeys(OTHER_MACROS, "drop"), "grams_per_each": "drop"},
        (250, True, 340, None),
    ),
    # quick log kept, ordinary food dropped, its four macros picked
    (
        "a quick log with 340 g takes an ordinary food's macros and keeps 340 g",
        "quick",
        "custom",
        {"grams_per_each": 340},
        {"grams_per_each": None},
        dict.fromkeys(OTHER_MACROS, "drop"),
        (200, False, 340, None),
    ),
    (
        "a quick log with no weight takes an ordinary food's macros and its weight",
        "quick",
        "custom",
        {"grams_per_each": None},
        {"grams_per_each": 60},
        dict.fromkeys(OTHER_MACROS, "drop"),
        (200, False, 60, None),
    ),
    (
        "the quick log's own weight stands over the ordinary food's when not picked",
        "quick",
        "custom",
        {"grams_per_each": 340},
        {"grams_per_each": 60},
        dict.fromkeys(OTHER_MACROS, "drop"),
        (200, False, 340, None),
    ),
    (
        "the ordinary food's weight stands when it is picked",
        "quick",
        "custom",
        {"grams_per_each": 340},
        {"grams_per_each": 60},
        {**dict.fromkeys(OTHER_MACROS, "drop"), "grams_per_each": "drop"},
        (200, False, 60, None),
    ),
    # one macro is enough
    *[
        (
            f"a pick of only {macro} from a quick log gives the kept food its mark",
            "custom",
            "quick",
            {"grams_per_each": None},
            {"grams_per_each": None},
            {macro: "drop"},
            (250 if macro == "calories" else 200, True, None, None),
        )
        for macro in OTHER_MACROS
    ],
    *[
        (
            f"a pick of only {macro} from an ordinary food takes the quick log's mark away",
            "quick",
            "custom",
            {"grams_per_each": None},
            {"grams_per_each": None},
            {macro: "drop"},
            (200 if macro == "calories" else 250, False, None, None),
        )
        for macro in OTHER_MACROS
    ],
    # the other nutrients move no mark, whichever food is kept
    (
        "calories from the quick log and fiber from the kept food take the quick log's mark",
        "custom",
        "quick",
        {"grams_per_each": None, "fiber_g": 2},
        {"grams_per_each": None, "fiber_g": 5},
        {"calories": "drop"},
        (250, True, None, 2),
    ),
    (
        "fiber from the quick log and calories from the kept food leave the mark",
        "custom",
        "quick",
        {"grams_per_each": None, "fiber_g": 2},
        {"grams_per_each": None, "fiber_g": 5},
        {"fiber_g": "drop"},
        (200, False, None, 5),
    ),
]


@pytest.mark.parametrize(
    ("keep_kind", "drop_kind", "keep_over", "drop_over", "picks", "expected"),
    [case[1:] for case in PAIR_PICKS],
    ids=[case[0] for case in PAIR_PICKS],
)
async def test_a_pair_merge_moves_the_mark_with_the_four_macros_and_keeps_a_typed_weight(
    bare: RealDb,
    keep_kind: str,
    drop_kind: str,
    keep_over: dict[str, Any],
    drop_over: dict[str, Any],
    picks: dict[str, str],
    expected: Result,
) -> None:
    keep = await _make_of_kind("Brown rice", keep_kind, "1000000000001", **keep_over)
    drop = await _make_of_kind("Brown-rice", drop_kind, "1000000000002", **drop_over)
    named = {w: drop.id if who == "drop" else keep.id for w, who in picks.items()}
    merged = await _in(
        lambda s: service.merge_food_pair(s, HH, keep.id, drop.id, named)
    )
    for food in (merged, await _reread(keep.id)):
        assert (
            food.calories,
            food.quick_logged,
            food.grams_per_each,
            food.fiber_g,
        ) == expected


@pytest.mark.parametrize("key", ["fiber_g", "sugar_g", "alcohol_g", "caffeine_mg"])
@pytest.mark.parametrize(
    ("keep_kind", "drop_kind"), [("custom", "quick"), ("quick", "custom")]
)
async def test_a_pair_merge_picking_only_another_nutrient_changes_no_mark_whichever_food_is_kept(
    bare: RealDb, key: str, keep_kind: str, drop_kind: str
) -> None:
    keep = await _make_of_kind(
        "Brown rice", keep_kind, "1000000000001", calories=250, **{key: 2}
    )
    drop = await _make_of_kind("Brown-rice", drop_kind, "1000000000002", **{key: 5})
    merged = await _in(
        lambda s: service.merge_food_pair(s, HH, keep.id, drop.id, {key: drop.id})
    )
    assert (merged.calories, getattr(merged, key), merged.quick_logged) == (
        250,
        5,
        keep_kind == "quick",
    )
    # An ordinary food of 250 kcal per 100 g that takes a quick log's fiber still gives
    # 750 kcal for 300 g; a quick log that takes an ordinary food's still has no weight.
    read = service.effective_food(merged, {}).food
    grams = Factors(per_serving=read.quick_logged)
    scaled = nutrition_scale_amount(300, "g", grams)
    assert scaled == (None if keep_kind == "quick" else 300)
    if scaled is not None:
        assert merged.calories is not None
        assert merged.calories * scaled / 100 == 750


AGENT_WEIGHTS: list[tuple[str, str, str, dict[str, Any], dict[str, Any], Result]] = [
    (
        "a kept quick log with 340 g takes an ordinary food's numbers and keeps 340 g",
        "quick",
        "custom",
        {"grams_per_each": 340},
        {"grams_per_each": None},
        (200, False, 340, None),
    ),
    (
        "the other food's weight comes with its numbers when it has one",
        "quick",
        "custom",
        {"grams_per_each": 340},
        {"grams_per_each": 60},
        (200, False, 60, None),
    ),
    (
        "an ordinary food never takes a dropped quick log's numbers or weight",
        "custom",
        "quick",
        {"grams_per_each": None},
        {"grams_per_each": 340},
        (200, False, None, None),
    ),
    (
        "a kept food with no numbers takes none of a dropped quick log's, nor its weight",
        "none",
        "quick",
        {"grams_per_each": None},
        {"grams_per_each": 340},
        (None, False, None, None),
    ),
    (
        "a kept quick log keeps its numbers, mark and weight beside a food with no numbers",
        "quick",
        "none",
        {"grams_per_each": 340},
        {"grams_per_each": 60},
        (250, True, 340, None),
    ),
    (
        "a kept quick log with no weight is filled with the weight of a food whose numbers it does not take",
        "quick",
        "off",
        {"grams_per_each": None},
        {"grams_per_each": 60},
        (250, True, 60, None),
    ),
]


@pytest.mark.parametrize(
    ("keep_kind", "drop_kind", "keep_over", "drop_over", "expected"),
    [case[1:] for case in AGENT_WEIGHTS],
    ids=[case[0] for case in AGENT_WEIGHTS],
)
async def test_an_agent_s_merge_keeps_a_typed_weight_and_lets_no_food_take_a_quick_log_s(
    bare: RealDb,
    keep_kind: str,
    drop_kind: str,
    keep_over: dict[str, Any],
    drop_over: dict[str, Any],
    expected: Result,
) -> None:
    keep = await _make_of_kind("Brown rice", keep_kind, "1000000000001", **keep_over)
    drop = await _make_of_kind("Brown-rice", drop_kind, "1000000000002", **drop_over)
    merged = await _in(lambda s: service.merge_foods(s, HH, keep.id, drop.id))
    for food in (merged, await _reread(keep.id)):
        assert (
            food.calories,
            food.quick_logged,
            food.grams_per_each,
            food.fiber_g,
        ) == expected


@pytest.mark.parametrize("key", MACROS)
async def test_an_edit_of_any_of_the_four_macros_ends_a_quick_logs_mark(
    bare: RealDb, key: str
) -> None:
    food = await _make_of_kind("Brown rice", "quick")
    edited = await _in(
        lambda s: service.update_food(
            s, HH, food.id, service.FoodPatch(**{key: (getattr(food, key) or 0) + 1})
        )
    )
    assert edited.quick_logged is False
    assert (await _reread(food.id)).quick_logged is False


@pytest.mark.parametrize(
    "key", ["fiber_g", "sugar_g", "alcohol_g", "caffeine_mg", "grams_per_each"]
)
async def test_an_edit_of_only_fiber_sugar_alcohol_caffeine_or_the_weight_leaves_a_quick_logs_mark(
    bare: RealDb, key: str
) -> None:
    food = await _make_of_kind("Brown rice", "quick")
    edited = await _in(
        lambda s: service.update_food(
            s, HH, food.id, service.FoodPatch(**{key: (getattr(food, key) or 0) + 1})
        )
    )
    assert edited.quick_logged is True
    assert (await _reread(food.id)).quick_logged is True
    assert _cell(edited)[:5] == QUICK[:5]


# ---- the automatic merge's survivor


def test_an_ordinary_food_is_kept_over_a_quick_log_whatever_the_references_say() -> (
    None
):
    quick = new_food(HH, "food", "Brown rice", quick_logged=True, calories=250)
    ordinary = new_food(HH, "food", "Brown-rice", calories=250)
    refs = {quick.id: 9, ordinary.id: 0}
    planned = service.duplicate_merges([quick, ordinary], refs, {})
    assert [(m.keep_id, m.drop_id) for m in planned] == [(ordinary.id, quick.id)]
    assert [
        f.id for f in service.duplicate_survivor_order([quick, ordinary], refs)
    ] == [
        ordinary.id,
        quick.id,
    ]


def test_foods_alike_in_being_ordinary_or_quick_are_kept_by_references_then_age() -> (
    None
):
    older = replace(new_food(HH, "food", "Rice"), created_at="2026-01-01T00:00:00Z")
    newer = replace(new_food(HH, "food", "Rice 2"), created_at="2026-01-02T00:00:00Z")
    busy = replace(new_food(HH, "food", "Rice 3"), created_at="2026-01-03T00:00:00Z")
    order = service.duplicate_survivor_order([newer, busy, older], {busy.id: 2})
    assert [f.id for f in order] == [busy.id, older.id, newer.id]
    for kind in (False, True):
        group = [replace(f, quick_logged=kind) for f in (newer, busy, older)]
        again = service.duplicate_survivor_order(group, {busy.id: 2})
        assert [f.id for f in again] == [busy.id, older.id, newer.id]


# ---- undo and the foods that name the dropped one


async def test_a_merge_that_changes_the_numbers_is_undone_to_every_column_of_both_foods(
    held: RealDb,
) -> None:
    """A quick log takes the custom numbers of a bare food: its numbers, source,
    weight for one piece and mark, and the dropped food's, come back as they were.
    The stored Open Food Facts fallback the quick log held (a write of an older api
    left it beside typed numbers) is cleared once the merge commits, as typed numbers
    have none, and the undo does not bring it back."""
    held.execute("update public.household_members set agents_can_delete = true")
    held.execute(
        "update public.foods set calories = 250, protein_g = 12, carbs_g = 30, "
        "fat_g = 9, nutrition_source = 'manual', nutrition_basis = '100g', "
        "grams_per_each = 100, quick_logged = true where id = %s",
        (HELD_CREAM,),
    )
    held.execute(
        "update public.foods set calories = 200, protein_g = 10, carbs_g = 20, "
        "fat_g = 8, nutrition_source = 'manual', nutrition_basis = '100g', "
        "grams_per_each = 50 where id = %s",
        (HELD_BARE,),
    )
    rows = (
        "select to_jsonb(t) - 'updated_at' - 'fallback_off_code' - 'fallback_off' "
        "from public.foods t order by id"
    )
    before = held.rows(rows)
    merged = await call_tool(
        ME, "merge_foods", {"keep_id": HELD_CREAM, "drop_id": HELD_BARE}
    )
    assert merged.get("isError") is not True, text(merged)
    assert held.rows(
        "select calories, protein_g, carbs_g, fat_g, nutrition_source, "
        "grams_per_each, quick_logged, fallback_off_code from public.foods "
        "where id = %s",
        (HELD_CREAM,),
    ) == [(200, 10, 20, 8, "manual", 50, False, None)]
    action = str(
        held.scalar(
            "select id::text from public.agent_actions where tool = 'merge_foods'"
        )
    )
    undone = await undo_agent_action(HH, OWNER_ID, action)
    assert undone.status == "undone"
    assert held.rows(rows) == before
    assert held.rows(
        "select fallback_off_code, fallback_off from public.foods where id = %s",
        (HELD_CREAM,),
    ) == [(None, None)]


# ============================================================================
# Refreshing the fallback (real Postgres)
#
# ``refresh_fallback`` and the one read of the Open Food Facts copy it chooses from,
# on a real database.
#
# A plain food's fallback is a product filed under it (bought last first) or an Open
# Food Facts row: the food's own product while its numbers are still OFF's, else the
# row of its concept the rule picks. The loader never raises on another person's data, and the
# refresh runs in the caller's transaction, in a fixed number of queries, under the
# foods' row locks taken in id order.
# ============================================================================

CHEESE_CONCEPT = "en:cheese"
MILK_CONCEPT = "en:milk"
Row = tuple[str, Mapping[str, Any], str | None, int]


def off_doc(
    name: str = "Cheddar",
    *,
    grade: str | None = None,
    nova: int | None = None,
    per_100: Mapping[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """An OFF document with all four macros per 100 g unless a nutriment is
    overridden (``None`` removes it)."""
    nutriments: dict[str, Any] = {
        "energy-kcal_100g": 410,
        "proteins_100g": 25,
        "carbohydrates_100g": 1.3,
        "fat_100g": 33,
        **(per_100 or {}),
    }
    doc: dict[str, Any] = {
        "product_name": name,
        "nutriments": {k: v for k, v in nutriments.items() if v is not None},
        **extra,
    }
    if grade is not None:
        doc["nutriscore_grade"] = grade
    if nova is not None:
        doc["nova_group"] = nova
    return doc


def _company(rows: Sequence[Row]) -> list[Row]:
    """The rows that fill an ingredient up to the three a search needs (an ingredient
    with fewer than three rows reads none): for each ingredient the rows give fewer than
    three readable rows of, clones of its first row that a search can read, older than the rows
    and named "-" (no trigram, so no closer to any food than a row a test names), so
    every row a test names beats them on every tie. Nothing for an ingredient none of
    whose rows can be read."""
    named: dict[str, list[Row]] = {}
    for row in rows:
        if row[2] is not None:
            named.setdefault(row[2], []).append(row)
    out: list[Row] = []
    for index, (concept, group) in enumerate(sorted(named.items())):
        read = [
            r
            for r in group
            if service.off_fallback_numbers(
                food_source.off_fallback_row(r[1], r[0]) or {}
            )
            is not None
            and not service.off_obsolete(r[1])
        ]
        if not read or len(read) >= 3:
            continue
        for n in range(3 - len(read)):
            document = {**read[0][1], "product_name": "-"}
            document.pop("product_name_en", None)
            out.append(
                (f"99{index}{n:010d}", document, concept, min(r[3] for r in group) - 1)
            )
    return out


def copy(
    real: RealDb, rows: Sequence[Row], *, ready: bool = True, company: bool = True
) -> None:
    """Replace the Open Food Facts copy with these ``(code, document, concept,
    last_modified_t)`` rows, and the rows that fill each ingredient up to three
    (``_company``) unless ``company`` is off."""
    rows = [*rows, *(_company(rows) if company else [])]
    real.execute("truncate public.off_products, public.off_import_seen")
    for code, document, concept, modified in rows:
        real.execute(
            "insert into public.off_products (code, product, last_modified_t, concept) "
            "values (%s, %s::jsonb, %s, %s)",
            (code, json.dumps(document), modified, concept),
        )
    real.execute(
        "insert into public.off_sync_state (id, region, ready, row_count) "
        "values (1, 'us', %s, %s) on conflict (id) do update set ready = %s, "
        "row_count = excluded.row_count",
        (ready, len(rows), ready),
    )


def copy_alone(real: RealDb, rows: Sequence[Row], *, ready: bool = True) -> None:
    """``copy`` with exactly these rows: for the tests of the loader, which counts them."""
    copy(real, rows, ready=ready, company=False)


async def _make(
    name: str = "Cheese", kind: service.FoodKind = "food", **fields: Any
) -> service.Food:
    food = new_food(HH, kind, name, **fields)
    return await _in(lambda s: service.insert_food(s, food))


async def _refresh_fallback(*ids: str) -> None:
    await _in(lambda s: service.refresh_fallback(s, HH, ids))


def _concept(
    real: RealDb, food: service.Food, concept: str | None = CHEESE_CONCEPT
) -> None:
    real.execute(
        "update public.foods set concept = %s where id = %s", (concept, food.id)
    )


def _store_off(
    real: RealDb, food: service.Food, code: str, document: Mapping[str, Any]
) -> None:
    real.execute(
        "update public.foods set fallback_off_code = %s, fallback_off = %s::jsonb, "
        "fallback_product_id = null where id = %s",
        (code, json.dumps(document), food.id),
    )


def _store_product(real: RealDb, food: service.Food, product: service.Food) -> None:
    real.execute(
        "update public.foods set fallback_product_id = %s, fallback_off_code = null, "
        "fallback_off = null where id = %s",
        (product.id, food.id),
    )


def _stored(real: RealDb, food: service.Food) -> tuple[str | None, str | None, Any]:
    """The three fallback columns."""
    row = real.rows(
        "select fallback_product_id::text, fallback_off_code, fallback_off "
        "from public.foods where id = %s",
        (food.id,),
    )[0]
    return row[0], row[1], row[2]


def _touched(real: RealDb, food: service.Food) -> str:
    return str(
        real.scalar(
            "select updated_at::text from public.foods where id = %s", (food.id,)
        )
    )


async def _made_product(
    plain: service.Food, name: str = "Block", **over: Any
) -> service.Food:
    """A product of the plain food with all four macros unless said otherwise."""
    fields: dict[str, Any] = {
        "calories": 400,
        "protein_g": 20,
        "carbs_g": 2,
        "fat_g": 30,
        "nutrition_source": "manual",
        **over,
    }
    return await _make(name, generic_food_id=plain.id, **fields)


async def _loaded(
    codes: Sequence[str] = (), searches: Sequence[tuple[str, str, str]] = ()
) -> service.OffRows:
    return await _in(lambda s: service.load_off_rows(s, codes, searches))


FOOD_ID = "00000000-0000-4000-8000-0f0000000f01"


# ---- the loader


async def test_the_loader_reads_rows_by_off_s_own_code_and_a_concept_by_closest_name(
    bare: RealDb,
) -> None:
    copy_alone(
        bare,
        [
            ("0000000000001", off_doc("Brie"), CHEESE_CONCEPT, 10),
            ("0000000000002", off_doc("Cheddar cheese"), CHEESE_CONCEPT, 10),
            ("0000000000003", off_doc("Cheddar"), CHEESE_CONCEPT, 10),
            ("0000000000004", off_doc("Cheddar cheese"), MILK_CONCEPT, 10),
            ("0000000000005", off_doc("Cheddar cheese"), None, 10),
        ],
    )
    loaded = await _loaded(
        ["0000000000004", "0000000000009"],
        [(FOOD_ID, CHEESE_CONCEPT, "Cheddar cheese")],
    )
    assert list(loaded.by_code) == ["0000000000004"]
    assert loaded.by_code["0000000000004"].concept == MILK_CONCEPT
    assert [r.code for r in loaded.found[FOOD_ID]] == [
        "0000000000002",
        "0000000000003",
        "0000000000001",
    ]
    assert [round(r.similarity, 2) for r in loaded.found[FOOD_ID]] == [1.0, 0.67, 0.0]


async def test_the_loader_gives_the_rows_of_equal_name_newest_first_then_by_code(
    bare: RealDb,
) -> None:
    copy_alone(
        bare,
        [
            ("0000000000003", off_doc("Cheddar"), CHEESE_CONCEPT, 50),
            ("0000000000002", off_doc("Cheddar"), CHEESE_CONCEPT, 90),
            ("0000000000001", off_doc("Cheddar"), CHEESE_CONCEPT, 50),
        ],
    )
    loaded = await _loaded([], [(FOOD_ID, CHEESE_CONCEPT, "Cheddar")])
    assert [r.code for r in loaded.found[FOOD_ID]] == [
        "0000000000002",
        "0000000000001",
        "0000000000003",
    ]


async def test_the_loader_searches_each_food_in_its_own_concept(bare: RealDb) -> None:
    other = "00000000-0000-4000-8000-0f0000000f02"
    copy_alone(
        bare,
        [
            ("0000000000001", off_doc("Cheddar"), CHEESE_CONCEPT, 1),
            ("0000000000002", off_doc("Whole milk"), MILK_CONCEPT, 1),
        ],
    )
    loaded = await _loaded(
        [], [(FOOD_ID, CHEESE_CONCEPT, "Cheddar"), (other, MILK_CONCEPT, "Milk")]
    )
    assert {k: [r.code for r in v] for k, v in loaded.found.items()} == {
        FOOD_ID: ["0000000000001"],
        other: ["0000000000002"],
    }


async def test_the_loader_reads_as_the_app_role_which_cannot_read_the_sync_state(
    bare: RealDb,
) -> None:
    """A person's request runs as ``foodable_app``: it reads ``off_products`` (a select
    policy) and sees no row of ``off_sync_state`` (none), so the loader cannot wait for
    a ready copy and reads whatever state it is in."""
    for ready in (True, False):
        copy_alone(
            bare,
            [("0000000000001", off_doc("Cheddar"), CHEESE_CONCEPT, 1)],
            ready=ready,
        )
        async with run(ME) as tx:
            assert await tx.rows("select ready from public.off_sync_state") == []
        loaded = await _loaded(
            ["0000000000001"], [(FOOD_ID, CHEESE_CONCEPT, "Cheddar")]
        )
        assert list(loaded.by_code) == ["0000000000001"]
        assert [r.code for r in loaded.found[FOOD_ID]] == ["0000000000001"]


@pytest.mark.parametrize("read", ["by code", "by concept"])
async def test_the_loader_leaves_out_a_row_whose_document_cannot_be_read_and_keeps_the_rest(
    bare: RealDb, read: str
) -> None:
    """A number of more than 4,300 digits is a number Postgres stores and the driver
    cannot turn into a Python number: it fails the one row, not the read or the
    transaction the caller's write is in."""
    copy_alone(
        bare,
        [
            ("0000000000001", off_doc("Cheddar"), CHEESE_CONCEPT, 1),
            ("0000000000002", off_doc("Cheddar"), CHEESE_CONCEPT, 1),
            ("0000000000003", off_doc("Cheddar"), CHEESE_CONCEPT, 1),
        ],
    )
    bare.execute(
        "update public.off_products set product = jsonb_set(product, '{quantity}', "
        "repeat('9', 4400)::jsonb) where code = '0000000000002'"
    )
    codes = ["0000000000001", "0000000000002", "0000000000003"]
    searches = [(FOOD_ID, CHEESE_CONCEPT, "Cheddar")]
    async with run(ME) as tx:
        loaded = await service.load_off_rows(
            FoodsStore(tx), codes if read == "by code" else [], searches
        )
        # the caller's transaction is still usable
        assert await tx.rows("select 1 as one") == [{"one": 1}]
    wanted = ["0000000000001", "0000000000003"]
    if read == "by code":
        assert sorted(loaded.by_code) == wanted
    else:
        assert sorted(r.code for r in loaded.found[FOOD_ID]) == wanted


async def test_the_loader_sends_no_statement_for_no_codes_and_no_searches(
    bare: RealDb,
) -> None:
    copy_alone(bare, [("0000000000001", off_doc("Cheddar"), CHEESE_CONCEPT, 1)])
    async with run(ME) as tx:
        with _Counted(tx) as counted:
            loaded = await service.load_off_rows(FoodsStore(tx), [], [])
    assert (loaded.by_code, loaded.found, counted.statements) == ({}, {}, [])


async def test_the_loader_gives_at_most_two_hundred_rows_of_a_concept_the_closest_first(
    bare: RealDb,
) -> None:
    copy_alone(bare, [("0000000000001", off_doc("Cheddar"), CHEESE_CONCEPT, 1)])
    bare.execute(
        "insert into public.off_products (code, product, last_modified_t, concept) "
        "select lpad(n::text, 13, '0'), jsonb_build_object('product_name', "
        "'Cheddar block ' || n, 'nutriments', jsonb_build_object("
        "'energy-kcal_100g', 400, 'proteins_100g', 20, 'carbohydrates_100g', 1, "
        "'fat_100g', 30)), n, 'en:cheese' from generate_series(2, 250) as n"
    )
    loaded = await _loaded([], [(FOOD_ID, CHEESE_CONCEPT, "Cheddar")])
    codes = [r.code for r in loaded.found[FOOD_ID]]
    assert len(codes) == 200
    assert codes[0] == "0000000000001"


# A number Postgres keeps whole and Python reads as infinity (JSON has no word for it,
# so ``json.dumps`` writes ``Infinity`` and a ``::jsonb`` write refuses it).
HUGE = "('1' || repeat('0', 400) || '.5')::jsonb"
# Where another person's OFF document can hold one, as a ``jsonb_set`` path: in a field
# nothing reads, nested deeper, in a list, in a nutrient nobody needs and in a serving
# size. In each the row still qualifies as a lookup reads it.
HUGE_PLACES = {
    "an unread field": "{quantity}",
    "a nested object": "{extra,deep}",
    "a list": "{tags,1}",
    "a nutrient nobody needs": "{nutriments,fiber_100g}",
    "a serving size": "{serving_quantity}",
}


def _holding_huge(name: str) -> dict[str, Any]:
    return off_doc(name, extra={"deep": 1}, tags=["a", "b"])


def _bury_in_copy(real: RealDb, code: str, path: str) -> None:
    real.execute(
        "update public.off_products set product = jsonb_set(product, %s::text[], "  # noqa: S608 - fixed text
        + HUGE
        + ") where code = %s",
        (path, code),
    )


@pytest.mark.parametrize("path", list(HUGE_PLACES.values()), ids=list(HUGE_PLACES))
@pytest.mark.parametrize("entry", ["by its own code", "by its concept"])
async def test_a_row_that_reads_as_infinity_is_no_row_and_one_bad_row_fails_no_refresh(
    bare: RealDb, entry: str, path: str
) -> None:
    """The row of the concept that would be picked (the food's own product, or the
    closest name) holds a number Python reads as infinity. It cannot be written back as it was read, so it
    is no row: the refresh stores the next one, and fails nothing."""
    copy(
        bare,
        [
            ("1000000000001", _holding_huge("Cheddar"), CHEESE_CONCEPT, 1),
            ("1000000000002", off_doc("Cheddar block"), CHEESE_CONCEPT, 1),
            ("1000000000003", off_doc("Cheddar slice"), CHEESE_CONCEPT, 1),
            ("1000000000004", off_doc("Cheddar wedge"), CHEESE_CONCEPT, 1),
        ],
    )
    _bury_in_copy(bare, "1000000000001", path)
    own: dict[str, Any] = {
        "nutrition_source": "openfoodfacts",
        "off_source_id": "1000000000001",
    }
    food = await _make("Cheddar", **(own if entry == "by its own code" else {}))
    _concept(bare, food)
    await _refresh_fallback(food.id)
    product_id, code, document = _stored(bare, food)
    assert (product_id, code) == (None, "1000000000002")
    assert document == off_doc("Cheddar block")


@pytest.mark.parametrize("path", list(HUGE_PLACES.values()), ids=list(HUGE_PLACES))
async def test_a_stored_pick_whose_document_reads_as_infinity_is_no_pick_and_fails_no_read(
    bare: RealDb, path: str
) -> None:
    """The document a food stores as its pick holds one. It reads as no document: the
    food shows the numbers of its own columns, every read of the catalog works, and the
    next refresh stores a pick from the copy in its place."""
    copy(
        bare,
        [
            ("1000000000001", _holding_huge("Cheddar"), CHEESE_CONCEPT, 1),
            ("1000000000002", off_doc("Cheddar block"), CHEESE_CONCEPT, 1),
        ],
    )
    food = await _make("Cheddar", calories=100)
    _concept(bare, food)
    _store_off(bare, food, "1000000000001", _holding_huge("Cheddar"))
    bare.execute(
        "update public.foods set fallback_off = jsonb_set(fallback_off, %s::text[], "  # noqa: S608 - fixed text
        + HUGE
        + ") where id = %s",
        (path, food.id),
    )
    listed = await _in(lambda s: service.list_foods(s, HH))
    read = next(f for f in listed if f.id == food.id)
    assert (read.fallback_off, read.fallback_document) == (None, None)
    effective = await _in(lambda s: service.effective_foods_by_ids(s, HH, [food.id]))
    assert (effective[food.id].source, effective[food.id].food.calories) == (
        "own",
        100,
    )
    payload = await _in(lambda s: service.food_payload_of(s, HH, read))
    assert payload["calories"] == 100
    await _refresh_fallback(food.id)
    assert _stored(bare, food) == (None, "1000000000001", _holding_huge("Cheddar"))


@pytest.mark.parametrize(
    ("document", "writes"),
    [
        ({"a": 1, "b": [1.5, {"c": "text"}], "d": None, "e": True}, True),
        ({"a": 10**400}, True),
        ({"a": float("inf")}, False),
        ({"a": float("-inf")}, False),
        ({"a": float("nan")}, False),
        ({"a": [1, {"b": [float("inf")]}]}, False),
        ({"a": {"b": {"c": 1e308}}}, True),
        ({"a\x00": 1}, False),
        ({"a": "text\x00"}, False),
        ({"a": "\ud800"}, False),
        ({"\udfff": 1}, False),
        ({"a": "caf\u00e9 \U0001f9c0"}, True),
    ],
)
async def test_a_document_is_a_row_only_if_postgres_takes_it_back_as_it_was_read(
    bare: RealDb, document: dict[str, Any], writes: bool
) -> None:
    """The one rule behind the rows above: a document Python holds can be written to a
    ``jsonb`` column as it is, or it is no row. The answer is Postgres's own."""
    assert service.writable_document(document) is writes
    try:
        json.dumps(document).encode("utf-8")
        accepted = bare.scalar("select %s::jsonb is not null", (json.dumps(document),))
    except psycopg.Error, UnicodeEncodeError:
        accepted = False
    assert bool(accepted) is writes


# A per-100 macro as another person's document may hold it. ``True`` is a document a
# lookup reads as all four macros; the search never drops one of those, and never
# raises on the rest.
MACRO_VALUES: list[tuple[str, Any, bool]] = [
    ("a number", 12, True),
    ("a decimal", 12.5, True),
    ("zero", 0, True),
    ("a number as text", "12", True),
    ("a number with a unit", "12 g", True),
    ("text with a sign", "+12", True),
    ("text starting with a point", ".5", True),
    ("text ending in a point", "5.", True),
    ("text after a no-break space", "\u00a012", True),
    ("text after an ideographic space", "\u300012", True),
    ("a negative number", -3, False),
    ("a negative as text", "-3", False),
    ("empty text", "", False),
    ("text with no number", "n/a", False),
    ("null", None, False),
    ("true", True, False),
    ("a list", [12], False),
    ("an object", {"value": 12}, False),
    ("text too big for a float", "1e999", False),
    ("a huge integer", 10**400, False),
    ("an infinity as text", "Infinity", False),
    ("not a number as text", "NaN", False),
]


# What the search keeps without the reader being able to use it: a text with an
# exponent, which it does not evaluate (the reader makes infinity of this one). A
# document the reader cannot read at all (a number too big for a float) is left out
# by the loader.
SEARCH_KEEPS_UNREADABLE = {"text too big for a float"}


async def test_the_loader_never_raises_on_another_person_s_numbers_nor_drops_a_readable_row(
    bare: RealDb,
) -> None:
    rows: list[Row] = []
    readable: set[str] = set()
    kept: set[str] = set()
    for n, (label, value, usable) in enumerate(MACRO_VALUES, start=1):
        code = f"{n:013d}"
        document = off_doc("Cheddar")
        document["nutriments"]["fat_100g"] = value
        rows.append((code, document, CHEESE_CONCEPT, n))
        if usable:
            readable.add(code)
        if usable or label in SEARCH_KEEPS_UNREADABLE:
            kept.add(code)
    copy_alone(bare, rows)
    loaded = await _loaded([], [(FOOD_ID, CHEESE_CONCEPT, "Cheddar")])
    found = loaded.found.get(FOOD_ID, [])
    # the search drops what can never be read and keeps what the reader accepts ...
    assert {r.code for r in found} == kept
    # ... and the reader decides the rest
    assert {r.code for r in found if service.off_row_qualifies(r)} == readable


def aggregated_doc(name: str = "Cheddar", **over: Any) -> dict[str, Any]:
    """An OFF document whose four macros are only in ``nutrition.aggregated_set``, as
    the copy keeps newer products (no flat ``nutriments`` at all)."""
    values: dict[str, Any] = {
        "energy-kcal": 410,
        "proteins": 25,
        "carbohydrates": 1.3,
        "fat": 33,
    }
    values.update(over)
    return {
        "product_name": name,
        "nutrition": {
            "aggregated_set": {
                "per": "100g",
                "nutrients": {
                    key: {"value": value, "unit": "g"}
                    for key, value in values.items()
                    if value is not None
                },
            }
        },
    }


async def test_a_row_with_its_four_macros_only_in_the_aggregated_set_is_found_and_picked(
    bare: RealDb,
) -> None:
    """The reader rebuilds a product's nutriments from the aggregated set, so the
    concept search must let such a row through, and a refresh must store it."""
    copy_alone(
        bare,
        [
            ("1000000000001", aggregated_doc("Cheddar"), CHEESE_CONCEPT, 1),
            ("1000000000002", off_doc("Cheddar block"), CHEESE_CONCEPT, 1),
            ("1000000000003", off_doc("Cheddar slice"), CHEESE_CONCEPT, 1),
        ],
    )
    food = await _make("Cheddar")
    _concept(bare, food)
    loaded = await _loaded([], [(FOOD_ID, CHEESE_CONCEPT, "Cheddar")])
    assert [r.code for r in loaded.found[FOOD_ID]] == [
        "1000000000001",
        "1000000000002",
        "1000000000003",
    ]
    assert all(service.off_row_qualifies(r) for r in loaded.found[FOOD_ID])
    await _refresh_fallback(food.id)
    assert _stored(bare, food) == (None, "1000000000001", aggregated_doc("Cheddar"))


# A value a document may hold where a per-100 macro goes: numbers (including the ones a
# rounding to one decimal makes zero or leaves negative, and the ones near what a
# double holds), texts as ``parseFloat`` reads them, and what is no number at all.
GENERATED_NUMBERS: list[Any] = [
    0, 1, 12, 12.5, 400, 0.04, -0.0, -0.01, -0.04, -0.05, -0.0501, -0.06, -3,
    1e300, 1e307, 1.79e307, 1.799e307, 1.7e308, 10**400,
]  # fmt: skip
GENERATED_TEXTS: list[str] = [
    "12", " 12 g", "+12", ".5", "5.", "\u00a012", "\u300012", "00012", "0", "-3",
    "-0", "-0.04", "-.04", "-0.05", "-0.0501", "-4e-2", "-5e-2", "-6e-2", "1e3",
    "1e999", "5e307", "Infinity", "-Infinity", "NaN", "", " ", "n/a", "0x10", "12e",
    "1,5", "e5", "+", ".", "-.", "1" + "0" * 307, "1" + "0" * 308, "9" * 400,
    "0" * 400, "-" + "0" * 400, "-" + "9" * 400, "-0." + "0" * 1200 + "1",
]  # fmt: skip
GENERATED_JUNK: list[Any] = [None, True, False, [12], [], {"value": 12}, {}, [[1]]]
GENERATED_OBSOLETE: list[Any] = [
    True, 1, "on", "ON", "1", "true", "True", False, 0, "0", "", "no", 1.0, 2, None,
    [True],
]  # fmt: skip
NOT_A_MAPPING: list[Any] = [[], "text", 5, None, ["x"]]
NOT_A_NUTRITION: list[Any] = [[], "text", 5, None, {}]
NOT_A_SET: list[Any] = [[], "text", 5, None, True, [1]]
NOT_A_BLOCK: list[Any] = [5, "text", [1], None, [{"value": 5}]]
NOT_NUTRIENTS: list[Any] = [[], "text", 5, None, [{"energy-kcal": 1}]]
NOT_A_PRODUCT: list[Any] = [[], "text", 5, None, True, [{"a": 1}]]
SERVING_QUANTITIES: list[Any] = [30, "30", 0, -1, None, "x"]
SERVING_UNITS: list[Any] = ["g", "ml", "G", None, 5, ["g"], {"u": 1}, ""]
SERVING_SIZES: list[Any] = ["30 g", "", None, 5]
GENERATED_PER: list[Any] = [
    "100g", "100ml", "serving", "", None, " 100G ", 5, ["100g"], {"x": 1}
]  # fmt: skip
MACRO_IDS = [
    ("energy-kcal", "energy-kcal_100g"),
    ("proteins", "proteins_100g"),
    ("carbohydrates", "carbohydrates_100g"),
    ("fat", "fat_100g"),
]
ABSENT = object()


def _generated_value(rng: random.Random) -> Any:
    roll = rng.random()
    if roll < 0.1:
        return ABSENT
    if roll < 0.55:
        return rng.choice(GENERATED_NUMBERS)
    if roll < 0.9:
        return rng.choice(GENERATED_TEXTS)
    return rng.choice(GENERATED_JUNK)


def _generated_good_value(rng: random.Random) -> Any:
    return rng.choice([400, 25, 1.3, 33, 12.5, "12", " 7 g", 0, "0.5"])


def _generated_document(rng: random.Random) -> Any:
    """One document of a few thousand: a flat one, one with an aggregated set, or one
    that is neither a product nor a mapping. Each part is right, or wrong in a way a
    document of another person's might be."""
    shape = rng.random()
    if shape < 0.03:
        return rng.choice(NOT_A_PRODUCT)
    values = {nutrient: _generated_value(rng) for nutrient, _ in MACRO_IDS}
    if rng.random() < 0.4:  # most documents that are wanted have good numbers
        values = {nutrient: _generated_good_value(rng) for nutrient, _ in MACRO_IDS}
    document: dict[str, Any] = {"product_name": "Cheddar"}
    flat: Any = {
        flat_key: values[nutrient]
        for nutrient, flat_key in MACRO_IDS
        if values[nutrient] is not ABSENT
    }
    if shape < 0.55:  # flat nutriments, with a wrong nutrition beside them or none
        if rng.random() < 0.08:
            flat = rng.choice(NOT_A_MAPPING)
        document["nutriments"] = flat
        roll = rng.random()
        if roll < 0.15:
            document["nutrition"] = rng.choice(NOT_A_NUTRITION)
        elif roll < 0.3:
            document["nutrition"] = {"aggregated_set": rng.choice(NOT_A_SET)}
        elif roll < 0.4:
            document["nutrition"] = {"other": 1}
    else:  # an aggregated set: the flat nutriments, if any, are never read
        nutrients: Any = {}
        for nutrient, _ in MACRO_IDS:
            value = values[nutrient]
            if value is ABSENT:
                continue
            block: Any = {"value": value, "unit": rng.choice(["g", "kcal", "mg", None])}
            if rng.random() < 0.06:
                block = rng.choice(NOT_A_BLOCK)
            nutrients[nutrient] = block
        nutrients["saturated-fat"] = {"value": 3, "unit": "g"}
        if rng.random() < 0.08:
            nutrients = rng.choice(NOT_NUTRIENTS)
        aggregated: Any = {"per": rng.choice(GENERATED_PER)}
        if rng.random() < 0.97:
            aggregated["nutrients"] = nutrients
        document["nutrition"] = {"aggregated_set": aggregated}
        if rng.random() < 0.5:  # a full flat set, which the aggregated one replaces
            document["nutriments"] = {k: 400 for _, k in MACRO_IDS}
        if rng.random() < 0.5:
            document["serving_quantity"] = rng.choice(SERVING_QUANTITIES)
            document["serving_quantity_unit"] = rng.choice(SERVING_UNITS)
            document["serving_size"] = rng.choice(SERVING_SIZES)
    if rng.random() < 0.12:
        document["obsolete"] = rng.choice(GENERATED_OBSOLETE)
    return document


def _mapping(value: object) -> dict[str, Any]:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _loose_value(document: object, macro: tuple[str, str]) -> bool:
    """Whether the document holds, where the reader looks for this macro, text the
    search does not evaluate (an exponent) or a number too big to hold ten times."""
    nutrition = _mapping(_mapping(document).get("nutrition"))
    if isinstance(nutrition.get("aggregated_set"), dict):
        aggregated = _mapping(nutrition.get("aggregated_set"))
        block = _mapping(_mapping(aggregated.get("nutrients")).get(macro[0]))
        value = block.get("value")
    else:
        value = _mapping(_mapping(document).get("nutriments")).get(macro[1])
    if isinstance(value, str):
        return any(c in value for c in "eE")
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and abs(value) >= 1e307
    )


async def test_the_search_lets_through_every_row_a_lookup_qualifies_and_drops_what_it_clearly_cannot(
    bare: RealDb,
) -> None:
    """Over a few thousand generated documents of both shapes, junk included, the
    search never raises and drops no row the reader accepts. What it lets through
    beyond those is printed, and is only a text the search does not evaluate or a
    number at the edge of a double: no filter that loose fills the 200 places with
    rows that are none."""
    rng = random.Random(20261223)  # noqa: S311 - a repeatable corpus, not a secret
    documents = [_generated_document(rng) for _ in range(4000)]
    codes = [f"{n:013d}" for n in range(1, len(documents) + 1)]
    copy_alone(bare, [])
    bare.execute(
        "insert into public.off_products (code, product, last_modified_t, concept) "
        "select t.c, t.d::jsonb, 1, %s from unnest(%s::text[], %s::text[]) "
        "as t(c, d)",
        (CHEESE_CONCEPT, codes, [json.dumps(d) for d in documents]),
    )
    searches = [(FOOD_ID, CHEESE_CONCEPT, "Cheddar")]
    async with run(ME) as tx:
        sent = await FoodsStore(tx).off_concept_rows(searches, limit=100_000)
    through = {str(r["code"]) for r in sent}
    everything = await _loaded(codes, [])
    accepted = {
        code
        for code, row in everything.by_code.items()
        if service.off_row_qualifies(row)
    }
    dropped = sorted(accepted - through)
    assert dropped == [], [documents[int(c) - 1] for c in dropped[:5]]
    extra = sorted(through - accepted)
    loose = [
        c
        for c in extra
        if any(_loose_value(documents[int(c) - 1], m) for m in MACRO_IDS)
    ]
    print(
        f"\nsearch proof: {len(documents)} documents, the reader accepts "
        f"{len(accepted)}, the search lets through {len(through)}: {len(extra)} "
        f"extra ({len(loose)} of a text with an exponent or a number past a double)"
    )
    assert len(accepted) > 400
    assert len(extra) == len(loose), [
        documents[int(c) - 1] for c in sorted(set(extra) - set(loose))[:5]
    ]


@pytest.mark.parametrize(
    "key", ["energy-kcal_100g", "proteins_100g", "carbohydrates_100g"]
)
async def test_each_of_the_four_macros_is_needed_per_100(
    bare: RealDb, key: str
) -> None:
    whole = off_doc("Cheddar")
    missing = off_doc("Cheddar", per_100={key: None})
    serving = off_doc(
        "Cheddar", per_100={key: None, key.replace("_100g", "_serving"): 5}
    )
    copy_alone(
        bare,
        [
            ("0000000000001", whole, CHEESE_CONCEPT, 1),
            ("0000000000002", missing, CHEESE_CONCEPT, 1),
            ("0000000000003", serving, CHEESE_CONCEPT, 1),
        ],
    )
    loaded = await _loaded([], [(FOOD_ID, CHEESE_CONCEPT, "Cheddar")])
    assert [r.code for r in loaded.found[FOOD_ID]] == ["0000000000001"]


OBSOLETE: list[tuple[Any, bool]] = [
    (True, True),
    (1, True),
    ("on", True),
    ("ON", True),
    ("1", True),
    ("true", True),
    ("True", True),
    (False, False),
    (0, False),
    ("0", False),
    ("", False),
    ("no", False),
    (1.0, False),
    (2, False),
    (None, False),
    ([True], False),
]


async def test_the_search_and_the_reader_leave_out_the_same_obsolete_products(
    bare: RealDb,
) -> None:
    rows: list[Row] = []
    kept: set[str] = set()
    for n, (marker, obsolete) in enumerate(OBSOLETE, start=1):
        code = f"{n:013d}"
        rows.append((code, off_doc("Cheddar", obsolete=marker), CHEESE_CONCEPT, n))
        if not obsolete:
            kept.add(code)
    copy_alone(bare, rows)
    loaded = await _loaded([], [(FOOD_ID, CHEESE_CONCEPT, "Cheddar")])
    found = loaded.found[FOOD_ID]
    # the search keeps exactly the rows the reader keeps, so nothing is dropped twice
    assert {r.code for r in found} == kept
    assert {r.code for r in found if service.off_row_qualifies(r)} == kept


# ---- a refresh


async def test_a_refresh_stores_the_row_of_the_concept_with_the_closest_name_and_writes_no_updated_at(
    bare: RealDb,
) -> None:
    # "Cheddar" matches the food's name best (a/4: 62 under Balanced); the longer name
    # matches less though it scores 69 (c/1), and the name decides before the score does.
    copy(
        bare,
        [
            ("0000000000001", off_doc("Cheddar", grade="a", nova=4), CHEESE_CONCEPT, 1),
            (
                "0000000000002",
                off_doc("Cheddar cheese block", grade="c", nova=1),
                CHEESE_CONCEPT,
                1,
            ),
            (
                "0000000000003",
                off_doc("Cheddar cheese block", grade="e", nova=4),
                MILK_CONCEPT,
                1,
            ),
        ],
    )
    food = await _make("Cheddar")
    _concept(bare, food)
    before = _touched(bare, food)
    await _refresh_fallback(food.id)
    product_id, code, document = _stored(bare, food)
    assert (product_id, code) == (None, "0000000000001")
    assert document == off_doc("Cheddar", grade="a", nova=4)
    assert _touched(bare, food) == before
    # a second refresh finds nothing to change
    await _refresh_fallback(food.id)
    assert _stored(bare, food) == (None, "0000000000001", document)
    assert _touched(bare, food) == before


@pytest.mark.parametrize(
    ("preset", "code"),
    [
        (None, "0000000000002"),
        ("balanced", "0000000000002"),
        ("health_first", "0000000000001"),
        ("less_processed", "0000000000002"),
    ],
)
async def test_a_refresh_follows_the_household_s_score_default(
    bare: RealDb, preset: str | None, code: str
) -> None:
    # a/4 scores 62 under Balanced, 80 under Health first and 29 under Less processed;
    # c/1 scores 69, 60 and 86
    copy(
        bare,
        [
            ("0000000000001", off_doc("Cheddar", grade="a", nova=4), CHEESE_CONCEPT, 1),
            ("0000000000002", off_doc("Cheddar", grade="c", nova=1), CHEESE_CONCEPT, 1),
        ],
    )
    food = await _make("Cheddar")
    _concept(bare, food)
    if preset is not None:
        bare.execute(
            "update public.households set household_preferences = "
            "jsonb_build_object('score.default', jsonb_build_object('preset', %s::text)) "
            "where id = %s",
            (preset, HH),
        )
    await _refresh_fallback(food.id)
    assert _stored(bare, food)[1] == code


async def test_a_product_with_numbers_replaces_a_stored_off_pick_and_the_other_way_round(
    bare: RealDb,
) -> None:
    copy(
        bare,
        [("0000000000002", off_doc("Cheddar", grade="c", nova=1), CHEESE_CONCEPT, 1)],
    )
    food = await _make("Cheddar")
    _concept(bare, food)
    _store_off(bare, food, "0000000000009", off_doc("Old"))
    product = await _made_product(food)
    await _refresh_fallback(food.id)
    assert _stored(bare, food) == (product.id, None, None)
    # the product loses its numbers: the concept's row takes its place
    bare.execute(
        "update public.foods set protein_g = null where id = %s", (product.id,)
    )
    await _refresh_fallback(food.id)
    product_id, code, document = _stored(bare, food)
    assert (product_id, code) == (None, "0000000000002")
    assert document == off_doc("Cheddar", grade="c", nova=1)


async def test_the_product_bought_last_is_the_fallback_and_one_never_bought_comes_after(
    bare: RealDb,
) -> None:
    food = await _make("Cheddar")
    older = await _made_product(food, "Older")
    newer = await _made_product(food, "Newer")
    for product, created in ((older, "2026-11-01"), (newer, "2026-12-01")):
        bare.execute(
            "update public.foods set created_at = %s where id = %s",
            (created + "T00:00:00Z", product.id),
        )
    await _refresh_fallback(food.id)
    assert _stored(bare, food) == (newer.id, None, None)
    bare.execute(
        "insert into public.stock_movements (household_id, food_id, delta, unit, "
        "reason, created_at) values (%s, %s, 1, 'each', 'purchase', '2026-12-10T00:00:00Z')",
        (HH, older.id),
    )
    await _refresh_fallback(food.id)
    assert _stored(bare, food) == (older.id, None, None)


async def test_custom_numbers_clear_all_three_columns(bare: RealDb) -> None:
    copy(bare, [("0000000000002", off_doc("Cheddar"), CHEESE_CONCEPT, 1)])
    food = await _make(
        "Cheddar",
        calories=300,
        protein_g=20,
        carbs_g=2,
        fat_g=20,
        nutrition_source="manual",
    )
    _concept(bare, food)
    _store_off(bare, food, "0000000000002", off_doc("Cheddar"))
    await _refresh_fallback(food.id)
    assert _stored(bare, food) == (None, None, None)
    product = await _made_product(food)
    _store_product(bare, food, product)
    await _refresh_fallback(food.id)
    assert _stored(bare, food) == (None, None, None)


async def test_a_stored_off_pick_stays_with_its_last_numbers_when_nothing_replaces_it(
    bare: RealDb,
) -> None:
    food = await _make("Cheddar")
    _concept(bare, food)
    kept = off_doc("Old cheddar", grade="b", nova=2)
    _store_off(bare, food, "0000000000009", kept)
    obsolete = off_doc("Cheddar", obsolete=True)
    short = off_doc("Cheddar", per_100={"fat_100g": None})
    for rows in [
        [],
        [("0000000000001", off_doc("Cheddar"), None, 1)],
        [
            ("0000000000001", obsolete, CHEESE_CONCEPT, 1),
            ("0000000000002", short, CHEESE_CONCEPT, 1),
        ],
    ]:
        copy(bare, rows)
        await _refresh_fallback(food.id)
        assert _stored(bare, food) == (None, "0000000000009", kept)


async def test_a_stored_pick_is_kept_while_its_row_qualifies_in_the_same_concept(
    bare: RealDb,
) -> None:
    kept = off_doc("Cheddar", grade="c", nova=3)
    copy(
        bare,
        [
            ("0000000000001", kept, CHEESE_CONCEPT, 1),
            ("0000000000002", off_doc("Cheddar", grade="a", nova=1), CHEESE_CONCEPT, 1),
        ],
    )
    food = await _make("Cheddar")
    _concept(bare, food)
    _store_off(bare, food, "0000000000001", kept)
    await _refresh_fallback(food.id)
    assert _stored(bare, food) == (None, "0000000000001", kept)
    # its row stopped qualifying (obsolete now): another row of the concept replaces it
    copy(
        bare,
        [
            ("0000000000001", {**kept, "obsolete": True}, CHEESE_CONCEPT, 1),
            ("0000000000002", off_doc("Cheddar", grade="a", nova=1), CHEESE_CONCEPT, 1),
        ],
    )
    await _refresh_fallback(food.id)
    assert _stored(bare, food)[1] == "0000000000002"


async def test_a_pick_of_another_concept_is_replaced_when_the_foods_concept_changes(
    bare: RealDb,
) -> None:
    copy(
        bare,
        [
            ("0000000000001", off_doc("Milk"), MILK_CONCEPT, 1),
            ("0000000000002", off_doc("Cheddar"), CHEESE_CONCEPT, 1),
        ],
    )
    food = await _make("Cheddar")
    _concept(bare, food, MILK_CONCEPT)
    _store_off(bare, food, "0000000000001", off_doc("Milk"))
    await _refresh_fallback(food.id)
    assert _stored(bare, food)[1] == "0000000000001"
    _concept(bare, food, CHEESE_CONCEPT)
    await _refresh_fallback(food.id)
    assert _stored(bare, food)[1] == "0000000000002"


async def test_a_food_scanned_as_twelve_digits_reads_the_row_off_stores_under_thirteen(
    bare: RealDb,
) -> None:
    copy(bare, [("0012345678905", off_doc("Cola", grade="e", nova=4), None, 1)])
    food = await _make(
        "Cola",
        calories=42,
        protein_g=0,
        carbs_g=10.6,
        fat_g=0,
        nutrition_source="openfoodfacts",
        off_source_id="012345678905",
        nutrition_basis="100g",
    )
    await _refresh_fallback(food.id)
    assert _stored(bare, food) == (
        None,
        "0012345678905",
        off_doc("Cola", grade="e", nova=4),
    )


async def test_a_food_whose_own_row_never_qualified_and_has_four_macros_holds_no_fallback(
    bare: RealDb,
) -> None:
    # the own row has no carbs per 100, so it never qualified; the food has four macros
    # of its own, so it does not look for a row of its concept either
    copy(
        bare,
        [
            (
                "0012345678905",
                off_doc("Cola", per_100={"carbohydrates_100g": None}),
                None,
                1,
            ),
            ("0000000000003", off_doc("Cola"), CHEESE_CONCEPT, 1),
        ],
    )
    food = await _make(
        "Cola",
        calories=42,
        protein_g=0,
        carbs_g=10.6,
        fat_g=0,
        nutrition_source="openfoodfacts",
        off_source_id="012345678905",
        nutrition_basis="100g",
    )
    _concept(bare, food)
    await _refresh_fallback(food.id)
    assert _stored(bare, food) == (None, None, None)


async def test_a_stored_pick_reads_back_as_the_numbers_of_its_row(bare: RealDb) -> None:
    copy(
        bare,
        [("0000000000002", off_doc("Cheddar", grade="c", nova=1), CHEESE_CONCEPT, 1)],
    )
    food = await _make("Cheddar")
    _concept(bare, food)
    await _refresh_fallback(food.id)

    async def read(store: FoodsStore) -> service.EffectiveFood:
        found = await service.effective_foods_by_ids(store, HH, [food.id])
        return found[food.id]

    eff = await _in(read)
    assert eff.source == "fallback"
    assert (
        eff.food.calories,
        eff.food.protein_g,
        eff.food.carbs_g,
        eff.food.fat_g,
    ) == (
        410,
        25,
        1.3,
        33,
    )
    assert eff.product is None
    stored = await _in(lambda s: service.get_food(s, HH, food.id))
    assert stored is not None
    row = food_source.off_fallback_row(
        off_doc("Cheddar", grade="c", nova=1), "0000000000002"
    )
    assert stored.fallback_off == row


async def test_a_product_stands_for_its_plain_food_and_supplies_and_archived_foods_are_skipped(
    bare: RealDb,
) -> None:
    copy(bare, [("0000000000002", off_doc("Cheddar"), CHEESE_CONCEPT, 1)])
    plain = await _make("Cheddar")
    _concept(bare, plain)
    block = await _make("Block", generic_food_id=plain.id)
    supply = await _make("Foil", "supply")
    _concept(bare, supply)
    gone = await _make("Old cheddar")
    _concept(bare, gone)
    bare.execute(
        "update public.foods set archived_at = now() where id = %s", (gone.id,)
    )
    foods_before = bare.scalar("select count(*) from public.foods")
    await _refresh_fallback(block.id, supply.id, gone.id, "not a uuid", "")
    assert _stored(bare, plain)[1] == "0000000000002"
    assert _stored(bare, supply) == (None, None, None)
    assert _stored(bare, gone) == (None, None, None)
    # no product is made for a fallback
    assert bare.scalar("select count(*) from public.foods") == foods_before


async def test_a_refresh_of_no_foods_does_nothing(bare: RealDb) -> None:
    await _refresh_fallback()
    await _refresh_fallback("not a uuid")


# ---- the rule on a real copy
#
# The same rule through the search and the refresh: the 200 rows of the ingredient
# closest to the food's name are read with each one's similarity to the ingredient's own
# name, and the food keeps the row the rule picks from them.


def ingredient_code(n: int) -> str:
    return f"{n:013d}"


def ingredient_doc(
    name: str,
    kcal: float,
    macros: tuple[float, float, float] = (1, 1, 1),
    **extra: Any,
) -> dict[str, Any]:
    protein, carbs, fat = macros
    return off_doc(
        name,
        per_100={
            "energy-kcal_100g": kcal,
            "proteins_100g": protein,
            "carbohydrates_100g": carbs,
            "fat_100g": fat,
        },
        **extra,
    )


def stored_kcal(real: RealDb, food: service.Food) -> tuple[str | None, float | None]:
    """The code of the row the food holds and the energy of its document."""
    _, code, document = _stored(real, food)
    if document is None:
        return code, None
    return code, document["nutriments"]["energy-kcal_100g"]


async def test_the_loader_reads_each_row_s_similarity_to_the_ingredient_by_its_english_name_else_its_slug(
    bare: RealDb,
) -> None:
    copy_alone(
        bare,
        [
            ("0000000000001", off_doc("Cheddar cheese"), CHEESE_CONCEPT, 1),
            ("0000000000002", off_doc("Brie"), CHEESE_CONCEPT, 1),
            ("0000000000003", off_doc("Milk"), MILK_CONCEPT, 1),
            ("0000000000004", off_doc("Cheddar cheese"), MILK_CONCEPT, 1),
        ],
    )
    bare.execute(
        "insert into public.off_concepts (id, name_en, folded, folded_slug) values "
        "('en:cheese', 'Cheddar cheese', 'cheddar cheese', 'cheese'), "
        "('en:milk', null, 'milk', 'milk')"
    )
    other_food = "00000000-0000-4000-8000-0f0000000f02"
    loaded = await _loaded(
        ["0000000000001"],
        [
            (FOOD_ID, CHEESE_CONCEPT, "Gouda"),
            (other_food, MILK_CONCEPT, "Gouda"),
        ],
    )
    named = {r.code: r.ingredient_similarity for r in loaded.found[FOOD_ID]}
    assert named == {"0000000000001": pytest.approx(1.0), "0000000000002": 0.0}
    # an ingredient with no English name in the taxonomy is its slug as words
    slug = {r.code: r.ingredient_similarity for r in loaded.found[other_food]}
    assert slug == {"0000000000003": pytest.approx(1.0), "0000000000004": 0.0}
    # a row read by its own code has none: the rule never reads it
    assert loaded.by_code["0000000000001"].ingredient_similarity == 0.0


async def test_water_reads_zero_where_most_rows_are_zero_and_none_named_water_has_energy(
    bare: RealDb,
) -> None:
    water = "en:water"
    zeros = [
        (ingredient_code(n), ingredient_doc(name, 0, (0, 0, 0)), water, 10)
        for n, name in enumerate(
            ["Water", *(f"Purified water {k}" for k in range(61))], 1
        )
    ]
    # pasta, rice and shrimp filed under water, and drinks with a little energy
    stray = [
        ("Pasta", 333, (14, 72, 2)),
        ("Rice", 144, (3, 38, 2)),
        ("Shrimp", 129, (26, 0, 2)),
        ("Bolognese", 80, (3, 7, 4)),
        ("Soy drink", 42, (4, 2, 2)),
        ("Beans", 62, (4, 11, 0)),
        ("Salsa", 161, (0, 7, 15)),
        ("Vanilla", 233, (0, 33, 10)),
        ("Topping", 333, (0, 17, 25)),
        ("Kvass", 3.3, (0, 0, 0)),
        ("Artesian", 3.4, (0, 0, 0)),
        ("Drinking", 3.1, (0, 0, 0)),
        ("Bottled", 118, (0, 0, 0)),
        ("Tonic", 150, (2, 30, 3.5)),
        ("Spring", 0, (0.1, 0, 0.1)),
    ]
    rows = [
        (ingredient_code(100 + n), ingredient_doc(name, kcal, macros), water, 10)
        for n, (name, kcal, macros) in enumerate(stray, 1)
    ]
    assert (len(zeros), len(rows)) == (62, 15)
    copy_alone(bare, [*zeros, *rows])
    food = await _make("Water")
    _concept(bare, food, water)
    await _refresh_fallback(food.id)
    assert stored_kcal(bare, food) == (ingredient_code(1), 0)


async def test_cinnamon_does_not_read_zero_where_half_of_its_rows_are_zero_but_others_are_named_cinnamon(
    bare: RealDb,
) -> None:
    cinnamon = "en:cinnamon"
    # the zero "Cinnamon" is as close to the food as the real one and the newest
    zeros = [
        (ingredient_code(n), ingredient_doc(name, 0, (0, 0, 0)), cinnamon, modified)
        for n, (name, modified) in enumerate(
            [("Cinnamon", 50), *((f"Ground cinnamon {k}", 10) for k in range(22))], 1
        )
    ]
    energies = [345] * 12 + [243, 243, 261, 327, 400, 440, 192, 192, 83, 40, 4]
    names = ["Cinnamon", *(f"Ground cinnamon {k}" for k in range(22))]
    real = [
        (
            ingredient_code(100 + n),
            ingredient_doc(name, kcal, (10, 40, 5)),
            cinnamon,
            10,
        )
        for n, (name, kcal) in enumerate(zip(names, energies, strict=True), 1)
    ]
    assert (len(zeros), len(real)) == (23, 23)
    copy_alone(bare, [*zeros, *real])
    food = await _make("Cinnamon")
    _concept(bare, food, cinnamon)
    await _refresh_fallback(food.id)
    assert stored_kcal(bare, food) == (ingredient_code(101), 345)


async def test_a_food_with_an_odd_name_filed_under_cumin_reads_cumin_s_numbers_not_zero(
    bare: RealDb,
) -> None:
    cumin = "en:cumin"
    # the zeros are named like the food and nothing like cumin; the real rows are
    # named cumin, so it is cumin the rule asks the names of, and not the food
    zeros = [
        (ingredient_code(n), ingredient_doc(f"Jeera {n}", 0, (0, 0, 0)), cumin, 10)
        for n in range(1, 10)
    ]
    real = [
        (
            ingredient_code(100 + n),
            ingredient_doc(f"Ground cumin {n}", 370 + n, (18, 44, 22)),
            cumin,
            10 + n,
        )
        for n in range(1, 9)
    ]
    copy_alone(bare, [*zeros, *real])
    food = await _make("Jeera")
    _concept(bare, food, cumin)
    await _refresh_fallback(food.id)
    code, kcal = stored_kcal(bare, food)
    assert (code, kcal) == (ingredient_code(108), 378)


@pytest.mark.parametrize(
    ("named", "zeros_go"),
    [("Chess", True), ("Chewed", False)],
    ids=["similarity 0.3", "similarity 0.2727"],
)
async def test_a_product_is_named_like_the_ingredient_from_the_trigram_similarity_of_0_3_as_the_database_counts_it(
    bare: RealDb, named: str, zeros_go: bool
) -> None:
    # "chess" and "cheese" share 3 of 10 trigrams: exactly 0.3 as pg_trgm gives it
    zeros = [
        (ingredient_code(n), ingredient_doc("-", 0, (0, 0, 0)), CHEESE_CONCEPT, 2)
        for n in range(1, 6)
    ]
    real = [
        (
            ingredient_code(100 + n),
            ingredient_doc(named if n == 1 else "-", 20),
            CHEESE_CONCEPT,
            1,
        )
        for n in range(1, 6)
    ]
    copy_alone(bare, [*zeros, *real])
    food = await _make("Gouda")
    _concept(bare, food)
    await _refresh_fallback(food.id)
    code, _ = stored_kcal(bare, food)
    assert code == (ingredient_code(101) if zeros_go else ingredient_code(1))


async def test_the_closest_name_decides_before_the_score_so_milk_is_not_a_yogurt(
    bare: RealDb,
) -> None:
    copy_alone(
        bare,
        [
            (
                "0000000000001",
                ingredient_doc("Milk", 61, grade="d", nova=4),
                MILK_CONCEPT,
                1,
            ),
            (
                "0000000000002",
                ingredient_doc("Greek yogurt", 59, grade="a", nova=1),
                MILK_CONCEPT,
                1,
            ),
            (
                "0000000000003",
                ingredient_doc("Plain yogurt", 62, grade="a", nova=1),
                MILK_CONCEPT,
                1,
            ),
        ],
    )
    food = await _make("Milk")
    _concept(bare, food, MILK_CONCEPT)
    await _refresh_fallback(food.id)
    assert _stored(bare, food)[1] == "0000000000001"


async def test_a_food_whose_ingredient_gives_no_pick_has_no_numbers_and_is_asked_for_them(
    bare: RealDb,
) -> None:
    set_strict_macros(bare, True)
    cheddar = [
        (ingredient_code(n), ingredient_doc(f"Cheddar {n}", 400), CHEESE_CONCEPT, 1)
        for n in (1, 2)
    ]
    copy_alone(bare, cheddar)
    food = await _make("Cheddar")
    _concept(bare, food)
    await _refresh_fallback(food.id)
    assert _stored(bare, food) == (None, None, None)
    assert [f.id for f in await listed()] == [food.id]
    assert await refused_row(food.id) == food.id
    # a third row of the ingredient and it reads its numbers
    copy_alone(
        bare,
        [
            *cheddar,
            (ingredient_code(3), ingredient_doc("Cheddar 3", 400), CHEESE_CONCEPT, 1),
        ],
    )
    await _refresh_fallback(food.id)
    assert _stored(bare, food)[1] == ingredient_code(1)
    assert await listed() == []
    assert await refused_row(food.id) is None


async def test_a_stored_pick_whose_row_became_impossible_is_chosen_again_or_kept_when_nothing_replaces_it(
    bare: RealDb,
) -> None:
    held_doc = ingredient_doc("Cheddar", 410)
    others = [
        (
            ingredient_code(100 + n),
            ingredient_doc(f"Cheddar {n}", 400),
            CHEESE_CONCEPT,
            1,
        )
        for n in range(1, 4)
    ]
    now = (ingredient_code(1), ingredient_doc("Cheddar", 950), CHEESE_CONCEPT, 5)
    copy_alone(bare, [now, *others])
    food = await _make("Cheddar")
    _concept(bare, food)
    _store_off(bare, food, ingredient_code(1), held_doc)
    await _refresh_fallback(food.id)
    assert _stored(bare, food)[1] == ingredient_code(101)
    # nothing to choose from: the food keeps the last numbers it had
    _store_off(bare, food, ingredient_code(1), held_doc)
    copy_alone(bare, [now])
    await _refresh_fallback(food.id)
    assert _stored(bare, food) == (None, ingredient_code(1), held_doc)


# ---- what a person types takes effect at once


async def _effective(food_id: str) -> service.EffectiveFood:
    async def read(store: FoodsStore) -> service.EffectiveFood:
        return (await service.effective_foods_by_ids(store, HH, [food_id]))[food_id]

    return await _in(read)


@pytest.mark.parametrize("stored", ["an off pick", "a product"])
@pytest.mark.parametrize(
    ("starts", "sent"),
    [
        ("with no numbers", None),
        ("with no numbers", "manual"),
        ("with no numbers", "openfoodfacts"),
        ("with off's numbers", None),
        ("with off's numbers", "openfoodfacts"),
        ("with off's numbers", "manual"),
    ],
)
async def test_typed_macros_take_effect_at_once_whatever_fallback_is_stored(
    bare: RealDb, stored: str, starts: str, sent: str | None
) -> None:
    copy(bare, [("0000000000002", off_doc("Cheddar"), CHEESE_CONCEPT, 1)])
    numbers: dict[str, Any] = {}
    if starts == "with off's numbers":
        numbers = {
            "calories": 90,
            "protein_g": 3,
            "carbs_g": 4,
            "fat_g": 2,
            "nutrition_source": "openfoodfacts",
            "off_source_id": "1000000000001",
            "nutrition_basis": "100g",
        }
    food = await _make("Cheddar", **numbers)
    _concept(bare, food)
    if stored == "an off pick":
        _store_off(bare, food, "0000000000002", off_doc("Cheddar"))
    else:
        _store_product(bare, food, await _made_product(food))
    assert (await _effective(food.id)).source == "fallback"
    typed: dict[str, Any] = {"calories": 111, "protein_g": 7, "carbs_g": 3, "fat_g": 5}
    if sent is not None:
        typed["nutrition_source"] = sent
    await _in(lambda s: service.update_food(s, HH, food.id, FoodPatch(**typed)))
    eff = await _effective(food.id)
    assert eff.source == "custom"
    assert (
        eff.food.calories,
        eff.food.protein_g,
        eff.food.carbs_g,
        eff.food.fat_g,
    ) == (
        111,
        7,
        3,
        5,
    )
    # and a refresh then holds no fallback for it
    await _refresh_fallback(food.id)
    assert _stored(bare, food) == (None, None, None)


async def test_a_food_with_a_usual_keeps_showing_the_usual_s_numbers_over_typed_ones(
    bare: RealDb,
) -> None:
    food = await _make("Cheddar")
    usual = await _made_product(food, "Block", calories=400)
    bare.execute(
        "update public.foods set usual_product_id = %s where id = %s",
        (usual.id, food.id),
    )
    patch = FoodPatch(
        calories=111, protein_g=7, carbs_g=3, fat_g=5, nutrition_source="manual"
    )
    await _in(lambda s: service.update_food(s, HH, food.id, patch))
    eff = await _effective(food.id)
    assert eff.source == "usual"
    assert eff.food.calories == 400


# ---- in the caller's transaction


async def test_a_failing_refresh_rolls_back_the_write_that_caused_it(
    bare: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy(bare, [("0000000000002", off_doc("Cheddar"), CHEESE_CONCEPT, 1)])
    food = await _make("Cheddar")
    _concept(bare, food)

    async def broken(self: FoodsStore, household_id: str, picks: Any) -> None:
        raise RuntimeError("the copy is gone")

    monkeypatch.setattr(FoodsStore, "write_fallbacks", broken)

    async def event() -> None:
        async with run(ME) as tx:
            store = FoodsStore(tx)
            await service.update_food(store, HH, food.id, FoodPatch(brand="Tillamook"))
            await service.refresh_fallback(store, HH, [food.id])

    with pytest.raises(RuntimeError, match="the copy is gone"):
        await event()
    assert (
        bare.scalar("select brand from public.foods where id = %s", (food.id,)) is None
    )
    assert _stored(bare, food) == (None, None, None)


async def test_a_refresh_commits_with_the_write_that_caused_it(bare: RealDb) -> None:
    copy(bare, [("0000000000002", off_doc("Cheddar"), CHEESE_CONCEPT, 1)])
    food = await _make("Cheddar")
    _concept(bare, food)
    # The ingredient is a person's, so the brand the edit gives the food leaves it.
    bare.execute(
        "update public.foods set concept_source = 'person' where id = %s", (food.id,)
    )
    async with run(ME) as tx:
        store = FoodsStore(tx)
        await service.update_food(store, HH, food.id, FoodPatch(brand="Tillamook"))
        await service.refresh_fallback(store, HH, [food.id])
    assert (
        bare.scalar("select brand from public.foods where id = %s", (food.id,))
        == "Tillamook"
    )
    assert _stored(bare, food)[1] == "0000000000002"


# ---- a fixed number of queries


class _Counted:
    """What a transaction sends while it is open here (savepoints are not sent as
    statements)."""

    def __init__(self, tx: Any) -> None:
        self.statements: list[str] = []
        self._connection = tx.connection
        self._send = tx.connection.execute

    def __enter__(self) -> _Counted:
        send = self._send

        async def counting(query: Any, params: Any = None, **kw: Any) -> Any:
            self.statements.append(
                query if isinstance(query, str) else query.as_string(None)
            )
            return await send(query, params, **kw)

        self._connection.execute = counting
        return self

    def __exit__(self, *_: object) -> None:
        del self._connection.execute


def _is_food_lock(statement: str) -> bool:
    """A statement of ``lock_foods`` (one per run of foods held in one mode)."""
    return "as i(raw)" in statement and "order by f.id for " in statement


async def _refresh_counting(ids: Sequence[str]) -> list[str]:
    async with run(ME) as tx:
        with _Counted(tx) as counted:
            await service.refresh_fallback(FoodsStore(tx), HH, ids)
    return counted.statements


async def test_a_refresh_of_fifty_foods_costs_as_many_queries_as_one_of_three_of_the_same_kinds(
    bare: RealDb,
) -> None:
    copy(
        bare,
        [
            ("0000000000001", off_doc("Cheddar"), CHEESE_CONCEPT, 1),
            ("0000000000002", off_doc("Whole milk"), MILK_CONCEPT, 1),
            ("0012345678905", off_doc("Cola"), None, 1),
        ],
    )
    foods: list[service.Food] = []
    for n in range(50):
        food = await _make(f"Food {n:02d}")
        _concept(bare, food, (CHEESE_CONCEPT, MILK_CONCEPT, None)[n % 3])
        foods.append(food)
        if n % 5 == 0:
            await _made_product(food, f"Product {n:02d}")
        if n % 7 == 0:
            bare.execute(
                "update public.foods set nutrition_source = 'openfoodfacts', "
                "off_source_id = '012345678905' where id = %s",
                (food.id,),
            )
    ids = [f.id for f in foods]
    # a food that searches its concept (1), one with a code of its own (7) and one with
    # a product (5): every read is made, as it is for fifty foods
    three = await _refresh_counting([ids[1], ids[5], ids[7]])
    bare.execute(
        "update public.foods set fallback_product_id = null, fallback_off_code = null, "
        "fallback_off = null"
    )
    fifty = await _refresh_counting(ids)
    # The statements that are not a lock: the foods and their ids (twice, the second
    # after the lock), the products and when each was bought, the copy by code, the
    # score default, the concept search and one write. The same for three foods as for
    # fifty, with the foods in their arrays.
    other = [x for x in three if not _is_food_lock(x)]
    assert len(other) == 10
    assert [x for x in fifty if not _is_food_lock(x)] == other
    # The locks are taken in id order, one statement per run of foods held in one mode:
    # the plain foods and each live product of one with a product, so a run of
    # products breaks the plain foods' (never more than one run each side of a product).
    assert 1 <= len([x for x in three if _is_food_lock(x)]) <= 2 * 1 + 1
    assert 1 <= len([x for x in fifty if _is_food_lock(x)]) <= 2 * 10 + 1
    # 10 foods have a product (every fifth), 28 more an OFF row (the code of their own,
    # or their concept's), and 12 have neither: no concept, no product, no code
    assert (
        bare.scalar(
            "select count(*) from public.foods where fallback_product_id is not null"
        )
        == 10
    )
    assert (
        bare.scalar(
            "select count(*) from public.foods where fallback_off_code is not null"
        )
        == 28
    )
    # settled, a refresh reads the same and the copy by code once more (the codes held)
    # and writes nothing: no search is made, so no score default is read either
    again = await _refresh_counting(ids)
    assert len([x for x in again if not _is_food_lock(x)]) == 7
    assert not any("update public.foods" in q for q in again)


# ---- locks


async def test_a_refresh_takes_the_foods_in_ascending_id_order(bare: RealDb) -> None:
    """A refresh asked for the higher id first still waits at the lower one: a row
    lock held on the lower id keeps it from locking the higher."""
    low = await _make("Cheddar")
    high = await _make("Cream")
    low_id, high_id = sorted([low.id, high.id])
    holding = asyncio.Event()
    release = asyncio.Event()

    async def holder() -> None:
        async with run(ME) as tx:
            await tx.execute(
                "select 1 from public.foods where id = %s for update", (low_id,)
            )
            holding.set()
            await release.wait()

    held = asyncio.create_task(holder())
    async with asyncio.timeout(15):
        await holding.wait()
    refreshing = asyncio.create_task(_refresh_fallback(high_id, low_id))
    try:
        assert await _waiting(bare)
        # the refresh has not reached the higher id: another session locks it at once
        async with run(ME) as tx:
            await tx.execute("set local lock_timeout = '200ms'")
            await tx.execute(
                "select 1 from public.foods where id = %s for update", (high_id,)
            )
    finally:
        release.set()
    async with asyncio.timeout(30):
        await held
        await refreshing


async def _waiting(real: RealDb) -> bool:
    for _ in range(100):
        waiting = real.scalar(
            "select count(*) from pg_stat_activity "
            "where datname = current_database() and wait_event_type = 'Lock'"
        )
        if waiting:
            return True
        await asyncio.sleep(0.05)
    return False


async def test_refreshes_of_overlapping_foods_in_opposite_orders_do_not_deadlock(
    bare: RealDb,
) -> None:
    copy(bare, [("0000000000002", off_doc("Cheddar"), CHEESE_CONCEPT, 1)])
    foods = [await _make(f"Cheese {n}") for n in range(6)]
    for food in foods:
        _concept(bare, food)
    ids = [f.id for f in foods]
    async with asyncio.timeout(60):
        await asyncio.gather(
            *(
                _refresh_fallback(*(ids if n % 2 == 0 else list(reversed(ids))))
                for n in range(8)
            )
        )
    assert [_stored(bare, f)[1] for f in foods] == ["0000000000002"] * 6


async def test_a_refresh_waits_for_an_edit_of_the_same_food_and_loses_nothing(
    bare: RealDb,
) -> None:
    copy(bare, [("0000000000002", off_doc("Cheddar"), CHEESE_CONCEPT, 1)])
    food = await _make("Cheddar")
    _concept(bare, food)
    editing = asyncio.Event()
    finish = asyncio.Event()

    async def edit() -> None:
        async with run(ME) as tx:
            await service.update_food(
                FoodsStore(tx),
                HH,
                food.id,
                FoodPatch(calories=111, protein_g=7, carbs_g=3, fat_g=5),
            )
            editing.set()
            await finish.wait()

    editor = asyncio.create_task(edit())
    async with asyncio.timeout(15):
        await editing.wait()
    refreshing = asyncio.create_task(_refresh_fallback(food.id))
    try:
        assert await _waiting(bare)
    finally:
        finish.set()
    async with asyncio.timeout(30):
        await editor
        await refreshing
    # the edit stands, and the refresh that came after it saw custom numbers
    assert _stored(bare, food) == (None, None, None)
    row = bare.rows(
        "select calories, nutrition_source from public.foods where id = %s", (food.id,)
    )[0]
    assert (float(row[0]), row[1]) == (111.0, None)


async def test_an_edit_that_arrives_while_a_refresh_holds_the_food_still_wins(
    bare: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy(bare, [("0000000000002", off_doc("Cheddar"), CHEESE_CONCEPT, 1)])
    food = await _make("Cheddar")
    _concept(bare, food)
    holding = asyncio.Event()
    release = asyncio.Event()
    real_load = service.load_off_rows

    async def slow(store: FoodsStore, codes: Any, searches: Any) -> service.OffRows:
        holding.set()
        await release.wait()
        return await real_load(store, codes, searches)

    monkeypatch.setattr(service, "load_off_rows", slow)
    refreshing = asyncio.create_task(_refresh_fallback(food.id))
    async with asyncio.timeout(15):
        await holding.wait()
    editing = asyncio.create_task(
        _in(
            lambda s: service.update_food(
                s, HH, food.id, FoodPatch(calories=111, protein_g=7, carbs_g=3, fat_g=5)
            )
        )
    )
    try:
        assert await _waiting(bare)
    finally:
        release.set()
    async with asyncio.timeout(30):
        await refreshing
        await editing
    row = bare.rows(
        "select calories, nutrition_source from public.foods where id = %s", (food.id,)
    )[0]
    assert (float(row[0]), row[1]) == (111.0, None)
    # the refresh had chosen before the edit; the edit, which came after it, ends the
    # pick itself (typed numbers have none), and a refresh after it changes nothing
    assert _stored(bare, food) == (None, None, None)
    await _refresh_fallback(food.id)
    assert _stored(bare, food) == (None, None, None)


# ---- ``lock_foods`` takes a run of one mode in one statement


async def test_lock_foods_takes_a_run_of_one_mode_in_one_statement_in_id_order(
    bare: RealDb,
) -> None:
    foods = [await _make(f"Food {n}") for n in range(5)]
    ids = sorted(f.id for f in foods)
    async with run(ME) as tx:
        with _Counted(tx) as counted:
            found = await FoodsStore(tx).lock_foods(
                HH, dict.fromkeys(reversed(ids), "no key update")
            )
    assert len(counted.statements) == 1
    assert found == dict.fromkeys(ids, True)
    assert list(found) == ids


async def test_lock_foods_starts_a_statement_where_the_mode_changes(
    bare: RealDb,
) -> None:
    foods = sorted([await _make(f"Food {n}") for n in range(4)], key=lambda f: f.id)
    modes: dict[str, service.FoodLock] = {
        foods[0].id: "key share",
        foods[1].id: "key share",
        foods[2].id: "update",
        foods[3].id: "key share",
    }
    async with run(ME) as tx:
        with _Counted(tx) as counted:
            found = await FoodsStore(tx).lock_foods(HH, modes)
    assert len(counted.statements) == 3
    assert list(found) == [f.id for f in foods]


async def test_lock_foods_names_a_food_as_the_caller_spelled_it_and_reads_archived(
    bare: RealDb,
) -> None:
    live = await _make("Live")
    gone = await _make("Gone")
    bare.execute(
        "update public.foods set archived_at = now() where id = %s", (gone.id,)
    )
    shouted = live.id.upper()
    async with run(ME) as tx:
        found = await FoodsStore(tx).lock_foods(
            HH,
            {
                shouted: "no key update",
                gone.id: "no key update",
                "not a uuid": "update",
            },
        )
    assert found == {shouted: True, gone.id: False}


def _held_by_others(real: RealDb, ids: list[str]) -> list[bool]:
    """Whether another session already holds a row lock on each food: a probe for
    ``for update`` (it waits for every other lock) that gives up after 50 ms."""
    held: list[bool] = []
    with psycopg.connect(real.owner_url) as conn:
        for food_id in ids:
            try:
                conn.execute("set local lock_timeout = '50ms'")
                conn.execute(
                    "select 1 from public.foods where id = %s for update",
                    (food_id,),
                )
                held.append(False)
            except psycopg.errors.LockNotAvailable:
                held.append(True)
            conn.rollback()
    return held


async def test_lock_foods_locks_in_id_order_and_reads_a_food_archived_while_it_waited(
    bare: RealDb,
) -> None:
    """Asked in any order and spelling, the locks are taken one food at a time from
    the lowest id: with one food held by another session, those below it are already
    locked and those above are not, so two batches can never wait on each other. A
    food the holder archives meanwhile reads as archived."""
    foods = [await _make(f"Food {n}") for n in range(5)]
    low, low_mid, held, high_mid, high = sorted(f.id for f in foods)
    holder = psycopg.connect(bare.owner_url)
    try:
        holder.execute("select 1 from public.foods where id = %s for update", (held,))

        async def lock() -> dict[str, bool]:
            async with run(ME) as tx:
                modes: dict[str, service.FoodLock] = {
                    high: "update",
                    high_mid.upper(): "update",
                    held: "update",
                    low_mid: "update",
                    low: "update",
                }
                return await FoodsStore(tx).lock_foods(HH, modes)

        locking = asyncio.create_task(lock())
        assert await _waiting(bare)
        taken = await asyncio.to_thread(
            _held_by_others, bare, [low, low_mid, high_mid, high]
        )
        assert taken == [True, True, False, False]
        holder.execute(
            "update public.foods set archived_at = now() where id = %s", (held,)
        )
        holder.commit()
        async with asyncio.timeout(15):
            found = await locking
    finally:
        holder.close()
    assert found == {
        low: True,
        low_mid: True,
        held: False,
        high_mid.upper(): True,
        high: True,
    }


async def test_overlapping_lock_batches_beside_a_locker_that_takes_one_food_at_a_time_never_deadlock(
    bare: RealDb,
) -> None:
    """The guard's undo and the follow step lock one food at a time, ids sorted as
    text. A batch takes its foods in id order too, which is that order, so any mix of
    them over overlapping foods finishes."""
    ids = [(await _make(f"Food {n}")).id for n in range(12)]

    def one_at_a_time(subset: list[str]) -> None:
        with psycopg.connect(bare.owner_url) as conn:
            for food_id in sorted(subset):
                conn.execute(
                    "select 1 from public.foods where id = %s for update", (food_id,)
                )
                time.sleep(0.002)
            conn.commit()

    async def batch(subset: list[str]) -> None:
        async with run(ME) as tx:
            await FoodsStore(tx).lock_foods(
                HH, dict.fromkeys(reversed(subset), "no key update")
            )
            # the lowest food is held, by this batch or by a locker that got there
            # before it
            assert await asyncio.to_thread(_held_by_others, bare, [min(subset)]) == [
                True
            ]
            await asyncio.sleep(0.01)

    rng = random.Random(7)  # noqa: S311 - repeatable overlaps, not a secret
    for _ in range(25):
        async with asyncio.timeout(20):
            await asyncio.gather(
                batch(rng.sample(ids, 8)),
                asyncio.to_thread(one_at_a_time, rng.sample(ids, 8)),
                batch(rng.sample(ids, 8)),
            )


# ============================================================================
# Choosing the fallback (pure)
#
# The fallback a plain food is held by: ``pick_fallback`` (pure) and
# ``refresh_fallback`` on a real database.
#
# Step 1 is a product filed under the food that has all four macros (the one bought
# last first). Step 2 is an Open Food Facts row: the food's own product while its
# numbers are still OFF's, else the closest names of its concept. Custom numbers need
# none. A pick is kept while it stays usable, and never swapped for nothing.
# ============================================================================

BALANCED = ps.ScoreChoice("balanced", None)
HEALTH_FIRST = ps.ScoreChoice("health_first", None)
CONCEPT = "en:cheese"


def off_row(
    code: str = "0000000000001",
    doc: Mapping[str, Any] | None = None,
    *,
    concept: str | None = CONCEPT,
    similarity: float = 0.5,
    modified: int = 100,
) -> service.OffRow:
    document = dict(doc if doc is not None else off_doc())
    product = food_source.off_fallback_row(document, code)
    assert product is not None
    return service.OffRow(code, document, product, similarity, modified, concept)


def plain(name: str = "Cheese", **over: Any) -> Food:
    return new_food(HH, "food", name, **over)


def bought(food: Food, name: str = "Block", **over: Any) -> Food:
    """A product of the food with all four macros unless said otherwise."""
    macros: dict[str, Any] = {
        "calories": 400,
        "protein_g": 20,
        "carbs_g": 2,
        "fat_g": 30,
        "nutrition_source": "manual",
    }
    return new_food(HH, "food", name, generic_food_id=food.id, **{**macros, **over})


def pick(
    food: Food,
    products: Sequence[Food] = (),
    rows: Sequence[service.OffRow] = (),
    score: ps.ScoreChoice = BALANCED,
    purchases: Mapping[str, datetime] | None = None,
    *,
    company: bool = True,
) -> service.Fallback:
    """``pick_fallback`` over these rows, and (unless ``company`` is off) the rows that
    fill the food's ingredient up to the three a search needs: clones of its first
    readable row, named for nothing and older than every row a test names, so each row
    a test names beats them on every tie. None when no row of the ingredient is
    readable."""
    readable = [
        r for r in rows if r.concept == food.concept and service.off_row_qualifies(r)
    ]
    fill = (
        [
            off_row(
                f"9{n:012d}",
                readable[0].document,
                concept=food.concept,
                similarity=0.0,
                modified=0,
            )
            for n in range(3 - len(readable))
        ]
        if company and readable and len(readable) < 3
        else []
    )
    return service.pick_fallback(
        food, products, [*rows, *fill], score, purchases=purchases
    )


def at(day: int) -> datetime:
    return datetime(2026, 12, day, 12, tzinfo=UTC)


# ---- a Fallback names a product or an OFF row, never both


def test_a_fallback_holds_a_product_or_an_off_pair_and_never_both() -> None:
    assert service.Fallback(product_id="p") == service.Fallback("p", None, None)
    assert service.Fallback(off_code="1", off={"a": 1}).product_id is None
    for bad in (
        lambda: service.Fallback(product_id="p", off_code="1", off={"a": 1}),
        lambda: service.Fallback(off_code="1"),
        lambda: service.Fallback(off={"a": 1}),
    ):
        with pytest.raises(ValueError, match="fallback"):
            bad()


# ---- custom numbers need no fallback


def test_a_food_with_custom_numbers_clears_all_three_columns() -> None:
    food = plain(
        calories=1,
        protein_g=1,
        carbs_g=1,
        fat_g=1,
        nutrition_source="manual",
        fallback_product_id="p",
        fallback_off_code="0000000000001",
        fallback_document=off_doc(),
        concept=CONCEPT,
    )
    assert pick(food, [bought(food)], [off_row()]) == service.Fallback()


def test_a_food_whose_four_macros_are_off_s_does_not_have_custom_numbers() -> None:
    food = plain(
        calories=1,
        protein_g=1,
        carbs_g=1,
        fat_g=1,
        nutrition_source="openfoodfacts",
        concept=CONCEPT,
    )
    product = bought(food)
    assert pick(food, [product]) == service.Fallback(product_id=product.id)
    # the same four numbers typed on the food are custom, and it then holds none
    typed = replace(food, nutrition_source="manual")
    assert service.has_custom_numbers(typed)
    assert pick(typed, [], [off_row("0000000000009")]) == service.Fallback()


def test_a_product_a_supply_and_an_archived_food_have_no_fallback() -> None:
    owner = plain()
    for food in (
        new_food(HH, "supply", "Foil", concept=CONCEPT),
        bought(owner, "Product", concept=CONCEPT),
        replace(plain(concept=CONCEPT), archived_at="2026-12-01T00:00:00Z"),
    ):
        assert pick(food, [bought(food)], [off_row()]) == service.Fallback()


# ---- step 1: a product bought


def test_a_product_with_all_four_macros_is_the_first_step() -> None:
    food = plain(concept=CONCEPT)
    product = bought(food)
    assert pick(food, [product], [off_row()]) == service.Fallback(product_id=product.id)


def test_a_product_missing_a_macro_archived_or_another_foods_is_skipped() -> None:
    food = plain(concept=CONCEPT)
    other = plain("Other")
    skipped = [
        bought(food, "Three", fat_g=None),
        replace(bought(food, "Gone"), archived_at="2026-12-01T00:00:00Z"),
        bought(other, "Elsewhere"),
    ]
    got = pick(food, skipped, [off_row("0000000000007")])
    assert (got.product_id, got.off_code) == (None, "0000000000007")


def test_the_product_bought_last_comes_first_then_the_newest_then_the_lowest_id() -> (
    None
):
    food = plain()
    a, b, c = (bought(food, n) for n in "ABC")
    for p, day in ((a, "2026-12-01T00:00:00Z"), (b, "2026-12-02T00:00:00Z")):
        p.created_at = day
    c.created_at = "2026-12-03T00:00:00Z"
    # Bought: A on the 5th, B on the 9th. C was never bought and is the newest.
    assert (
        pick(food, [a, b, c], purchases={a.id: at(5), b.id: at(9)}).product_id == b.id
    )
    assert (
        pick(food, [a, b, c], purchases={a.id: at(9), b.id: at(5)}).product_id == a.id
    )
    # None bought: the newest made.
    assert pick(food, [a, b, c]).product_id == c.id
    # Made together: the lowest id.
    for p in (a, b, c):
        p.created_at = "2026-12-01T00:00:00Z"
    lowest = min((a, b, c), key=lambda p: p.id)
    assert pick(food, [a, b, c]).product_id == lowest.id


def test_a_product_never_bought_comes_after_one_bought_whatever_its_age() -> None:
    food = plain()
    old, new = bought(food, "Old"), bought(food, "New")
    old.created_at, new.created_at = "2020-01-01T00:00:00Z", "2026-12-01T00:00:00Z"
    assert pick(food, [old, new], purchases={old.id: at(1)}).product_id == old.id


def test_a_product_pick_clears_a_stored_off_pair() -> None:
    food = plain(
        fallback_off_code="0000000000001", fallback_document=off_doc(), concept=CONCEPT
    )
    product = bought(food)
    assert pick(food, [product], [off_row()]) == service.Fallback(product_id=product.id)


# ---- step 2: the food's own product


@pytest.mark.parametrize(
    ("scanned", "stored_as"),
    [
        ("99999999", "99999999"),
        ("012345678905", "0012345678905"),
        ("0012345678905", "0012345678905"),
        ("0123456789012", "0123456789012"),
        ("00123456789012", "0123456789012"),
        ("12345678901234", "12345678901234"),
    ],
)
def test_a_food_scanned_with_a_barcode_reads_the_row_with_off_s_form_of_the_code(
    scanned: str, stored_as: str
) -> None:
    food = plain(off_source_id=scanned, nutrition_source="openfoodfacts")
    doc = off_doc("Scanned")
    assert pick(food, [], [off_row(stored_as, doc)]) == service.Fallback(
        off_code=stored_as, off=doc
    )
    # The row filed under the digits as scanned is no row of this product.
    if scanned != stored_as:
        assert pick(food, [], [off_row(scanned, doc)]) == service.Fallback()


def test_the_own_product_comes_before_a_pick_by_concept() -> None:
    food = plain(
        off_source_id="012345678905", nutrition_source="openfoodfacts", concept=CONCEPT
    )
    own = off_row("0012345678905", off_doc("Own", grade="e", nova=4), concept=None)
    better = off_row("0000000000002", off_doc("Better", grade="a", nova=1))
    assert pick(food, [], [better, own]).off_code == "0012345678905"


def test_a_bought_product_comes_before_the_own_product() -> None:
    food = plain(off_source_id="012345678905", nutrition_source="openfoodfacts")
    product = bought(food)
    assert pick(food, [product], [off_row("0012345678905")]).product_id == product.id


def test_the_own_product_is_only_used_while_the_numbers_are_still_off_s() -> None:
    food = plain(off_source_id="012345678905", nutrition_source="manual", calories=10)
    assert pick(food, [], [off_row("0012345678905")]) == service.Fallback()


@pytest.mark.parametrize(
    "unusable",
    [
        off_doc(per_100={"proteins_100g": None}),
        off_doc(per_100={"energy-kcal_100g": -1}),
        {**off_doc(), "obsolete": True},
        {**off_doc(), "obsolete": 1},
        {**off_doc(), "obsolete": "on"},
        {
            "product_name": "Per serving",
            "nutriments": {
                "energy-kcal_serving": 150,
                "proteins_serving": 5,
                "carbohydrates_serving": 20,
                "fat_serving": 6,
            },
        },
    ],
    ids=[
        "no protein",
        "negative",
        "obsolete true",
        "obsolete 1",
        "obsolete on",
        "per serving only",
    ],
)
def test_an_own_row_that_stops_qualifying_leaves_the_numbers_the_food_last_had(
    unusable: dict[str, Any],
) -> None:
    kept = off_doc("Kept")
    food = plain(
        off_source_id="012345678905",
        nutrition_source="openfoodfacts",
        calories=1,
        protein_g=1,
        carbs_g=1,
        fat_g=1,
        fallback_off_code="0012345678905",
        fallback_document=kept,
    )
    got = pick(food, [], [off_row("0012345678905", unusable)])
    assert got == service.Fallback(off_code="0012345678905", off=kept)


def test_an_own_row_that_is_gone_leaves_the_numbers_the_food_last_had() -> None:
    kept = off_doc("Kept")
    food = plain(
        off_source_id="012345678905",
        nutrition_source="openfoodfacts",
        calories=1,
        protein_g=1,
        carbs_g=1,
        fat_g=1,
        fallback_off_code="0012345678905",
        fallback_document=kept,
    )
    assert pick(food, [], []) == service.Fallback(off_code="0012345678905", off=kept)


def test_an_own_row_that_never_qualified_leaves_a_food_with_four_macros_its_own() -> (
    None
):
    food = plain(
        off_source_id="012345678905",
        nutrition_source="openfoodfacts",
        calories=1,
        protein_g=1,
        carbs_g=1,
        fat_g=1,
        concept=CONCEPT,
    )
    unusable = off_row(
        "0012345678905", off_doc(per_100={"proteins_100g": None}), concept=None
    )
    assert pick(food, [], [unusable, off_row("0000000000003")]) == service.Fallback()


_OWN_SCANNED = "012345678905"
_OWN_ROW = "0012345678905"
_CONCEPT_ROW = "0000000000017"
_FOUR: dict[str, Any] = {
    "calories": 200,
    "protein_g": 10,
    "carbs_g": 10,
    "fat_g": 10,
}
_THREE: dict[str, Any] = {"calories": 200, "protein_g": 10, "carbs_g": 10}


@pytest.mark.parametrize(
    ("macros", "held", "own_row", "expected"),
    [
        # its own row while it qualifies, whatever it holds
        (_FOUR, "concept", "qualifies", "own"),
        (_THREE, "concept", "qualifies", "own"),
        (_THREE, "own", "qualifies", "own"),
        # the document it holds, only if that document is from its own code
        (_FOUR, "own", "gone", "held"),
        (_THREE, "own", "gone", "held"),
        (_THREE, "own", "unusable", "held"),
        # else its own columns when they have all four macros: a pick by concept loses
        (_FOUR, "concept", "gone", "none"),
        (_FOUR, "concept", "unusable", "none"),
        (_FOUR, None, "gone", "none"),
        (_FOUR, None, "unusable", "none"),
        # else a pick by concept, and a held one is kept
        (_THREE, "concept", "gone", "held"),
        (_THREE, "concept", "unusable", "held"),
        (_THREE, None, "gone", "concept"),
        (_THREE, None, "unusable", "concept"),
    ],
)
def test_a_food_with_its_own_off_code_reads_its_row_then_its_held_row_then_its_own_four_then_the_concept(
    macros: dict[str, Any],
    held: str | None,
    own_row: str,
    expected: str,
) -> None:
    own_doc, kept_own = off_doc("Own"), off_doc("Last own")
    kept_concept, better = off_doc("Concept pick"), off_doc("Better")
    code, document = {
        None: (None, None),
        "own": (_OWN_ROW, kept_own),
        "concept": (_CONCEPT_ROW, kept_concept),
    }[held]
    food = plain(
        off_source_id=_OWN_SCANNED,
        nutrition_source="openfoodfacts",
        concept=CONCEPT,
        fallback_off_code=code,
        fallback_document=document,
        **macros,
    )
    rows = [off_row(_CONCEPT_ROW, kept_concept), off_row("0000000000005", better)]
    if own_row == "qualifies":
        rows.append(off_row(_OWN_ROW, own_doc, concept=None))
    if own_row == "unusable":
        rows.append(
            off_row(_OWN_ROW, off_doc(per_100={"proteins_100g": None}), concept=None)
        )
    wanted = {
        "own": service.Fallback(off_code=_OWN_ROW, off=own_doc),
        "held": service.Fallback(off_code=code, off=document),
        "none": service.Fallback(),
        "concept": service.Fallback(off_code="0000000000005", off=better),
    }[expected]
    assert pick(food, [], rows, BALANCED) == wanted


def test_a_food_with_no_code_of_its_own_keeps_a_held_pick_and_never_chooses_one_over_four_numbers_marked_open_food_facts() -> (
    None
):
    kept = off_doc("Concept pick")
    better = off_doc("Better")
    rows = [off_row(_CONCEPT_ROW, kept), off_row("0000000000005", better)]
    held = {"fallback_off_code": _CONCEPT_ROW, "fallback_document": kept}
    for source in ("manual", "openfoodfacts"):
        food = plain(nutrition_source=source, concept=CONCEPT, **held, **_THREE)
        assert pick(food, [], rows) == service.Fallback(off_code=_CONCEPT_ROW, off=kept)
    # Four numbers marked Open Food Facts that have no code of their own to read them
    # from (a shared recipe's food arrives so): the pick the food holds is kept while its
    # row qualifies, however good another row is, and a food that holds none is never
    # given one.
    held_four = plain(
        nutrition_source="openfoodfacts", concept=CONCEPT, **held, **_FOUR
    )
    assert pick(held_four, [], rows) == service.Fallback(
        off_code=_CONCEPT_ROW, off=kept
    )
    assert pick(held_four, [], []) == service.Fallback(off_code=_CONCEPT_ROW, off=kept)
    unpicked = plain(nutrition_source="openfoodfacts", concept=CONCEPT, **_FOUR)
    assert pick(unpicked, [], rows) == service.Fallback()
    # Numbers typed, or read from a code of the food's own, hold no other product's
    # numbers over them, held or found.
    typed = plain(nutrition_source="manual", concept=CONCEPT, **held, **_FOUR)
    assert pick(typed, [], rows) == service.Fallback()
    for pair in (held, {}):
        scanned = plain(
            nutrition_source="openfoodfacts",
            off_source_id=_OWN_SCANNED,
            concept=CONCEPT,
            **pair,
            **_FOUR,
        )
        assert pick(scanned, [], rows) == service.Fallback()


async def test_a_refresh_clears_a_pick_by_concept_from_a_food_with_its_own_four_off_numbers(
    bare: RealDb,
) -> None:
    doc = off_doc("Cheddar")
    copy(bare, [(_CONCEPT_ROW, doc, CHEESE_CONCEPT, 5)])
    food = await _make(
        "Cheese",
        off_source_id=_OWN_SCANNED,
        nutrition_source="openfoodfacts",
        calories=200,
        protein_g=10,
        carbs_g=10,
        fat_g=10,
    )
    _concept(bare, food)
    _store_off(bare, food, _CONCEPT_ROW, doc)
    assert (await _effective(food.id)).food.calories == 410
    await _refresh_fallback(food.id)
    assert _stored(bare, food) == (None, None, None)
    eff = await _effective(food.id)
    assert eff.source != "fallback"
    assert eff.food.calories == 200


# ---- step 2: the row of the concept the closest name picks


def test_the_closest_name_wins_then_the_higher_score_then_the_newest_then_the_lowest_code() -> (
    None
):
    food = plain(concept=CONCEPT)
    # The closest name beats a better score: milk, not a yogurt of a better grade.
    good = off_row("0000000000005", off_doc("A", grade="a", nova=1), similarity=0.1)
    near = off_row("0000000000004", off_doc("B", grade="e", nova=4), similarity=0.9)
    assert pick(food, [], [good, near]).off_code == "0000000000004"
    # Equal names: the higher score.
    poor = off_row("0000000000003", off_doc("C", grade="e", nova=4), similarity=0.8)
    fine = off_row("0000000000006", off_doc("D", grade="a", nova=1), similarity=0.8)
    assert pick(food, [], [poor, fine]).off_code == "0000000000006"
    # Equal names and scores: the newest change.
    old = off_row("0000000000002", off_doc("E", grade="a", nova=1), modified=1)
    new = off_row("0000000000008", off_doc("F", grade="a", nova=1), modified=2)
    assert pick(food, [], [old, new]).off_code == "0000000000008"
    # Equal changes: the lowest code.
    low = off_row("0000000000001", off_doc("G", grade="a", nova=1))
    high = off_row("0000000000009", off_doc("H", grade="a", nova=1))
    assert pick(food, [], [high, low]).off_code == "0000000000001"


def test_a_row_with_no_score_comes_after_every_row_with_one() -> None:
    food = plain(concept=CONCEPT)
    scored = off_row(
        "0000000000009", off_doc("Poor", grade="e", nova=4), similarity=0.9
    )
    unscored = off_row("0000000000001", off_doc("Unknown"), similarity=0.9)
    assert pick(food, [], [unscored, scored]).off_code == "0000000000009"
    assert pick(food, [], [unscored]).off_code == "0000000000001"


def test_the_household_s_score_default_decides_between_close_rows() -> None:
    food = plain(concept=CONCEPT)
    processed = off_row("0000000000001", off_doc("Processed", grade="a", nova=4))
    plainer = off_row("0000000000002", off_doc("Plain", grade="c", nova=1))
    assert pick(food, [], [processed, plainer], BALANCED).off_code == plainer.code
    assert pick(food, [], [processed, plainer], HEALTH_FIRST).off_code == processed.code


def test_only_rows_of_the_foods_concept_that_qualify_are_picked() -> None:
    food = plain(concept=CONCEPT)
    rows = [
        off_row("0000000000001", concept="en:butter"),
        off_row("0000000000002", concept=None),
        off_row("0000000000003", off_doc(per_100={"fat_100g": None})),
        off_row("0000000000004", {**off_doc(), "obsolete": "1"}),
        off_row("0000000000005", {**off_doc(), "obsolete": "true"}),
        off_row("0000000000006"),
    ]
    assert pick(food, [], rows).off_code == "0000000000006"
    assert pick(food, [], rows[:-1]) == service.Fallback()


def test_a_food_with_no_concept_and_no_own_product_picks_nothing_and_changes_nothing() -> (
    None
):
    assert pick(plain(), [], [off_row(concept=None)]) == service.Fallback()
    kept = off_doc("Kept")
    held = plain(fallback_off_code="0000000000001", fallback_document=kept)
    assert pick(held, [], [off_row("0000000000002")]) == service.Fallback(
        off_code="0000000000001", off=kept
    )


# ---- step 2: which row of the ingredient a food reads (the rule's limits)
#
# ``pick_from_ingredient`` over the rows an ingredient's search found. Each limit is
# shown from both sides: the row (or rows) on the edge stays, one step past it goes, and
# the answer differs.

FIRST = "0000000000001"
BASE_FIRST = "0000000000101"


def ingredient_row(
    code: str,
    kcal: float,
    *,
    macros: tuple[float, float, float] = (1, 1, 1),
    name: float = 0.5,
    named: float = 0.0,
    modified: int = 100,
) -> service.OffRow:
    """A row with these four figures per 100; ``name`` is its similarity to the food's
    name and ``named`` to the ingredient's."""
    protein, carbs, fat = macros
    per_100 = {
        "energy-kcal_100g": kcal,
        "proteins_100g": protein,
        "carbohydrates_100g": carbs,
        "fat_100g": fat,
    }
    row = off_row(
        code,
        off_doc("Row " + code, per_100=per_100),
        similarity=name,
        modified=modified,
    )
    return replace(row, ingredient_similarity=named)


def base_rows(
    kcal: float, count: int = 3, *, macros: tuple[float, float, float] = (1, 1, 1)
) -> list[service.OffRow]:
    """``count`` ordinary rows of the ingredient, all alike, codes from BASE_FIRST up."""
    return [
        ingredient_row(f"{100 + n:013d}", kcal, macros=macros)
        for n in range(1, count + 1)
    ]


def zero_rows(count: int, *, name: float = 0.9) -> list[service.OffRow]:
    return [
        ingredient_row(f"{n:013d}", 0, macros=(0, 0, 0), name=name)
        for n in range(1, count + 1)
    ]


def chosen_of_ingredient(rows: Sequence[service.OffRow]) -> str | None:
    got = service.pick_from_ingredient(rows, BALANCED)
    return None if got is None else got.code


@pytest.mark.parametrize(
    ("macros", "possible"),
    [
        ((40, 30, 31), True),
        ((27.6, 36.7, 36.7), True),
        ((0, 0, 101), True),
        ((40, 30, 31.1), False),
        ((0, 0, 101.1), False),
    ],
    ids=["101 g", "101 g as a float sum", "all fat", "101.1 g", "all fat, 101.1 g"],
)
def test_a_row_of_more_than_101_g_of_protein_carbs_and_fat_is_no_row(
    macros: tuple[float, float, float], possible: bool
) -> None:
    row = ingredient_row(FIRST, 100, macros=macros, name=0.9)
    assert chosen_of_ingredient([row, *base_rows(100)]) == (
        FIRST if possible else BASE_FIRST
    )


@pytest.mark.parametrize(("kcal", "possible"), [(910, True), (910.1, False)])
def test_a_row_of_more_than_910_kcal_is_no_row(kcal: float, possible: bool) -> None:
    fat = (0, 0, 100)
    row = ingredient_row(FIRST, kcal, macros=fat, name=0.9)
    rows = [row, *base_rows(900, macros=fat)]
    assert chosen_of_ingredient(rows) == (FIRST if possible else BASE_FIRST)


@pytest.mark.parametrize(
    ("kcal", "macros", "possible"),
    [
        (0, (5, 3, 2), True),
        (0, (5, 3, 2.1), False),
        (0.1, (5, 3, 2.1), True),
        (0, (0, 0, 0), True),
    ],
    ids=["10 g", "10.1 g", "0.1 kcal and 10.1 g", "0 kcal and none"],
)
def test_a_row_of_no_energy_beside_more_than_10_g_of_macros_is_no_row(
    kcal: float, macros: tuple[float, float, float], possible: bool
) -> None:
    row = ingredient_row(FIRST, kcal, macros=macros, name=0.9)
    assert chosen_of_ingredient([row, *base_rows(10)]) == (
        FIRST if possible else BASE_FIRST
    )


@pytest.mark.parametrize(("protein", "possible"), [(-0.1, False), (-0.04, True)])
def test_a_negative_figure_is_no_row_unless_it_rounds_to_zero(
    protein: float, possible: bool
) -> None:
    row = ingredient_row(FIRST, 100, macros=(protein, 1, 1), name=0.9)
    assert chosen_of_ingredient([row, *base_rows(100)]) == (
        FIRST if possible else BASE_FIRST
    )


def test_the_median_and_the_count_are_of_the_rows_that_can_be_a_food_s() -> None:
    impossible = [ingredient_row(f"{n:013d}", 950, name=0.9) for n in range(1, 4)]
    assert chosen_of_ingredient([*impossible, *base_rows(100)]) == BASE_FIRST
    # three rows, one of them impossible, are two
    assert chosen_of_ingredient([*impossible[:1], *base_rows(100, 2)]) is None
    assert chosen_of_ingredient([*impossible[:1], *base_rows(100, 3)]) == BASE_FIRST


@pytest.mark.parametrize(
    ("count", "picked"), [(3, True), (2, False), (1, False), (0, False)]
)
def test_fewer_than_three_rows_give_no_pick(count: int, picked: bool) -> None:
    assert chosen_of_ingredient(base_rows(100, count)) == (
        BASE_FIRST if picked else None
    )


def real_rows(
    kcals: Sequence[float], *, named: Sequence[float] | None = None
) -> list[service.OffRow]:
    """Rows of these energies, codes from BASE_FIRST up, each as close to the ingredient
    as ``named`` says (every one 0.5 when it is left out)."""
    return [
        ingredient_row(
            f"{100 + n:013d}", kcal, named=0.5 if named is None else named[n - 1]
        )
        for n, kcal in enumerate(kcals, 1)
    ]


@pytest.mark.parametrize(
    ("zeros", "picked"),
    [(4, "0000000000102"), (3, BASE_FIRST)],
    ids=["half", "under half"],
)
def test_the_zeros_go_when_at_least_half_of_the_rows_left_are_all_zero(
    zeros: int, picked: str
) -> None:
    rows = [*zero_rows(zeros), *real_rows([100, 200, 300, 400])]
    assert chosen_of_ingredient(rows) == picked


@pytest.mark.parametrize(
    ("zeros", "high", "picked"),
    [(49, 25, BASE_FIRST), (50, 24, BASE_FIRST)],
    ids=["49 of 99", "50 of 99"],
)
def test_the_half_is_exact_in_a_large_ingredient(
    zeros: int, high: int, picked: str
) -> None:
    """One zero row short of half of 99 rows keeps the zeros (their median is the
    first real row's 100 kcal); half of them or more drops them (the median is then
    the 100 of a row that is as near as the 200s). A share of 49 in 100 or 51 in 100
    would pick a zero row or none."""
    reals = [100] * 25 + [200] * high
    rows = [*zero_rows(zeros), *real_rows(reals)]
    assert len(rows) == 99
    assert chosen_of_ingredient(rows) == picked


def test_the_share_of_zeros_is_of_the_rows_that_can_be_a_food_s() -> None:
    impossible = [ingredient_row(f"{n:013d}", 950) for n in range(11, 13)]
    rows = [*zero_rows(4), *real_rows([100, 200, 300, 400]), *impossible]
    # four of eight, not four of ten
    assert chosen_of_ingredient(rows) == "0000000000102"


@pytest.mark.parametrize(
    ("zeros", "goes"), [(5, True), (6, False)], ids=["1 in 10", "1 in 11"]
)
def test_the_zeros_go_when_at_least_one_row_in_ten_is_named_like_the_ingredient(
    zeros: int, goes: bool
) -> None:
    rows = [
        *zero_rows(zeros),
        *real_rows([100] * 5, named=[0.5, 0, 0, 0, 0]),
    ]
    assert chosen_of_ingredient(rows) == (BASE_FIRST if goes else FIRST)


@pytest.mark.parametrize(
    ("similarity", "kcal", "goes"),
    [
        (0.3, 20, True),
        (0.29, 20, False),
        (0.3, 19.9, False),
        (1.0, 20.1, True),
    ],
    ids=["0.3 and 20 kcal", "0.29", "19.9 kcal", "1 and 20.1 kcal"],
)
def test_a_row_is_named_like_the_ingredient_from_a_similarity_of_0_3_and_20_kcal(
    similarity: float, kcal: float, goes: bool
) -> None:
    others = [ingredient_row(f"{100 + n:013d}", 20) for n in range(2, 6)]
    named = ingredient_row(BASE_FIRST, kcal, named=similarity)
    assert chosen_of_ingredient([*zero_rows(5), named, *others]) == (
        BASE_FIRST if goes else FIRST
    )


@pytest.mark.parametrize(
    ("zeros", "real", "picked"),
    [
        (3, 3, BASE_FIRST),
        (3, 2, None),
        (2, 2, None),
    ],
    ids=["three left", "two left", "four rows, two left"],
)
def test_fewer_than_three_rows_left_after_the_zeros_go_give_no_pick(
    zeros: int, real: int, picked: str | None
) -> None:
    rows = [*zero_rows(zeros), *real_rows([100] * real)]
    assert chosen_of_ingredient(rows) == picked


@pytest.mark.parametrize(
    ("kcal", "near"),
    [(75, True), (75.1, False), (25, True), (24.9, False)],
    ids=["+25", "+25.1", "-25", "-25.1"],
)
def test_the_rows_within_25_kcal_of_the_median_stand_for_the_ingredient(
    kcal: float, near: bool
) -> None:
    row = ingredient_row(FIRST, kcal, name=0.9)
    assert chosen_of_ingredient([row, *base_rows(50)]) == (
        FIRST if near else BASE_FIRST
    )


@pytest.mark.parametrize(
    ("median", "kcal", "near"),
    [
        (100, 130, True),
        (100, 130.1, False),
        (100, 70, True),
        (100, 69.9, False),
        (200, 260, True),
        (200, 260.1, False),
        (200, 140, True),
        (200, 139.9, False),
    ],
)
def test_the_rows_within_30_percent_of_the_median_stand_for_the_ingredient(
    median: float, kcal: float, near: bool
) -> None:
    row = ingredient_row(FIRST, kcal, name=0.9)
    assert chosen_of_ingredient([row, *base_rows(median)]) == (
        FIRST if near else BASE_FIRST
    )


def test_the_median_of_an_even_number_of_rows_is_the_mean_of_the_two_in_the_middle() -> (
    None
):
    # 150 is the median, 45 the reach: no row is that near, so none is picked
    assert chosen_of_ingredient(real_rows([100, 100, 200, 200])) is None
    # 125 is the median, 37.5 the reach: all four are near
    assert chosen_of_ingredient(real_rows([100, 100, 150, 150])) == BASE_FIRST


def test_the_pick_does_not_depend_on_the_order_of_the_rows() -> None:
    rows = [
        *zero_rows(3),
        *real_rows([100, 110, 120], named=[0.5, 0.5, 0.5]),
        ingredient_row("0000000000009", 950),
    ]
    assert {
        chosen_of_ingredient(list(order)) for order in itertools.permutations(rows)
    } == {BASE_FIRST}


def test_a_row_that_cannot_be_read_is_not_a_row_of_the_ingredient() -> None:
    short = off_row(
        "0000000000009", off_doc(per_100={"fat_100g": None}), similarity=0.99
    )
    assert chosen_of_ingredient([short, *base_rows(100)]) == BASE_FIRST
    assert chosen_of_ingredient([short, *base_rows(100, 2)]) is None


def test_a_row_found_by_its_code_and_by_the_search_is_one_row_of_the_ingredient() -> (
    None
):
    """A food that holds a row has it read by its code, and the search finds it again:
    counted twice it would move the median of the ingredient out of reach of the rows
    that stand for it."""
    food = plain(concept=CONCEPT)
    low = ingredient_row(BASE_FIRST, 40, name=0.9)
    by_code = replace(low, similarity=0.0)
    others = [
        ingredient_row("0000000000102", 200),
        ingredient_row("0000000000103", 200),
    ]
    got = pick(food, [], [by_code, low, *others], company=False)
    assert got.off_code == "0000000000102"


def test_a_food_s_own_barcode_row_is_read_whatever_its_figures() -> None:
    food = plain(off_source_id="0123456789012", nutrition_source="openfoodfacts")
    impossible = off_doc(
        "Own", per_100={"energy-kcal_100g": 950, "proteins_100g": 90, "fat_100g": 90}
    )
    assert pick(food, [], [off_row("0123456789012", impossible)]) == service.Fallback(
        off_code="0123456789012", off=impossible
    )


# ---- a held pick follows the same rule only to let go of an impossible row


def held_food(code: str = FIRST, document: Mapping[str, Any] | None = None) -> Food:
    return plain(
        concept=CONCEPT,
        fallback_off_code=code,
        fallback_document=dict(document if document is not None else off_doc("Kept")),
    )


def test_a_held_row_that_became_impossible_is_chosen_again() -> None:
    now = ingredient_row(FIRST, 950, name=0.99)
    got = pick(held_food(), [], [now, *base_rows(100)], company=False)
    assert got.off_code == BASE_FIRST


def test_a_held_row_that_became_impossible_with_no_other_row_keeps_the_last_numbers() -> (
    None
):
    kept = off_doc("Kept")
    now = ingredient_row(FIRST, 950, name=0.99)
    for others in (0, 1, 2):
        got = pick(
            held_food(document=kept), [], [now, *base_rows(100, others)], company=False
        )
        assert got == service.Fallback(off_code=FIRST, off=kept), others


def test_a_held_row_of_a_food_with_no_concept_that_became_impossible_keeps_the_last_numbers() -> (
    None
):
    kept = off_doc("Kept")
    food = plain(fallback_off_code=FIRST, fallback_document=kept)
    now = ingredient_row(FIRST, 950)
    assert pick(food, [], [now], company=False) == service.Fallback(
        off_code=FIRST, off=kept
    )


def test_a_held_row_stays_when_the_median_moves_away_from_it() -> None:
    held = ingredient_row(FIRST, 400, name=0.1)
    others = base_rows(100)
    # as a new pick it is out of reach of the median of 100: the others are chosen ...
    assert chosen_of_ingredient([held, *others]) == BASE_FIRST
    # ... and held, it stays the row it is, as the copy holds it now
    got = pick(held_food(), [], [held, *others], company=False)
    assert got == service.Fallback(off_code=FIRST, off=dict(held.document))


def test_a_held_row_that_is_possible_stays_whatever_better_row_there_is() -> None:
    held = ingredient_row(FIRST, 100, name=0.1)
    better = ingredient_row("0000000000050", 100, name=0.99)
    got = pick(held_food(), [], [held, better, *base_rows(100)], company=False)
    assert got.off_code == FIRST


# ---- a stored pick stays


def test_a_stored_row_that_still_qualifies_in_the_same_concept_is_kept() -> None:
    """The pick stays the row it is, whatever better one appears; its document is the
    row's as the copy holds it now, so a change of the row reaches the food."""
    kept = off_doc("Kept")
    food = plain(
        concept=CONCEPT, fallback_off_code="0000000000001", fallback_document=kept
    )
    stored = off_row("0000000000001", off_doc("Kept, newer", grade="e", nova=4))
    better = off_row("0000000000002", off_doc("Better", grade="a", nova=1))
    assert pick(food, [], [better, stored]) == service.Fallback(
        off_code="0000000000001", off=dict(stored.document)
    )
    # unchanged, it is the document the food holds
    same = off_row("0000000000001", kept)
    assert pick(food, [], [better, same]) == service.Fallback(
        off_code="0000000000001", off=kept
    )


def test_a_stored_row_of_a_food_with_no_concept_follows_the_row_while_it_qualifies() -> (
    None
):
    kept = off_doc("Kept")
    held = plain(fallback_off_code="0000000000001", fallback_document=kept)
    newer = off_row("0000000000001", off_doc("Kept, newer"))
    assert pick(held, [], [newer]) == service.Fallback(
        off_code="0000000000001", off=dict(newer.document)
    )
    # once the row stops qualifying, or is gone, the food keeps what it held
    short = off_row("0000000000001", off_doc(per_100={"fat_100g": None}))
    assert pick(held, [], [short]) == service.Fallback(
        off_code="0000000000001", off=kept
    )
    assert pick(held, [], []) == service.Fallback(off_code="0000000000001", off=kept)


def stopped_stored_row(kind: str) -> service.OffRow | None:
    """The row a food's stored pick names, as it is once it no longer qualifies."""
    if kind == "lost a macro":
        return off_row("0000000000001", off_doc(per_100={"fat_100g": None}))
    if kind == "obsolete":
        return off_row("0000000000001", {**off_doc(), "obsolete": True})
    if kind == "other concept":
        return off_row("0000000000001", concept="en:butter")
    assert kind == "gone"
    return None


@pytest.mark.parametrize("kind", ["lost a macro", "obsolete", "other concept", "gone"])
def test_a_stored_row_that_stopped_qualifying_gives_way_to_the_best_candidate(
    kind: str,
) -> None:
    stored_row = stopped_stored_row(kind)
    food = plain(
        concept=CONCEPT,
        fallback_off_code="0000000000001",
        fallback_document=off_doc("Kept"),
    )
    candidate = off_row("0000000000002", off_doc("New"))
    rows = [candidate] if stored_row is None else [stored_row, candidate]
    assert pick(food, [], rows) == service.Fallback(
        off_code="0000000000002", off=dict(candidate.document)
    )


def test_a_stored_pick_stays_when_nothing_else_qualifies() -> None:
    kept = off_doc("Kept")
    food = plain(
        concept=CONCEPT, fallback_off_code="0000000000001", fallback_document=kept
    )
    gone = off_row("0000000000001", {**off_doc(), "obsolete": True})
    assert pick(food, [], [gone]) == service.Fallback(
        off_code="0000000000001", off=kept
    )
    assert pick(food, [], []) == service.Fallback(off_code="0000000000001", off=kept)


# ---- what the document keeps


def test_the_document_picked_reads_back_with_the_numbers_of_the_row() -> None:
    doc = off_doc("Round trip", grade="b", nova=2, per_100={"energy-kcal_100g": 123.4})
    food = plain(concept=CONCEPT)
    got = pick(food, [], [off_row("0000000000001", doc)])
    assert got.off is not None
    read = food_source.off_fallback_row(got.off, "0000000000001")
    assert read is not None
    numbers = service.off_fallback_numbers(read)
    assert numbers is not None
    assert (numbers["calories"], numbers["protein_g"]) == (123.4, 25)


# ---- what an OFF row has to have


@pytest.mark.parametrize(
    ("value", "qualifies"),
    [
        (12, True),
        (0, True),
        ("12", True),
        ("12 g", True),
        ("+12", True),
        (-3, False),
        ("-3", False),
        ("", False),
        ("abc", False),
        (None, False),
        (True, False),
        ([1], False),
        ({"a": 1}, False),
        ("1e999", False),
        (float("inf"), False),
        (float("nan"), False),
        (10**400, False),
    ],
    ids=repr,
)
def test_a_per_100_macro_qualifies_as_a_lookup_reads_it(
    value: Any, qualifies: bool
) -> None:
    doc = off_doc(per_100={"proteins_100g": value})
    built = food_source.off_fallback_row(doc, "0000000000001")
    if built is None:
        assert not qualifies
        return
    candidate = service.OffRow("0000000000001", doc, built, 0.5, 1, CONCEPT)
    assert service.off_row_qualifies(candidate) is qualifies


@pytest.mark.parametrize(
    ("marker", "obsolete"),
    [
        (True, True),
        (1, True),
        ("on", True),
        ("On", True),
        ("1", True),
        ("true", True),
        ("TRUE", True),
        (False, False),
        (0, False),
        ("", False),
        ("off", False),
        (None, False),
        (2, False),
        (1.0, False),
    ],
    ids=repr,
)
def test_obsolete_is_true_one_on_or_true(marker: Any, obsolete: bool) -> None:
    assert service.off_obsolete({**off_doc(), "obsolete": marker}) is obsolete
    assert service.off_obsolete(off_doc()) is False


# ---- the writes that keep a plain food's stored fallback right (a real database)
#
# The writes that keep a plain food's stored fallback right, on a real database.
#
# A plain food with no numbers of its own reads a fallback: the product filed under it
# that was bought last, else an Open Food Facts row. ``refresh_fallback`` chooses it; here
# each write that can change the choice (a put-away, a usual set or cleared, a product
# made, filed, unfiled or archived, a typed nutrient, a merge, an undo) is shown to leave
# the stored choice right, in the lock order every write takes foods in, without reading
# a half-filled copy of Open Food Facts as the whole.


EVENT_MACROS = {"calories": 400, "protein_g": 20, "carbs_g": 2, "fat_g": 30}


@pytest.fixture
def events_db(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    real_db.execute("update public.household_members set agents_can_delete = true")
    return real_db


async def _make_event_food(name: str, **fields: Any) -> service.Food:
    fields.setdefault("nutrition_source", "manual" if "calories" in fields else None)
    food = new_food(HH, "food", name, **fields)
    return await _foods(lambda s: service.insert_food(s, food))


async def _event_product(plain: service.Food, name: str, **over: Any) -> service.Food:
    """A product of the plain food with all four macros unless said otherwise."""
    return await _make_event_food(
        name, generic_food_id=plain.id, **{**EVENT_MACROS, **over}
    )


async def _event_pair(
    plain_first: bool, real: RealDb
) -> tuple[service.Food, service.Food]:
    """A plain food and a product of it whose ids sort the way asked."""
    for n in range(200):
        plain = await _make_event_food(f"Eggs {n} {plain_first}")
        product = await _event_product(plain, f"Kirkland eggs {n} {plain_first}")
        if (plain.id < product.id) is plain_first:
            return plain, product
    raise AssertionError("no pair of ids sorted the way asked")  # pragma: no cover


def _event_stored(
    real: RealDb, food: service.Food
) -> tuple[str | None, str | None, Any]:
    """The three fallback columns."""
    row = real.rows(
        "select fallback_product_id::text, fallback_off_code, fallback_off "
        "from public.foods where id = %s",
        (food.id,),
    )[0]
    return row[0], row[1], row[2]


def _pick(real: RealDb, food: service.Food) -> str | None:
    return _event_stored(real, food)[0]


def _off_doc(name: str = "Cheddar") -> dict[str, Any]:
    return {
        "product_name": name,
        "nutriments": {
            "energy-kcal_100g": 410,
            "proteins_100g": 25,
            "carbohydrates_100g": 1.3,
            "fat_100g": 33,
        },
    }


def _copy(
    real: RealDb,
    rows: Sequence[tuple[str, dict[str, Any], str | None]],
    *,
    company: bool = True,
) -> None:
    """Replace the Open Food Facts copy with these ``(code, document, concept)`` (all
    changed at 1) and the rows that fill each ingredient up to three (``_company``)
    unless ``company`` is off."""
    timed: list[Row] = [(code, doc, concept, 1) for code, doc, concept in rows]
    timed += _company(timed) if company else []
    real.execute("truncate public.off_products, public.off_import_seen")
    for code, document, concept, modified in timed:
        real.execute(
            "insert into public.off_products (code, product, last_modified_t, concept) "
            "values (%s, %s::jsonb, %s, %s)",
            (code, json.dumps(document), modified, concept),
        )
    real.execute(
        "insert into public.off_sync_state (id, region, ready, row_count) "
        "values (1, 'us', true, %s) on conflict (id) do update set ready = true, "
        "row_count = excluded.row_count",
        (len(timed),),
    )


class _Locks:
    """Every ``lock_foods`` a transaction makes, in order."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[dict[str, str]] = []
        original = FoodsStore.lock_foods
        calls = self.calls

        async def traced(
            store: FoodsStore, household_id: str, modes: Mapping[str, Any]
        ) -> dict[str, bool]:
            calls.append(dict(modes))
            return await original(store, household_id, modes)

        monkeypatch.setattr(FoodsStore, "lock_foods", traced)

    def problems(self, own: Collection[str] = ()) -> list[str]:
        """What breaks the one lock order: a food taken after one with a higher id, or
        taken again in a stronger mode than it was first held in. A food the
        transaction inserted itself (``own``) is left out: no other transaction can see
        it before the commit, so taking it late cannot wait on anyone."""
        strength = {"key share": 0, "no key update": 1, "update": 2}
        held: dict[str, str] = {}
        found: list[str] = []
        for number, modes in enumerate(self.calls):
            for food_id in sorted(modes, key=lambda i: uuid.UUID(i).int):
                if food_id in own:
                    continue
                mode = modes[food_id]
                if food_id in held:
                    if strength[mode] > strength[held[food_id]]:
                        found.append(f"call {number}: {food_id} raised to {mode}")
                    continue
                later = [h for h in held if uuid.UUID(h).int > uuid.UUID(food_id).int]
                if later:
                    found.append(f"call {number}: {food_id} taken after {later[0]}")
                held[food_id] = mode
        return found


def _made_by(result: Any) -> set[str]:
    """The id of the food an event inserted, when it returns it."""
    return {result.id} if isinstance(result, service.Food) else set()


# ---------------------------------------------------------------------------
# A put-away


async def _put_away_lines(
    real: RealDb, products: Sequence[tuple[service.Food, service.Food]]
) -> list[str]:
    """One grocery line per ``(plain food, product)``, each to be put away as that
    product. Returns the line ids."""
    lines: list[str] = []
    for plain, _product_row in products:
        line = str(uuid.uuid4())
        real.execute(
            "insert into public.grocery_lines (id, household_id, store_id, "
            "section_id, kind, display_name, amount, unit, food_id, source) "
            "select %s, %s, %s, id, 'food', %s, 1, 'each', %s, 'manual' "
            "from public.grocery_sections where store_id = %s and is_other",
            (line, HH, KITCHEN_STORE, plain.name, plain.id, KITCHEN_STORE),
        )
        lines.append(line)
    return lines


async def _put_away(
    lines: Sequence[str], products: Sequence[tuple[service.Food, service.Food]]
) -> None:
    await kitchen_service.put_away_lines(
        ME,
        HH,
        lines,
        location_id=FRIDGE,
        choices={
            line: kitchen_service.LineChoice(product_food_id=product.id)
            for line, (_plain, product) in zip(lines, products, strict=True)
        },
        restocked_on=None,
    )


async def test_a_put_away_of_a_new_product_makes_it_its_foods_fallback(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = await _make_event_food("Fresh eggs")
    old = await _event_product(plain, "Old eggs")
    new = await _event_product(plain, "New eggs", calories=410)
    assert _pick(kitchen, plain) is None
    told: list[list[str]] = []

    async def follow(_actor: object, _household: str, ids: Any) -> None:
        told.append(sorted(ids))

    monkeypatch.setattr(recipe_follow, "_follow", follow)
    first = await _put_away_lines(kitchen, [(plain, old)])
    await _put_away(first, [(plain, old)])
    assert _pick(kitchen, plain) == old.id
    # The recipes that read the plain food follow the put-away that changed its pick.
    assert told == [[plain.id]]
    second = await _put_away_lines(kitchen, [(plain, new)])
    await _put_away(second, [(plain, new)])
    assert _pick(kitchen, plain) == new.id
    eff = await _foods(lambda s: service.effective_foods_by_ids(s, HH, [plain.id]))
    assert (eff[plain.id].source, eff[plain.id].food.calories) == ("fallback", 410)


async def test_a_put_away_that_fails_leaves_the_fallback_as_it_was(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = await _make_event_food("Fresh eggs")
    product = await _event_product(plain, "New eggs")
    (line,) = await _put_away_lines(kitchen, [(plain, product)])

    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("the refresh failed")

    monkeypatch.setattr(service, "refresh_fallback", broken)
    with pytest.raises(RuntimeError, match="the refresh failed"):
        await _put_away([line], [(plain, product)])
    assert _pick(kitchen, plain) is None
    # nothing of the put-away stands: the stock, its ledger and the line
    assert kitchen.scalar("select count(*) from public.fridge_items") == 0
    assert kitchen.scalar("select count(*) from public.stock_movements") == 0
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 1


class _CountedEvent:
    """What a transaction sends while it is open here."""

    def __init__(self, tx: Any) -> None:
        self.statements: list[str] = []
        self._connection = tx.connection
        self._send = tx.connection.execute

    def __enter__(self) -> _CountedEvent:
        send = self._send

        async def counting(query: Any, params: Any = None, **kw: Any) -> Any:
            self.statements.append(
                query if isinstance(query, str) else query.as_string(None)
            )
            return await send(query, params, **kw)

        self._connection.execute = counting
        return self

    def __exit__(self, *_: object) -> None:
        del self._connection.execute


async def test_a_put_away_of_fifty_lines_refreshes_every_plain_food_in_one_batch(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    pairs: list[tuple[service.Food, service.Food]] = []
    for n in range(25):
        plain = await _make_event_food(f"Plain {n}")
        pairs.append((plain, await _event_product(plain, f"Brand {n} a")))
        pairs.append((plain, await _event_product(plain, f"Brand {n} b")))
    lines = await _put_away_lines(kitchen, pairs)
    assert len(lines) == 50
    refreshes: list[list[str]] = []
    original = service.refresh_for_event

    async def counted(store: FoodsStore, household_id: str, ids: Any) -> None:
        with _CountedEvent(store.tx) as sent:
            await original(store, household_id, ids)
        refreshes.append(sent.statements)

    monkeypatch.setattr(service, "refresh_for_event", counted)
    started = time.perf_counter()
    await _put_away(lines, pairs)
    took = time.perf_counter() - started
    # One refresh for the whole put-away, a fixed handful of statements whatever the
    # number of plain foods: one read of the foods and their products, the purchases,
    # the copy's rows and the writes. Besides those, its locks (the put-away already
    # holds every one of the foods, so these only ask again): one statement per run of
    # foods held in one mode, never more than one per food.
    assert len(refreshes) == 1
    others = [x for x in refreshes[0] if not _is_food_lock(x)]
    locks = [x for x in refreshes[0] if _is_food_lock(x)]
    assert len(others) <= 10, others
    assert len(locks) <= 25 + 50 + 25, locks
    assert took < 30
    print(
        f"put-away of 50 lines: {took:.2f}s, refresh statements: {len(others)} "
        f"and {len(locks)} locks"
    )
    plains = [plain for plain, _ in pairs[::2]]
    bought = {
        plain.id: {p.id for q, p in pairs if q.id == plain.id} for plain in plains
    }
    for plain in plains:
        assert _pick(kitchen, plain) in bought[plain.id]
    # the stored picks are what a full refresh would choose: it changes none
    assert await _foods(lambda s: service.refresh_fallback(s, HH, list(bought))) == []


@pytest.mark.parametrize(
    "plain_first", [True, False], ids=["plain<product", "product<plain"]
)
async def test_a_put_away_takes_the_plain_foods_in_its_first_lock_step(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch, plain_first: bool
) -> None:
    pair = await _event_pair(plain_first, kitchen)
    (line,) = await _put_away_lines(kitchen, [pair])
    locks = _Locks(monkeypatch)
    await _put_away([line], [pair])
    assert locks.problems() == []
    first = locks.calls[0]
    assert first[pair[0].id] == "no key update"
    assert first[pair[1].id] == "key share"
    # and a write that holds both foods, taken in id order, while the put-away asks
    # for them: the put-away waits for it and finishes, in either order of ids
    (again,) = await _put_away_lines(kitchen, [pair])
    held = asyncio.Event()

    async def other() -> None:
        async with run(ME) as tx:
            await FoodsStore(tx).lock_foods(
                HH, {pair[0].id: "no key update", pair[1].id: "no key update"}
            )
            held.set()
            await asyncio.sleep(0.5)

    async def mine() -> None:
        await held.wait()
        await _put_away([again], [pair])

    async with asyncio.timeout(60):
        await asyncio.gather(other(), mine())
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 0


# ---------------------------------------------------------------------------
# The other events, and the one lock order


async def _usual_set(
    store: FoodsStore, plain: service.Food, product: service.Food
) -> Any:
    return await service.set_usual_product(store, HH, plain.id, product.id, None, None)


async def _usual_cleared(
    store: FoodsStore, plain: service.Food, _p: service.Food
) -> Any:
    await service.set_usual_product(store, HH, plain.id, _p.id, None, None)
    return await service.set_usual_product(store, HH, plain.id, None, None, None)


async def _usual_removed(
    store: FoodsStore, plain: service.Food, _p: service.Food
) -> Any:
    return await service.remove_usual(store, HH, plain.id)


async def _product_archived(
    store: FoodsStore, _plain: service.Food, product: service.Food
) -> Any:
    return await service.update_food(store, HH, product.id, FoodPatch(archived=True))


async def _plain_archived(
    store: FoodsStore, plain: service.Food, _p: service.Food
) -> Any:
    return await service.update_food(store, HH, plain.id, FoodPatch(archived=True))


async def _product_edited(
    store: FoodsStore, _plain: service.Food, product: service.Food
) -> Any:
    return await service.update_food(store, HH, product.id, FoodPatch(calories=111))


async def _product_unfiled(
    store: FoodsStore, _plain: service.Food, product: service.Food
) -> Any:
    return await service.link_product(store, HH, product.id, None)


async def _product_filed(
    store: FoodsStore, plain: service.Food, _p: service.Food
) -> Any:
    other = await service.insert_food(
        store,
        new_food(
            HH,
            "food",
            f"Loose {uuid.uuid4()}",
            **EVENT_MACROS,
            nutrition_source="manual",
        ),
    )
    return await service.link_product(store, HH, other.id, plain.id)


async def _product_made(
    store: FoodsStore, plain: service.Food, _p: service.Food
) -> Any:
    return await service.create_product(store, HH, plain.id, "Made", dict(EVENT_MACROS))


async def _typed_numbers(
    store: FoodsStore, plain: service.Food, _p: service.Food
) -> Any:
    return await service.update_food(store, HH, plain.id, FoodPatch(**EVENT_MACROS))


async def _saved_archive(
    store: FoodsStore, _plain: service.Food, product: service.Food
) -> Any:
    return await service.archive_saved_foods(store, HH, [product.id])


async def _nobody_told(_event: Any) -> None:
    return None


async def _saved_delete(
    store: FoodsStore, _plain: service.Food, product: service.Food
) -> Any:
    """The recipes' bulk delete, which archives the foods it names with the recipes
    it names (it refuses a selection of no recipe)."""
    recipe = str(uuid.uuid4())
    await store.tx.execute(
        "insert into public.recipes (id, household_id, creator_id, name, "
        "yield_portions, verification) values (%s, %s, %s, 'Delete me', 1, 'verified')",
        (recipe, HH, OWNER_ID),
    )
    return await recipes_service.delete_saved_items(
        ME, HH, [product.id], [recipe], OWNER_ID, True, _nobody_told
    )


async def _usual_by_hand(
    store: FoodsStore, plain: service.Food, _p: service.Food
) -> Any:
    entry = service.ByHand(
        name=plain.name,
        basis="per_100g",
        serving_amount=None,
        serving_unit=None,
        calories=400,
        protein_g=20,
        carbs_g=2,
        fat_g=30,
        barcode=None,
        purchase=None,
        created_by=None,
    )
    return await service.add_usual_by_hand(store, HH, entry, None)


EVENTS: dict[
    str, Callable[[FoodsStore, service.Food, service.Food], Awaitable[Any]]
] = {
    "set the usual": _usual_set,
    "clear the usual": _usual_cleared,
    "remove the usual": _usual_removed,
    "archive a product": _product_archived,
    "archive the plain food": _plain_archived,
    "edit a product's number": _product_edited,
    "unfile a product": _product_unfiled,
    "file a product": _product_filed,
    "make a product": _product_made,
    "type numbers on the food": _typed_numbers,
    "bulk archive": _saved_archive,
    "the recipes' bulk delete": _saved_delete,
    "add a usual by hand": _usual_by_hand,
}


@pytest.mark.parametrize(
    "plain_first", [True, False], ids=["plain<product", "product<plain"]
)
@pytest.mark.parametrize("event", list(EVENTS))
async def test_every_event_takes_its_plain_foods_in_the_one_lock_order(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch, event: str, plain_first: bool
) -> None:
    plain, product = await _event_pair(plain_first, events_db)
    locks = _Locks(monkeypatch)
    async with run(ME) as tx:
        made = await EVENTS[event](FoodsStore(tx), plain, product)
    assert locks.problems(_made_by(made)) == []


@pytest.mark.parametrize(
    "plain_first", [True, False], ids=["plain<product", "product<plain"]
)
@pytest.mark.parametrize(
    "event",
    [
        "archive a product",
        "set the usual",
        "unfile a product",
        "edit a product's number",
    ],
)
async def test_an_event_and_a_write_taking_both_foods_in_order_do_not_deadlock(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch, event: str, plain_first: bool
) -> None:
    """The red case: the event holds the product and takes the plain food later, while
    a write that takes both in id order holds the plain food and waits for the
    product. Here the event is held right after its first lock step; a write that
    takes both in id order then asks for them, and the event must still finish."""
    plain, product = await _event_pair(plain_first, events_db)
    taken = asyncio.Event()
    calls: list[int] = []
    original = FoodsStore.lock_foods

    async def paused(
        store: FoodsStore, household_id: str, modes: Mapping[str, Any]
    ) -> dict[str, bool]:
        got = await original(store, household_id, modes)
        calls.append(1)
        if len(calls) == 1:
            taken.set()
            await asyncio.sleep(0.5)
        return got

    async def writer() -> None:
        await taken.wait()
        async with run(ME) as tx:
            await original(
                FoodsStore(tx),
                HH,
                {plain.id: "no key update", product.id: "no key update"},
            )

    async def mine() -> None:
        async with run(ME) as tx:
            await EVENTS[event](FoodsStore(tx), plain, product)

    monkeypatch.setattr(FoodsStore, "lock_foods", paused)
    async with asyncio.timeout(60):
        await asyncio.gather(writer(), mine())


async def test_an_edit_that_fails_to_refresh_is_not_saved(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain, product = await _event_pair(True, events_db)

    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("the refresh failed")

    monkeypatch.setattr(service, "refresh_fallback", broken)
    for event in ("edit a product's number", "set the usual", "make a product"):
        with pytest.raises(RuntimeError, match="the refresh failed"):
            async with run(ME) as tx:
                await EVENTS[event](FoodsStore(tx), plain, product)
    assert (
        events_db.scalar(
            "select calories from public.foods where id = %s", (product.id,)
        )
        == 400
    )
    assert (
        events_db.scalar(
            "select usual_product_id from public.foods where id = %s", (plain.id,)
        )
        is None
    )
    assert (
        events_db.scalar(
            "select count(*) from public.foods where generic_food_id = %s", (plain.id,)
        )
        == 1
    )


async def test_each_event_leaves_the_plain_food_with_the_fallback_a_refresh_would_choose(
    events_db: RealDb,
) -> None:
    plain = await _make_event_food("Rice")
    a = await _event_product(plain, "Rice a")
    await _foods(lambda s: service.update_food(s, HH, a.id, FoodPatch(calories=401)))
    assert _pick(events_db, plain) == a.id
    one = {"calories": 1, "protein_g": 1, "carbs_g": 1, "fat_g": 1}
    b = await _foods(lambda s: service.create_product(s, HH, plain.id, "Rice b", one))
    assert _pick(events_db, plain) == b.id  # the newest made, nothing bought
    await _foods(lambda s: service.update_food(s, HH, b.id, FoodPatch(fat_g=None)))
    assert _pick(events_db, plain) == a.id  # b has lost a macro
    await _foods(lambda s: service.link_product(s, HH, a.id, None))
    assert _pick(events_db, plain) is None  # a is no product of it now
    await _foods(lambda s: service.link_product(s, HH, a.id, plain.id))
    assert _pick(events_db, plain) == a.id
    await _foods(lambda s: service.update_food(s, HH, a.id, FoodPatch(archived=True)))
    assert _pick(events_db, plain) is None
    c = await _foods(lambda s: service.create_product(s, HH, plain.id, "Rice c", one))
    assert _pick(events_db, plain) == c.id
    await _foods(
        lambda s: service.update_food(s, HH, plain.id, FoodPatch(**EVENT_MACROS))
    )
    assert _event_stored(events_db, plain) == (
        None,
        None,
        None,
    )  # typed numbers have none
    none = {k: None for k in EVENT_MACROS}
    await _foods(lambda s: service.update_food(s, HH, plain.id, FoodPatch(**none)))
    assert _pick(events_db, plain) == c.id


async def test_filing_a_plain_food_as_a_product_keeps_the_pair_it_held_and_reads_none(
    events_db: RealDb,
) -> None:
    plain = await _make_event_food("Cheese")
    other = await _make_event_food("Cheddar")
    events_db.execute(
        "update public.foods set concept = 'en:cheddar' where id = %s", (other.id,)
    )
    _copy(events_db, [("0000000000002", _off_doc("Cheddar"), "en:cheddar")])
    await _foods(lambda s: service.refresh_fallback(s, HH, [other.id]))
    assert _event_stored(events_db, other)[1] == "0000000000002"
    await _foods(lambda s: service.link_product(s, HH, other.id, plain.id))
    # a product reads no fallback, but the last numbers Open Food Facts gave it stay
    assert _event_stored(events_db, other)[:2] == (None, "0000000000002")
    assert (await _get_food_numbers(other.id))["calories"] is None
    # it has no numbers of its own, so it is no pick for the plain food it joined
    assert _pick(events_db, plain) is None


# ---------------------------------------------------------------------------
# A merge and its undo


async def _third_plain_food(
    real: RealDb,
) -> tuple[service.Food, service.Food, service.Food]:
    """A plain food P holding product X as its fallback; a loose plain food Q with
    no numbers. Merging X (dropped) into Q makes Q a product of P and archives X."""
    p = await _make_event_food("Pasta")
    x = await _event_product(p, "Barilla pasta")
    q = await _make_event_food("Spaghetti")
    assert _pick(real, p) is None
    await _foods(lambda s: service.refresh_fallback(s, HH, [p.id]))
    assert _pick(real, p) == x.id
    return p, x, q


async def _rest(real: RealDb, method: str, path: str, body: Any = None) -> Any:
    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(method, path, json=body)


async def _merge_through(
    real: RealDb, caller: str, keep: service.Food, drop: service.Food
) -> None:
    ids: dict[str, Any] = {"keep_id": keep.id, "drop_id": drop.id}
    if caller == "the agent's tool":
        result = await call_tool(ME, "merge_foods", ids)
        assert result.get("isError") is not True, text(result)
        return
    paths = {
        "the merge route": "/api/v1/foods/merges",
        "the pair route": "/api/v1/foods/pair-merges",
    }
    res = await _rest(real, "POST", paths[caller], ids)
    assert res.status_code == 200, res.text


CALLERS = ["the agent's tool", "the merge route", "the pair route"]


@pytest.mark.parametrize("caller", CALLERS)
async def test_a_merge_refreshes_the_survivor_and_the_third_plain_food_once_it_commits(
    events_db: RealDb, caller: str
) -> None:
    p, x, q = await _third_plain_food(events_db)
    # the survivor takes the dropped food's products: a second pair
    r = await _make_event_food("Rigatoni")
    y = await _event_product(r, "Barilla rigatoni")
    s = await _make_event_food("Penne")
    await _foods(lambda st: service.refresh_fallback(st, HH, [r.id]))
    assert _pick(events_db, r) == y.id
    assert _pick(events_db, s) is None
    # the third plain food: Q (kept) takes the dropped product X, under P
    await _merge_through(events_db, caller, q, x)
    assert (
        events_db.scalar(
            "select generic_food_id::text from public.foods where id = %s", (q.id,)
        )
        == p.id
    )
    assert _pick(events_db, p) == q.id  # was the dropped X, now archived
    # the survivor: S (kept) takes the dropped plain food R and its product Y
    await _merge_through(events_db, caller, s, r)
    assert _pick(events_db, s) == y.id


@pytest.mark.parametrize("caller", CALLERS)
async def test_a_merge_gives_the_survivor_and_the_third_plain_food_their_pick_after_the_commit(
    events_db: RealDb, caller: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Told to the recipes too: the plain foods whose pick changed follow with the
    merged foods."""
    p, x, q = await _third_plain_food(events_db)
    told: list[list[str]] = []

    async def follow(_actor: object, _household: str, ids: Any) -> None:
        told.append(sorted(ids))

    monkeypatch.setattr(recipe_follow, "_follow", follow)
    await _merge_through(events_db, caller, q, x)
    assert told == [sorted({p.id, q.id, x.id})]


async def test_undoing_a_merge_gives_back_the_fallbacks_of_the_foods_it_brings_back(
    events_db: RealDb,
) -> None:
    p, x, q = await _third_plain_food(events_db)
    result = await call_tool(ME, "merge_foods", {"keep_id": q.id, "drop_id": x.id})
    assert result.get("isError") is not True, text(result)
    assert _pick(events_db, p) == q.id
    before = events_db.rows(
        "select id::text, fallback_product_id::text, fallback_off_code from public.foods order by id"
    )
    action = str(
        events_db.scalar(
            "select id::text from public.agent_actions where tool = 'merge_foods'"
        )
    )
    undone = await undo_agent_action(HH, OWNER_ID, action)
    assert undone.status == "undone"
    assert (
        _pick(events_db, p) == x.id
    )  # X is a live product of P again, and the pick is X
    assert (
        events_db.scalar(
            "select generic_food_id from public.foods where id = %s", (q.id,)
        )
        is None
    )
    assert before != events_db.rows(
        "select id::text, fallback_product_id::text, fallback_off_code from public.foods order by id"
    )


async def test_undoing_a_merge_returns_the_survivors_fallback_to_what_it_was(
    events_db: RealDb,
) -> None:
    keep = await _make_event_food("Penne")
    drop = await _make_event_food("Rigatoni")
    product = await _event_product(drop, "Barilla rigatoni")
    await _foods(lambda s: service.refresh_fallback(s, HH, [drop.id]))
    assert _pick(events_db, drop) == product.id
    result = await call_tool(
        ME, "merge_foods", {"keep_id": keep.id, "drop_id": drop.id}
    )
    assert result.get("isError") is not True, text(result)
    assert _pick(events_db, keep) == product.id
    action = str(
        events_db.scalar(
            "select id::text from public.agent_actions where tool = 'merge_foods'"
        )
    )
    assert (await undo_agent_action(HH, OWNER_ID, action)).status == "undone"
    assert _pick(events_db, keep) is None
    assert _pick(events_db, drop) == product.id


# ---------------------------------------------------------------------------
# Open Food Facts in a person's request


async def test_an_event_never_stores_a_row_it_found_in_a_half_filled_copy(
    events_db: RealDb,
) -> None:
    """A first import or a rewrite fills the copy while a person edits: the role of a
    request cannot read the sync state to tell, so an event reads the food's own code
    and its products, and leaves the search of a concept to the sync."""
    cheese = await _make_event_food("Cheese")
    events_db.execute(
        "update public.foods set concept = 'en:cheese' where id = %s", (cheese.id,)
    )
    _copy(events_db, [("0000000000001", _off_doc("Brie, partly loaded"), "en:cheese")])
    events_db.execute("update public.off_sync_state set ready = false")
    made = await _foods(
        lambda s: service.create_product(s, HH, cheese.id, "Block", {"calories": 1})
    )
    assert made.generic_food_id == cheese.id
    assert _event_stored(events_db, cheese) == (None, None, None)
    # and one pick held is never dropped or swapped because the copy is partial
    events_db.execute(
        "update public.foods set fallback_off_code = '0000000000002', "
        "fallback_off = %s::jsonb where id = %s",
        (json.dumps(_off_doc("Cheddar")), cheese.id),
    )
    await _foods(lambda s: service.update_food(s, HH, made.id, FoodPatch(calories=2)))
    assert _event_stored(events_db, cheese)[1] == "0000000000002"
    assert _event_stored(events_db, cheese)[2]["product_name"] == "Cheddar"
    # a full refresh (the sync's) may choose again
    await _foods(lambda s: service.refresh_fallback(s, HH, [cheese.id]))
    assert _event_stored(events_db, cheese)[1] == "0000000000001"


# ---------------------------------------------------------------------------
# A rename through the web's form


def _what_the_sheet_posts(row: Mapping[str, Any], name: str) -> dict[str, Any]:
    """The body ``/settings/household/items/:id`` of the web sends the api for the
    Saved page's edit sheet: every field of the row the sheet was filled with (a food's
    own columns: ``editValues`` in ``pages/v2/settings-saved.ts`` over ``foodOf``, each
    number as ``String(n)`` or ""), read back by ``formNumber`` to a number or null,
    the aliases one per line."""

    def number(key: str) -> float | None:
        shown = "" if row[key] is None else js_number.number_to_string(row[key])
        return None if shown == "" else float(shown)

    keys = (
        "grams_per_each",
        "grams_per_ml",
        "calories",
        "protein_g",
        "carbs_g",
        "fat_g",
        "fiber_g",
        "sugar_g",
        "alcohol_g",
        "caffeine_mg",
    )
    return {
        "name": name,
        "brand": row["brand"] or "",
        "aliases": row["aliases"],
        "default_unit": row["default_unit"],
        **{key: number(key) for key in keys},
        "allergens": row["allergens"],
        "archived": False,
    }


async def _saved_row(real: RealDb, food: service.Food) -> dict[str, Any]:
    page = await _rest(real, "GET", "/api/v1/views/settings/saved")
    assert page.status_code == 200, page.text
    catalog = page.json()["page"]["foods"]
    row = next(r for r in catalog["foods"] if r["id"] == food.id)
    return {**row, "aliases": catalog["aliases"].get(food.id, [])}


def _held_fallback(real: RealDb, food: service.Food) -> tuple[Any, ...]:
    return real.rows(
        "select name, calories, protein_g, carbs_g, fat_g, fiber_g, nutrition_source, "
        "quick_logged, fallback_product_id, fallback_off_code, fallback_off, "
        "usual_product_id from public.foods where id = %s",
        (food.id,),
    )[0]


async def _held_by_a_product(real: RealDb) -> service.Food:
    plain = await _make_event_food("Oats")
    product = await _event_product(plain, "Quaker oats", fiber_g=10.1)
    await _foods(lambda s: service.refresh_fallback(s, HH, [plain.id]))
    assert _pick(real, plain) == product.id
    return plain


async def _held_by_a_usual(real: RealDb) -> service.Food:
    plain = await _make_event_food("Oats")
    product = await _event_product(plain, "Quaker oats", fiber_g=10.1)
    await _foods(
        lambda s: service.set_usual_product(s, HH, plain.id, product.id, None, None)
    )
    return plain


async def _held_by_an_off_row(real: RealDb) -> service.Food:
    plain = await _make_event_food("Cheese")
    # The ingredient is a person's, so a rename leaves it, and its pick, as they are.
    real.execute(
        "update public.foods set concept = 'en:cheese', concept_source = 'person' "
        "where id = %s",
        (plain.id,),
    )
    _copy(real, [("0000000000002", _off_doc("Cheddar"), "en:cheese")])
    await _foods(lambda s: service.refresh_fallback(s, HH, [plain.id]))
    assert _event_stored(real, plain)[1] == "0000000000002"
    return plain


@pytest.mark.parametrize(
    "held_by",
    [_held_by_a_product, _held_by_a_usual, _held_by_an_off_row],
    ids=["a stored product", "a usual product", "a stored Open Food Facts row"],
)
async def test_renaming_a_food_through_the_edit_sheet_changes_no_number_and_no_source(
    events_db: RealDb, held_by: Callable[[RealDb], Awaitable[service.Food]]
) -> None:
    food = await held_by(events_db)
    before = _held_fallback(events_db, food)
    held = await _foods(lambda s: service.effective_foods_by_ids(s, HH, [food.id]))
    before_source = held[food.id].source
    row = await _saved_row(events_db, food)
    # the sheet is filled with the food's own columns, which hold none of the numbers
    # the food reads, and the api's answer carries the numbers it reads beside them
    assert row["calories"] is None
    assert row["effective"]["calories"] is not None
    body = _what_the_sheet_posts(row, f"{food.name}, renamed")
    res = await _rest(events_db, "PATCH", f"/api/v1/foods/foods/{food.id}", body)
    assert res.status_code == 200, res.text
    after = _held_fallback(events_db, food)
    assert after[0] == f"{food.name}, renamed"
    assert after[1:] == before[1:]  # no number, source, mark, fallback or usual moved
    eff = await _foods(lambda s: service.effective_foods_by_ids(s, HH, [food.id]))
    assert eff[food.id].source == before_source


async def test_a_food_with_typed_numbers_is_renamed_with_them_unchanged(
    events_db: RealDb,
) -> None:
    food = await _make_event_food("Oats", **EVENT_MACROS, fiber_g=10.1)
    before = _held_fallback(events_db, food)
    row = await _saved_row(events_db, food)
    assert row["calories"] == 400
    res = await _rest(
        events_db,
        "PATCH",
        f"/api/v1/foods/foods/{food.id}",
        _what_the_sheet_posts(row, "Rolled oats"),
    )
    assert res.status_code == 200, res.text
    assert _held_fallback(events_db, food)[1:] == before[1:]


async def test_typing_one_number_in_the_edit_sheet_keeps_the_fallback_and_all_four_end_it(
    events_db: RealDb,
) -> None:
    food = await _held_by_a_product(events_db)
    kept = _event_stored(events_db, food)
    row = await _saved_row(events_db, food)
    body = _what_the_sheet_posts(row, food.name)
    body["calories"] = 123  # one of four macros: not yet the food's own numbers
    res = await _rest(events_db, "PATCH", f"/api/v1/foods/foods/{food.id}", body)
    assert res.status_code == 200, res.text
    assert _event_stored(events_db, food) == kept
    eff = await _foods(lambda s: service.effective_foods_by_ids(s, HH, [food.id]))
    assert eff[food.id].source == "fallback"
    # the other three: the numbers are the food's own, and nothing is read from below
    body = _what_the_sheet_posts(await _saved_row(events_db, food), food.name)
    body.update(protein_g=5, carbs_g=6, fat_g=7)
    res = await _rest(events_db, "PATCH", f"/api/v1/foods/foods/{food.id}", body)
    assert res.status_code == 200, res.text
    _name, calories, protein, carbs, fat, _fiber, source, *_ = _held_fallback(
        events_db, food
    )
    assert (calories, protein, carbs, fat) == (123, 5, 6, 7)
    assert source is None  # a food that had no source is not given one
    assert _event_stored(events_db, food) == (
        None,
        None,
        None,
    )  # typed numbers have no fallback
    eff = await _foods(lambda s: service.effective_foods_by_ids(s, HH, [food.id]))
    assert (eff[food.id].source, eff[food.id].food.calories) == ("custom", 123)


# ---------------------------------------------------------------------------
# The values the events take


@pytest.mark.parametrize(
    "ids",
    [
        [],
        [""],
        ["not a uuid"],
        ["00000000-0000-4000-8000-0f00000000ff"],
        ["{}", "DROP TABLE foods", "  "],
        "same",
        "upper",
        "other household",
        "supply",
        "archived",
        "product",
    ],
    ids=[
        "none",
        "blank",
        "text",
        "no such food",
        "odd text",
        "the same food twice",
        "upper case uuid",
        "another household's food",
        "a supply",
        "an archived food",
        "a product",
    ],
)
async def test_a_refresh_takes_any_ids_and_only_touches_live_plain_foods(
    events_db: RealDb, ids: Any
) -> None:
    plain = await _make_event_food("Rice")
    product = await _event_product(plain, "Rice a")
    # another household's plain food, with a product that would be its pick
    other = "00000000-0000-4000-8000-0f00000000a1"
    events_db.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit) values (%s, %s, 'food', 'Rice', 'rice', 'g')",
        (other, OTHER_HOUSEHOLD_ID),
    )
    events_db.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, generic_food_id, calories, protein_g, carbs_g, fat_g, "
        "nutrition_source) values (%s, %s, 'food', 'Rice a', 'rice a', 'g', %s, "
        "1, 1, 1, 1, 'manual')",
        ("00000000-0000-4000-8000-0f00000000a2", OTHER_HOUSEHOLD_ID, other),
    )
    supply = await _foods(
        lambda s: service.insert_food(s, new_food(HH, "supply", "Foil"))
    )
    gone = await _make_event_food("Gone", **EVENT_MACROS)
    await _foods(
        lambda s: service.update_food(s, HH, gone.id, FoodPatch(archived=True))
    )
    named = {
        "same": [plain.id, plain.id],
        "upper": [plain.id.upper()],
        "other household": [other],
        "supply": [supply.id],
        "archived": [gone.id],
        "product": [product.id],
    }
    asked = named[ids] if isinstance(ids, str) else ids
    changed = await _foods(lambda s: service.refresh_fallback(s, HH, asked))
    # a product stands for the plain food it is filed under
    expected = [plain.id] if ids in ("same", "upper", "product") else []
    assert changed == expected
    assert _pick(events_db, plain) == (product.id if expected else None)
    assert _event_stored(events_db, supply) == (None, None, None)
    assert (
        events_db.scalar(
            "select fallback_product_id from public.foods where id = %s", (other,)
        )
        is None
    )


# ---------------------------------------------------------------------------
# The deploy: the backfill and the api before and after it


_BACKFILL = "20261223090000_backfill_product_model.sql"


def _apply_the_backfill(real: RealDb) -> None:
    from pathlib import Path

    from foodable_api.migrate.files import migrations_dir

    real.execute((Path(str(migrations_dir())) / _BACKFILL).read_text())


async def test_the_refresh_after_the_backfill_changes_no_pick_and_adds_none(
    events_db: RealDb,
) -> None:
    eggs = await _make_event_food("Eggs")
    old = await _event_product(eggs, "Old eggs")
    new = await _event_product(eggs, "New eggs")
    never = await _event_product(eggs, "Never bought eggs")
    for product, days in ((old, 3), (new, 1)):
        events_db.execute(
            "insert into public.stock_movements (household_id, food_id, delta, unit, "
            "reason, created_at) values (%s, %s, 1, 'each', 'purchase', "
            "now() - make_interval(days => %s))",
            (HH, product.id, days),
        )
    bare_food = await _make_event_food("Bare")
    rice = await _make_event_food("Rice")
    rice_b = await _event_product(rice, "Rice b")
    rice_a = await _event_product(rice, "Rice a")
    events_db.execute(
        "update public.foods set created_at = (select created_at from public.foods where id = %s) where id in (%s, %s)",
        (rice_b.id, rice_a.id, rice_b.id),
    )
    archived = await _make_event_food("Milk")
    dead = await _event_product(archived, "Dead milk")
    await _foods(
        lambda s: service.update_food(s, HH, dead.id, FoodPatch(archived=True))
    )
    pasta = await _make_event_food("Pasta")
    pasta_a = await _event_product(pasta, "Pasta a")
    pasta_b = await _event_product(pasta, "Pasta b")
    for product in (pasta_a, pasta_b):  # bought at the same moment
        events_db.execute(
            "insert into public.stock_movements (household_id, food_id, delta, unit, "
            "reason, created_at) values (%s, %s, 1, 'each', 'purchase', "
            "'2026-01-01 10:00:00+00')",
            (HH, product.id),
        )
    partial = await _make_event_food("Cream")
    await _make_event_food(
        "Cream, 3 macros",
        generic_food_id=partial.id,
        calories=1,
        protein_g=1,
        carbs_g=1,
    )
    typed = await _make_event_food("Typed", **EVENT_MACROS)
    await _event_product(typed, "Typed product")
    guessed = await _make_event_food("Guessed", **EVENT_MACROS)
    events_db.execute(
        "update public.foods set nutrition_source = 'estimate' where id = %s",
        (guessed.id,),
    )
    # the state before the deploy: no fallback anywhere
    events_db.execute(
        "update public.foods set fallback_product_id = null, fallback_off_code = null, fallback_off = null"
    )
    _apply_the_backfill(events_db)
    plains = events_db.rows(
        "select id::text from public.foods where kind = 'food' and generic_food_id is null and archived_at is null order by id"
    )
    stored = events_db.rows(
        "select id::text, fallback_product_id::text, fallback_off_code from public.foods order by id"
    )
    assert _pick(events_db, eggs) == new.id
    assert _pick(events_db, never) is None
    assert _pick(events_db, bare_food) is None
    assert _pick(events_db, typed) is None
    assert _pick(events_db, partial) is None
    assert _pick(events_db, archived) is None
    assert _pick(events_db, pasta) in (pasta_a.id, pasta_b.id)
    assert _pick(events_db, rice) in (rice_a.id, rice_b.id)
    assert (
        events_db.scalar(
            "select nutrition_source from public.foods where id = %s", (guessed.id,)
        )
        == "manual"
    )
    await _foods(lambda s: service.refresh_fallback(s, HH, [r[0] for r in plains]))
    assert (
        events_db.rows(
            "select id::text, fallback_product_id::text, fallback_off_code from public.foods order by id"
        )
        == stored
    )


async def test_the_api_before_the_backfill_and_after_it_agree_through_the_deploy(
    events_db: RealDb,
) -> None:
    """The api of the step before the backfill writes numbers and stock and refreshes
    nothing: its edit of an Open Food Facts food reads at once, and its put-away is
    picked up by the next event of the api that has the refresh."""
    off = await _make_event_food("Oats", calories=1, nutrition_source="openfoodfacts")
    eggs = await _make_event_food("Eggs")
    first = await _event_product(eggs, "First eggs")
    _apply_the_backfill(events_db)
    assert _pick(events_db, eggs) == first.id
    # an edit through the older api: the source and the numbers, no refresh
    events_db.execute(
        "update public.foods set calories = 77, protein_g = 5, carbs_g = 6, fat_g = 7, nutrition_source = 'manual' where id = %s",
        (off.id,),
    )
    eff = await _foods(lambda s: service.effective_foods_by_ids(s, HH, [off.id]))
    assert (eff[off.id].source, eff[off.id].food.calories) == ("custom", 77)
    # a put-away through the older api: a new product bought, nothing refreshed
    second = await _event_product(eggs, "Second eggs")
    events_db.execute(
        "insert into public.stock_movements (household_id, food_id, delta, unit, "
        "reason) values (%s, %s, 1, 'each', 'purchase')",
        (HH, second.id),
    )
    assert _pick(events_db, eggs) == first.id  # the stored pick is stale, and harmless
    # the next event of the newer api picks it
    await _foods(lambda s: service.update_food(s, HH, second.id, FoodPatch(fiber_g=1)))
    assert _pick(events_db, eggs) == second.id


# ---------------------------------------------------------------------------
# Rows the parity goldens do not show


async def test_the_tools_write_the_fallback_columns_they_answer_nothing_of(
    events_db: RealDb,
) -> None:
    plain = await _make_event_food("Oats")
    product = await _event_product(plain, "Quaker oats")
    other = await _event_product(plain, "Other oats", calories=300)
    # made last, by more than the clock's tick: two made in one millisecond tie
    events_db.execute(
        "update public.foods set created_at = created_at + interval '1 hour' "
        "where id = %s",
        (other.id,),
    )
    linked = await call_tool(
        ME, "link_product", {"product_food_id": product.id, "food_id": plain.id}
    )
    assert linked.get("isError") is not True, text(linked)
    assert _pick(events_db, plain) == other.id  # made last
    # a pick some write left behind: setting a usual chooses it again
    events_db.execute(
        "update public.foods set fallback_product_id = null where id = %s", (plain.id,)
    )
    usual = await call_tool(
        ME, "set_usual_product", {"food_id": plain.id, "product_food_id": product.id}
    )
    assert usual.get("isError") is not True, text(usual)
    assert _pick(events_db, plain) == other.id  # a usual is read before any fallback
    cleared = await call_tool(ME, "remove_usual", {"food_id": plain.id})
    assert cleared.get("isError") is not True, text(cleared)
    assert _pick(events_db, plain) is None  # no product is filed under it now
    typed = await call_tool(ME, "upsert_food", {"food_id": product.id, "calories": 1})
    assert typed.get("isError") is not True, text(typed)
    row = events_db.rows(
        "select quick_logged, ai_made from public.foods where id = %s", (product.id,)
    )
    assert row[0][0] is False


async def test_upsert_food_refuses_estimate_and_takes_manual(events_db: RealDb) -> None:
    refused = await call_tool(
        ME,
        "upsert_food",
        {"name": "Guess", "calories": 1, "nutrition_source": "estimate"},
    )
    assert refused.get("isError") is True
    assert (
        events_db.scalar("select count(*) from public.foods where name = 'Guess'") == 0
    )
    taken = await call_tool(
        ME,
        "upsert_food",
        {"name": "Guess", "calories": 1, "nutrition_source": "manual"},
    )
    assert taken.get("isError") is not True, text(taken)
    assert (
        events_db.scalar(
            "select nutrition_source from public.foods where name = 'Guess'"
        )
        == "manual"
    )


# ---------------------------------------------------------------------------
# What the recipes are told


async def test_an_event_that_changes_a_pick_is_followed_by_the_recipes_after_it_commits(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = await _make_event_food("Oats")
    told: list[list[str]] = []

    async def follow(_actor: object, _household: str, ids: Any) -> None:
        told.append(sorted(ids))

    monkeypatch.setattr(recipe_follow, "_follow", follow)
    async with run(ME) as tx:
        await service.create_product(
            FoodsStore(tx), HH, plain.id, "Quaker", dict(EVENT_MACROS)
        )
        assert told == []  # not before the commit
    await recipe_follow.after_food_write(ME, HH, [])
    assert told == [[plain.id]]
    await recipe_follow.after_food_write(ME, HH, [])
    assert told == [[plain.id]]  # said once
    assert MEMBER_ID  # (the member is not needed: the owner acts)


# ---------------------------------------------------------------------------
# The printed awkward values of each kind


AWKWARD_NUMBERS = [
    "",
    "0",
    "-0",
    "-1",
    "007",
    " 7 ",
    "0.1",
    "1,5",
    "1e9",
    "9007199254740993",
    "NaN",
    "Infinity",
    "٣",
]
AWKWARD_IDS = [
    "",
    "0",
    "-1",
    "not-a-uuid",
    "00000000-0000-0000-0000-000000000000",
    "3F2504E0-4F89-11D3-9A0C-0305E82C3301",
    "id with space",
    "../x",
    "a" * 200,
]
AWKWARD_TEXT = [
    "",
    " ",
    "a\nb",
    "tab\there",
    "a\u0000b",
    "👩‍👩‍👧",
    "אבג",
    "<script>",
    "'; --",
    "x" * 10000,
]


async def _consistent(
    real: RealDb, plain: service.Food, before: tuple[Any, ...]
) -> None:
    """Whatever was sent, the plain food holds one kind of fallback at most, and
    choosing again changes nothing: the stored pick is the one that would be chosen."""
    product, code, document = _event_stored(real, plain)
    assert not (product is not None and code is not None)
    assert (document is None) == (code is None)
    assert await _foods(lambda s: service.refresh_fallback(s, HH, [plain.id])) == []
    assert _event_stored(real, plain) == (product, code, document)
    assert before is not None


@pytest.mark.parametrize("value", AWKWARD_NUMBERS)
async def test_a_number_sent_for_a_nutrient_of_a_held_food_never_leaves_a_wrong_fallback(
    events_db: RealDb, value: str
) -> None:
    plain = await _held_by_a_product(events_db)
    before = _event_stored(events_db, plain)
    body = {"calories": value, "protein_g": 5, "carbs_g": 6, "fat_g": 7}
    res = await _rest(events_db, "PATCH", f"/api/v1/foods/foods/{plain.id}", body)
    assert res.status_code < 500, res.text
    if res.status_code == 200:
        # all four macros typed: they are the food's own, and it holds no fallback
        assert _event_stored(events_db, plain) == (None, None, None)
        assert events_db.scalar("select calories from public.foods where id = %s", (plain.id,)) is not None  # fmt: skip
    else:
        assert _event_stored(events_db, plain) == before
    await _consistent(events_db, plain, before)


@pytest.mark.parametrize("value", AWKWARD_IDS)
async def test_an_id_that_names_no_food_changes_no_fallback(
    events_db: RealDb, value: str
) -> None:
    plain = await _held_by_a_product(events_db)
    before = _held_fallback(events_db, plain)
    assert await _foods(lambda s: service.refresh_fallback(s, HH, [value])) == []
    async with run(ME) as tx:
        assert await FoodsStore(tx).plain_food_ids(HH, [value]) == []
    for name, args in (
        ("set_usual_product", {"food_id": plain.id, "product_food_id": value}),
        ("link_product", {"product_food_id": value, "food_id": plain.id}),
        ("remove_usual", {"food_id": value}),
        ("merge_foods", {"keep_id": plain.id, "drop_id": value}),
    ):
        refused = await call_tool(ME, name, args)
        assert refused.get("isError") is True, (name, text(refused))
    for method, path in (
        ("PUT", f"/api/v1/foods/foods/{value}/usual-product"),
        ("PATCH", f"/api/v1/foods/foods/{value}"),
    ):
        res = await _rest(events_db, method, path, {"name": "x", "product_id": None})
        assert res.status_code < 500, (path, res.text)
    assert _held_fallback(events_db, plain) == before
    await _consistent(events_db, plain, before)


@pytest.mark.parametrize(
    "value", AWKWARD_TEXT, ids=[repr(v)[:20] for v in AWKWARD_TEXT]
)
async def test_a_name_sent_for_a_new_product_never_leaves_a_wrong_fallback(
    events_db: RealDb, value: str
) -> None:
    plain = await _held_by_a_product(events_db)
    # A usual already set: the product made does not become the usual, so the
    # refresh of its own write is the only one that can make it the pick.
    held = events_db.scalar(
        "select id::text from public.foods where generic_food_id = %s", (plain.id,)
    )
    await _foods(
        lambda s: service.set_usual_product(s, HH, plain.id, str(held), None, None)
    )
    before = _event_stored(events_db, plain)
    body = {"new_product": {"name": value, **EVENT_MACROS}}
    res = await _rest(
        events_db, "POST", f"/api/v1/foods/foods/{plain.id}/products", body
    )
    if "\x00" in value:
        # Postgres refuses a NUL: the database failure it has always been
        # (``core/db.py``). The write rolls back and leaves nothing behind.
        assert res.status_code == 500, res.text
        assert _event_stored(events_db, plain) == before
        assert events_db.scalar("select count(*) from public.foods where generic_food_id = %s", (plain.id,)) == 1  # fmt: skip
        await _consistent(events_db, plain, before)
        return
    assert res.status_code < 500, res.text
    if res.status_code >= 400:
        assert _event_stored(events_db, plain) == before
        assert events_db.scalar("select count(*) from public.foods where generic_food_id = %s", (plain.id,)) == 1  # fmt: skip
    else:
        # the product just made is the newest made: it is the pick
        made = events_db.scalar("select id::text from public.foods where generic_food_id = %s order by created_at desc, id limit 1", (plain.id,))  # fmt: skip
        assert _pick(events_db, plain) == made
    await _consistent(events_db, plain, before)


# ---------------------------------------------------------------------------
# Locks: every food a refresh writes or points at is taken in the first lock step


async def _two_plain_foods_and_a_product(
    real: RealDb,
) -> tuple[service.Food, service.Food, service.Food]:
    """A plain food ``eggs`` with a product ``prod``, and another plain food ``new`` whose
    id sorts below the product's: the product refiled under ``new`` brings it in."""
    eggs = await _make_event_food("Quail eggs")
    for n in range(300):
        new = await _make_event_food(f"New plain {n}")
        prod = await _event_product(eggs, f"Product {n}")
        if new.id < prod.id:
            return eggs, new, prod
    raise AssertionError("no ids sorted the way asked")  # pragma: no cover


class _Sequence:
    """Every lock a put-away takes, in order: ``foods`` with their modes, then the
    kitchen's items and lines."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from foodable_api.domains.kitchen import repository as kitchen_repo

        self.calls: list[tuple[str, dict[str, str]]] = []
        calls = self.calls
        food_lock = FoodsStore.lock_foods
        items, lines = kitchen_repo.lock_items, kitchen_repo.lock_lines

        async def foods(
            store: FoodsStore, household_id: str, modes: Mapping[str, Any]
        ) -> dict[str, bool]:
            calls.append(("foods", dict(modes)))
            return await food_lock(store, household_id, modes)

        async def lock_items(*args: Any, **kw: Any) -> Any:
            calls.append(("items", {}))
            return await items(*args, **kw)

        async def lock_lines(*args: Any, **kw: Any) -> Any:
            calls.append(("lines", {}))
            return await lines(*args, **kw)

        monkeypatch.setattr(FoodsStore, "lock_foods", foods)
        monkeypatch.setattr(kitchen_repo, "lock_items", lock_items)
        monkeypatch.setattr(kitchen_repo, "lock_lines", lock_lines)

    def held_when_the_stock_is_written(self) -> dict[str, str]:
        """The foods of the last food-lock call made before the last kitchen lock: what
        stands when the put-away starts writing."""
        last = max(i for i, (kind, _) in enumerate(self.calls) if kind != "foods")
        before = [modes for kind, modes in self.calls[:last] if kind == "foods"]
        return before[-1]

    def taken_after_the_stock_was_locked(self) -> list[str]:
        last = max(i for i, (kind, _) in enumerate(self.calls) if kind != "foods")
        held = self.held_when_the_stock_is_written()
        return sorted(
            {f for kind, modes in self.calls[last:] if kind == "foods" for f in modes}
            - set(held)
        )


async def test_a_put_away_takes_the_plain_food_a_product_was_refiled_under_in_its_first_lock_step(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    eggs, new, prod = await _two_plain_foods_and_a_product(kitchen)
    (line,) = await _put_away_lines(kitchen, [(prod, prod)])
    seen = _Sequence(monkeypatch)
    original = FoodsStore.lock_foods
    calls = 0

    async def refiled(
        store: FoodsStore, household_id: str, modes: Mapping[str, Any]
    ) -> dict[str, bool]:
        nonlocal calls
        calls += 1
        if calls == 1:
            # between the plan and the lock another person files the product elsewhere
            kitchen.execute(
                "update public.foods set generic_food_id = %s where id = %s",
                (new.id, prod.id),
            )
        return await original(store, household_id, modes)

    monkeypatch.setattr(FoodsStore, "lock_foods", refiled)
    await _put_away([line], [(prod, prod)])
    # the plain food the product now belongs to is held, no food is taken after the
    # items and the lines, and the product's own plain food was not left out
    assert seen.held_when_the_stock_is_written().get(new.id) == "no key update"
    assert seen.taken_after_the_stock_was_locked() == []
    assert eggs.id not in seen.taken_after_the_stock_was_locked()


async def test_a_put_away_and_a_write_holding_a_refiled_product_do_not_deadlock(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The red case: the product is refiled while the put-away plans; a write then holds
    the new plain food and waits for the product, which the put-away holds with the
    items and the lines."""
    _eggs, new, prod = await _two_plain_foods_and_a_product(kitchen)
    (line,) = await _put_away_lines(kitchen, [(prod, prod)])
    original = FoodsStore.lock_foods
    calls = 0
    taken = asyncio.Event()

    async def refiled(
        store: FoodsStore, household_id: str, modes: Mapping[str, Any]
    ) -> dict[str, bool]:
        nonlocal calls
        calls += 1
        if calls == 1:
            kitchen.execute(
                "update public.foods set generic_food_id = %s where id = %s",
                (new.id, prod.id),
            )
        got = await original(store, household_id, modes)
        if calls == 1:
            taken.set()
            await asyncio.sleep(0.5)
        return got

    async def writer() -> None:
        """An archive of the product: the foods it archives and is filed under, in id
        order, the archived one ``for update``."""
        await taken.wait()
        async with run(ME) as tx:
            store = FoodsStore(tx)
            await original(store, HH, await service.archive_locks(store, HH, [prod.id]))
            await asyncio.sleep(0.2)

    monkeypatch.setattr(FoodsStore, "lock_foods", refiled)
    async with asyncio.timeout(60):
        await asyncio.gather(writer(), _put_away([line], [(prod, prod)]))
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 0


@pytest.mark.parametrize(
    "plain_first", [True, False], ids=["plain<product", "product<plain"]
)
@pytest.mark.parametrize("event", list(EVENTS))
async def test_every_event_takes_every_live_product_of_its_plain_food_in_its_first_lock_step(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch, event: str, plain_first: bool
) -> None:
    """Writing a pick takes ``key share`` on the product it names, whichever of the
    plain food's products that is, so each is held with the plain food in the first
    step and in id order, never when the pick is written."""
    plain, product = await _event_pair(plain_first, events_db)
    sibling = await _event_product(plain, "Second brand")
    locks = _Locks(monkeypatch)
    async with run(ME) as tx:
        made = await EVENTS[event](FoodsStore(tx), plain, product)
    assert locks.problems(_made_by(made)) == []
    first = locks.calls[0]
    assert {plain.id, product.id, sibling.id} <= set(first)
    assert first[plain.id] in ("no key update", "update")
    assert first[sibling.id] in ("key share", "no key update", "update")


@pytest.mark.parametrize(
    "plain_first", [True, False], ids=["plain<product", "product<plain"]
)
async def test_a_refresh_that_plans_its_own_locks_takes_the_products_with_the_plain_food(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch, plain_first: bool
) -> None:
    plain, product = await _event_pair(plain_first, events_db)
    sibling = await _event_product(plain, "Second brand")
    locks = _Locks(monkeypatch)
    await _foods(lambda s: service.refresh_fallback(s, HH, [plain.id]))
    assert locks.calls[0][plain.id] == "no key update"
    assert locks.calls[0][product.id] == locks.calls[0][sibling.id] == "key share"
    assert locks.problems() == []
    # the follow-up of a merge or an undo, in a transaction of its own
    locks.calls.clear()
    await service.refresh_after_commit(ME, HH, [product.id])
    assert locks.calls[0][plain.id] == "no key update"
    assert locks.calls[0][product.id] == locks.calls[0][sibling.id] == "key share"
    assert locks.problems() == []


async def test_a_free_lock_leaves_out_every_food_held_in_a_conflicting_mode(
    events_db: RealDb,
) -> None:
    """``lock_foods_free`` never waits: in each of its three modes, a food another
    transaction holds in a mode that conflicts is left out, one nobody holds is held."""
    updating, shared, weak, free = [
        (await _make_event_food(f"Free lock food {n}")).id for n in range(4)
    ]
    entered, release = asyncio.Event(), asyncio.Event()

    async def person() -> None:
        async with run(ME) as tx:
            store = FoodsStore(tx)
            await store.lock_foods(HH, {updating: "no key update"})
            await store.lock_foods(HH, {shared: "no key update"})
            await store.lock_foods(HH, {weak: "update"})
            entered.set()
            await release.wait()

    holder = asyncio.create_task(person())
    await entered.wait()
    try:
        async with asyncio.timeout(30):
            async with run(SystemActor()) as tx:
                got = await FoodsStore(tx).lock_foods_free(
                    HH,
                    {
                        updating: "update",
                        shared: "no key update",
                        weak: "key share",
                        free: "update",
                    },
                )
    finally:
        release.set()
        await holder
    assert got == {free: True}


@pytest.mark.parametrize(
    "plain_first", [True, False], ids=["plain<product", "product<plain"]
)
async def test_a_put_away_takes_every_product_of_its_plain_foods_in_its_first_lock_step(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch, plain_first: bool
) -> None:
    pair = await _event_pair(plain_first, kitchen)
    sibling = await _event_product(pair[0], "Second brand")
    (line,) = await _put_away_lines(kitchen, [pair])
    seen = _Sequence(monkeypatch)
    await _put_away([line], [pair])
    held = seen.held_when_the_stock_is_written()
    assert held[pair[0].id] == "no key update"
    assert held[pair[1].id] == held[sibling.id] == "key share"
    assert seen.taken_after_the_stock_was_locked() == []


async def test_an_edit_moving_the_pick_to_a_product_being_archived_does_not_deadlock(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pick of the plain food moves to ``queen`` when ``prince`` loses a macro, and
    the pointer takes ``key share`` on ``queen``: a write archiving ``queen`` (it holds
    ``queen`` ``for update``, then the plain food) must not find the edit holding the
    plain food and waiting for ``queen``. The edit is held right after its first lock
    step, as the existing order test does; ids sort ``queen`` < plain < ``prince``."""
    ids = [f"00000000-0000-4000-8000-0f00000000{n}" for n in (71, 72, 73)]
    queen_id, plain_id, prince_id = ids

    async def make(food_id: str, name: str, **fields: Any) -> service.Food:
        food = replace(new_food(HH, "food", name, **fields), id=food_id)
        return await _foods(lambda s: service.insert_food(s, food))

    plain = await make(plain_id, "Rice")
    queen = await make(queen_id, "Rice queen", generic_food_id=plain.id, **EVENT_MACROS)
    prince = await make(
        prince_id, "Rice prince", generic_food_id=plain.id, **EVENT_MACROS
    )
    events_db.execute(
        "update public.foods set created_at = created_at + interval '1 hour' "
        "where id = %s",
        (prince.id,),
    )
    await _foods(lambda s: service.refresh_fallback(s, HH, [plain.id]))
    assert _pick(events_db, plain) == prince.id
    taken = asyncio.Event()
    calls: list[int] = []
    original = FoodsStore.lock_foods

    async def paused(
        store: FoodsStore, household_id: str, modes: Mapping[str, Any]
    ) -> dict[str, bool]:
        got = await original(store, household_id, modes)
        calls.append(1)
        if len(calls) == 1:
            taken.set()
            await asyncio.sleep(0.5)
        return got

    async def archiver() -> None:
        await taken.wait()
        async with run(ME) as tx:
            store = FoodsStore(tx)
            await original(
                store, HH, await service.archive_locks(store, HH, [queen.id])
            )
            await asyncio.sleep(0.1)

    async def editor() -> None:
        async with run(ME) as tx:
            await service.update_food(
                FoodsStore(tx), HH, prince.id, FoodPatch(fat_g=None)
            )

    monkeypatch.setattr(FoodsStore, "lock_foods", paused)
    async with asyncio.timeout(60):
        await asyncio.gather(archiver(), editor())
    assert _pick(events_db, plain) == queen.id


# ---------------------------------------------------------------------------
# An undo and the stored fallback: the three columns move together or not at all


async def _remove_the_usual(real: RealDb, plain: service.Food) -> str:
    """The agent's ``remove_usual`` of the food, and the action to undo."""
    res = await call_tool(ME, "remove_usual", {"food_id": plain.id})
    assert res.get("isError") is not True, text(res)
    return str(
        real.scalar(
            "select id::text from public.agent_actions where tool = 'remove_usual' "
            "order by created_at desc limit 1"
        )
    )


async def _undone_with_the_pick_a_refresh_makes(
    real: RealDb, plain: service.Food, action: str
) -> None:
    """The undo goes through, and the pick the food ends with is the one a refresh
    chooses: none is left in a state the next write would have to repair."""
    done = await undo_agent_action(HH, OWNER_ID, action)
    assert done.status == "undone", done
    assert (
        await _foods(
            lambda s: service.refresh_fallback(s, HH, [plain.id], search_off=False)
        )
        == []
    )


async def _a_usual_that_was_removed(real: RealDb) -> tuple[service.Food, str]:
    plain = await _make_event_food("Quail eggs")
    await _event_product(plain, "Old eggs")
    await _foods(lambda s: service.refresh_fallback(s, HH, [plain.id]))
    return plain, await _remove_the_usual(real, plain)


async def test_an_undo_of_a_removed_usual_after_a_new_product_was_filed(
    events_db: RealDb,
) -> None:
    plain, action = await _a_usual_that_was_removed(events_db)
    await _foods(
        lambda s: service.create_product(
            s, HH, plain.id, "New eggs", dict(EVENT_MACROS)
        )
    )
    await _undone_with_the_pick_a_refresh_makes(events_db, plain, action)


async def test_an_undo_of_a_removed_usual_after_another_product_was_linked(
    events_db: RealDb,
) -> None:
    plain, action = await _a_usual_that_was_removed(events_db)
    other = await _make_event_food("Other eggs", **EVENT_MACROS)
    res = await call_tool(
        ME, "link_product", {"product_food_id": other.id, "food_id": plain.id}
    )
    assert res.get("isError") is not True, text(res)
    await _undone_with_the_pick_a_refresh_makes(events_db, plain, action)


async def test_an_undo_of_a_usual_removed_after_another_product_was_filed_under_the_food(
    events_db: RealDb,
) -> None:
    plain = await _make_event_food("Oats")
    first = await _make_event_food("Quaker", **EVENT_MACROS)
    await _foods(lambda s: service.set_usual_product(s, HH, plain.id, first.id))
    second = await _make_event_food("Bobs", **EVENT_MACROS)
    action = await _remove_the_usual(events_db, plain)
    res = await call_tool(
        ME, "link_product", {"product_food_id": second.id, "food_id": plain.id}
    )
    assert res.get("isError") is not True, text(res)
    await _undone_with_the_pick_a_refresh_makes(events_db, plain, action)


async def test_an_undo_of_a_removed_usual_after_its_old_pick_was_archived(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The undo goes through and never points the food at the product that was
    archived since, with or without the refresh that follows it: on its own it leaves
    the food on the pick it has, and the refresh then chooses a live product."""
    plain = await _make_event_food("Quail eggs")
    await _event_product(plain, "A eggs")
    await _event_product(plain, "B eggs")
    await _foods(lambda s: service.refresh_fallback(s, HH, [plain.id]))
    held = _pick(events_db, plain)
    assert held is not None
    action = await _remove_the_usual(events_db, plain)
    await _foods(lambda s: service.update_food(s, HH, held, FoodPatch(archived=True)))
    with monkeypatch.context() as without_the_refresh:
        without_the_refresh.setattr(recipe_follow, "_refresh", None)
        done = await undo_agent_action(HH, OWNER_ID, action)
        assert done.status == "undone", done
        assert _pick(events_db, plain) != held
    await _foods(
        lambda s: service.refresh_fallback(s, HH, [plain.id], search_off=False)
    )
    chosen = _pick(events_db, plain)
    assert chosen is not None
    assert chosen != held


async def test_an_undo_of_a_removed_usual_after_a_sync_stored_an_off_pick(
    events_db: RealDb,
) -> None:
    plain = await _make_event_food("Quail eggs")
    events_db.execute(
        "update public.foods set concept = 'en:egg' where id = %s", (plain.id,)
    )
    await _event_product(plain, "Old eggs")
    await _foods(lambda s: service.refresh_fallback(s, HH, [plain.id]))
    action = await _remove_the_usual(events_db, plain)
    _copy(events_db, [("4006381333931", _off_doc("Egg"), "en:egg")])
    async with run(SystemActor()) as tx:
        await off_sync.refresh_off_fallbacks(tx)
    await _undone_with_the_pick_a_refresh_makes(events_db, plain, action)


async def test_an_undo_after_a_sync_changed_the_row_of_the_foods_own_code(
    events_db: RealDb,
) -> None:
    plain = await _make_event_food(
        "Quail eggs",
        nutrition_source="openfoodfacts",
        off_source_id="4006381333931",
        calories=100,
    )
    _copy(events_db, [("4006381333931", _off_doc("Egg"), None)])
    await _event_product(plain, "Old eggs")
    await _foods(lambda s: service.refresh_fallback(s, HH, [plain.id]))
    action = await _remove_the_usual(events_db, plain)
    _copy(
        events_db, [("4006381333931", _off_doc("Egg renamed by Open Food Facts"), None)]
    )
    async with run(SystemActor()) as tx:
        await off_sync.refresh_off_fallbacks(tx)
    await _undone_with_the_pick_a_refresh_makes(events_db, plain, action)


async def test_an_undo_after_the_follow_step_changed_the_usual_products_numbers(
    events_db: RealDb,
) -> None:
    code = "0012345678905"
    _copy(events_db, [(code, _off_doc("Quaker"), None)])
    plain = await _make_event_food("Oats")
    usual = await _make_event_food(
        "Quaker", **EVENT_MACROS, nutrition_source="openfoodfacts", off_source_id=code
    )
    await _foods(lambda s: service.set_usual_product(s, HH, plain.id, usual.id))
    action = await _remove_the_usual(events_db, plain)
    events_db.execute(
        "update public.off_products set last_modified_t = last_modified_t + 10, "
        "product = jsonb_set(product, '{nutriments,energy-kcal_100g}', '411') "
        "where code = %s",
        (code,),
    )
    events_db.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, 'off-follow', 'true'::jsonb)",
        (HH,),
    )
    CACHE.invalidate()
    async with run(SystemActor()) as tx:
        await off_sync.follow_off_changes(tx)
        await off_sync.refresh_off_fallbacks(tx)
    await _undone_with_the_pick_a_refresh_makes(events_db, plain, action)


# ---------------------------------------------------------------------------
# A product Open Food Facts completes reaches the plain food it is filed under

SCANNED = "4006381333931"


async def _a_scanned_product_short_of_fat(
    real: RealDb,
) -> tuple[service.Food, service.Food]:
    """A plain food and its scanned product, which has three of the four macros: it
    is no candidate for the food's fallback until it has the fourth."""
    plain = await _make_event_food("Quail eggs")
    product = await _make_event_food(
        "Scanned eggs",
        generic_food_id=plain.id,
        calories=400,
        protein_g=20,
        carbs_g=2,
        nutrition_source="openfoodfacts",
        off_source_id=SCANNED,
        nutrition_basis="100g",
    )
    real.execute(
        "insert into public.food_barcodes (household_id, barcode, food_id) "
        "values (%s, %s, %s)",
        (HH, SCANNED, product.id),
    )
    await _foods(lambda s: service.refresh_fallback(s, HH, [plain.id]))
    assert _pick(real, plain) is None
    _copy(real, [(SCANNED, _off_doc("Scanned eggs"), None)])
    return plain, product


async def _the_pick_is_the_completed_product(
    real: RealDb, plain: service.Food, product: service.Food
) -> None:
    assert (
        real.scalar("select fat_g from public.foods where id = %s", (product.id,))
        is not None
    )
    assert _pick(real, plain) == product.id
    assert await _foods(lambda s: service.refresh_fallback(s, HH, [plain.id])) == []


async def test_a_barcode_lookup_that_completes_a_product_chooses_its_plain_food_again(
    events_db: RealDb,
) -> None:
    plain, product = await _a_scanned_product_short_of_fat(events_db)
    res = await call_tool(ME, "lookup_barcode", {"barcode": SCANNED})
    assert res.get("isError") is not True, text(res)
    await _the_pick_is_the_completed_product(events_db, plain, product)


async def test_opening_a_barcode_that_completes_a_product_chooses_its_plain_food_again(
    events_db: RealDb,
) -> None:
    plain, product = await _a_scanned_product_short_of_fat(events_db)
    opened = await service.open_barcode(ME, HH, SCANNED)
    assert opened.outcome == "food"
    await _the_pick_is_the_completed_product(events_db, plain, product)


async def test_a_product_the_follow_step_completes_is_chosen_by_its_plain_food(
    events_db: RealDb,
) -> None:
    plain, product = await _a_scanned_product_short_of_fat(events_db)
    events_db.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, 'off-follow', 'true'::jsonb)",
        (HH,),
    )
    CACHE.invalidate()
    async with run(SystemActor()) as tx:
        followed = await off_sync.follow_off_changes(tx)
        refreshed = await off_sync.refresh_off_fallbacks(tx, followed)
    assert refreshed.changed == {HH: [plain.id]}
    assert refreshed.deferred == {}
    await _the_pick_is_the_completed_product(events_db, plain, product)


async def test_a_plain_food_held_when_the_follow_step_completes_its_product_is_chosen_after_the_commit(
    events_db: RealDb,
) -> None:
    """The step never waits for the person's write that holds the plain food; it hands
    the food on, and it is chosen again once the step has committed."""
    plain, product = await _a_scanned_product_short_of_fat(events_db)
    events_db.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, 'off-follow', 'true'::jsonb)",
        (HH,),
    )
    CACHE.invalidate()
    held, free = asyncio.Event(), asyncio.Event()

    async def person() -> None:
        async with run(ME) as tx:
            await FoodsStore(tx).lock_foods(HH, {plain.id: "no key update"})
            held.set()
            await free.wait()

    holder = asyncio.create_task(person())
    await held.wait()
    async with asyncio.timeout(30):
        async with run(SystemActor()) as tx:
            followed = await off_sync.follow_off_changes(tx)
            refreshed = await off_sync.refresh_off_fallbacks(tx, followed)
    free.set()
    await holder
    assert refreshed.deferred == {HH: [plain.id]}
    assert _pick(events_db, plain) is None
    await off_sync._tell_recipes(refreshed)  # pyright: ignore[reportPrivateUsage]
    await _the_pick_is_the_completed_product(events_db, plain, product)


# ---------------------------------------------------------------------------
# An edit of a food's source moves what the recipes read


async def test_an_edit_of_the_source_alone_tells_the_recipes(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = await _make_event_food(
        "Quail eggs", nutrition_source="openfoodfacts", **EVENT_MACROS
    )
    await _event_product(plain, "Old eggs")
    await _foods(lambda s: service.refresh_fallback(s, HH, [plain.id]))
    told: list[list[str]] = []

    async def follow(_actor: object, _household: str, ids: Any) -> None:
        told.append(list(ids))

    monkeypatch.setattr(recipe_follow, "_follow", follow)
    res = await call_tool(
        ME, "upsert_food", {"food_id": plain.id, "nutrition_source": "manual"}
    )
    assert res.get("isError") is not True, text(res)
    assert told == [[plain.id]]


@pytest.mark.parametrize("field", sorted(service._FALLBACK_FIELDS))  # pyright: ignore[reportPrivateUsage]
def test_every_edit_that_moves_a_fallback_tells_the_recipes(field: str) -> None:
    """The adapters ask one question (``patch_tells_recipes``), and it covers every
    field the edit chooses the fallback again by."""
    value: Any = (
        True
        if field == "archived"
        else ("manual" if field == "nutrition_source" else 1.0)
    )
    patch = FoodPatch(**{field: value})
    assert service.patch_moves_fallback(patch)
    assert service.patch_tells_recipes(patch)


# ---------------------------------------------------------------------------
# A refresh searches a concept a batch of foods at a time


async def test_a_refresh_searches_a_concept_fifty_foods_to_a_statement(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _copy(events_db, [(SCANNED, _off_doc("Cheddar"), "en:cheese")])
    events_db.execute(
        "insert into public.foods (household_id, kind, name, normalized_name, concept) "
        "select %s, 'food', 'Cheese ' || g, 'cheese ' || g, 'en:cheese' "
        "from generate_series(1, 120) g",
        (HH,),
    )
    ids = [
        str(r[0])
        for r in events_db.rows(
            "select id::text from public.foods where concept = 'en:cheese'"
        )
    ]
    searched: list[int] = []
    original = service.load_off_rows

    async def counting(
        store: FoodsStore,
        codes: Sequence[str],
        searches: Sequence[tuple[str, str, str]],
    ) -> Any:
        if searches:
            searched.append(len(searches))
        return await original(store, codes, searches)

    monkeypatch.setattr(service, "load_off_rows", counting)
    changed = await _foods(lambda s: service.refresh_fallback(s, HH, ids))
    assert len(changed) == 120
    assert searched == [50, 50, 20]


async def test_archiving_a_plain_food_chooses_the_fallback_of_the_products_it_unfiles(
    events_db: RealDb,
) -> None:
    """A product that was filed under the food is a plain food of its own once the food
    is archived, and reads the row of its own code in the copy."""
    plain = await _make_event_food("Quail eggs")
    product = await _make_event_food(
        "Scanned eggs",
        generic_food_id=plain.id,
        nutrition_source="openfoodfacts",
        off_source_id=SCANNED,
    )
    _copy(events_db, [(SCANNED, _off_doc("Scanned eggs"), None)])
    assert _event_stored(events_db, product)[:2] == (None, None)
    await _foods(
        lambda s: service.update_food(s, HH, plain.id, FoodPatch(archived=True))
    )
    assert _event_stored(events_db, product)[:2] == (None, SCANNED)


# ---------------------------------------------------------------------------
# The one fact: after any write the stored pick is the pick a refresh would make


class _One:
    """``RealDb``'s reads and writes on one kept connection: a new connection for each
    of hundreds of calls runs the machine out of local ports."""

    def __init__(self, url: str) -> None:
        self.connection = psycopg.connect(url, autocommit=True)

    def rows(self, query: str, args: Sequence[Any] = ()) -> list[Any]:
        return self.connection.execute(cast("LiteralString", query), args).fetchall()

    def scalar(self, query: str, args: Sequence[Any] = ()) -> Any:
        row = self.connection.execute(cast("LiteralString", query), args).fetchone()
        return None if row is None else row[0]

    def execute(self, query: str, args: Sequence[Any] = ()) -> None:
        self.connection.execute(cast("LiteralString", query), args)


class _RolledBackError(Exception):
    pass


async def _stale_picks(real: _One) -> list[str]:
    """The plain foods whose stored pick a refresh would change, and the refresh
    rolled back, so looking changes nothing."""
    ids = [
        str(r[0])
        for r in real.rows(
            "select id::text from public.foods where household_id = %s "
            "and generic_food_id is null and archived_at is null and kind = 'food'",
            (HH,),
        )
    ]
    found: list[str] = []
    try:
        async with run(ME) as tx:
            found = await service.refresh_fallback(
                FoodsStore(tx), HH, ids, search_off=False
            )
            raise _RolledBackError
    except _RolledBackError:
        pass
    return found


_MODEL_WRITES = [
    *("plain", "product", "product", "link", "unlink", "usual", "clear", "edit"),
    *("edit", "source", "archive", "merge", "undo", "remove", "put", "put"),
    *("scan", "follow", "park", "park", "by_hand", "by_hand", "patch", "patch"),
    *("pair", "bulk", "off_merge", "off_merge"),
]


async def _plan_a_meal(client: Any, food: str, name: str) -> tuple[str, str]:
    """A recipe of 100 g of the food, logged as a meal two days ahead: the recipe and
    the meal."""
    made = await client.request(
        "POST",
        "/api/v1/recipes/recipes",
        json={"name": name, "yield_portions": 1},
    )
    assert made.status_code == 201, made.text
    recipe = made.json()["id"]
    added = await client.request(
        "POST",
        f"/api/v1/recipes/recipes/{recipe}/ingredients",
        json={"food_id": food, "amount": 100, "unit": "g"},
    )
    assert added.status_code == 201, added.text
    meal = await client.request(
        "POST",
        "/api/v1/nutrition/meals",
        json={
            "meal_type": "dinner",
            "logged_at": (clock.now().date() + timedelta(days=2)).isoformat(),
            "items": [{"recipe_id": recipe, "portions": 1}],
            "recipe_version": "viewer",
        },
    )
    assert meal.status_code == 201, meal.text
    return recipe, str(meal.json().get("id") or meal.json()["meal_ids"][0])


def _answer_is_a_food(answer: Any) -> bool:
    return isinstance(answer, Mapping) and {"id", "kind", "generic_food_id"} <= set(
        cast("Mapping[str, Any]", answer)
    )


async def _stale_answer(answer: Any) -> str | None:
    """What an answer that shows a food says differently from the ``get_food`` that
    follows it, or none."""
    if not _answer_is_a_food(answer):
        return None
    res = await call_tool(ME, "get_food", {"food_id": answer["id"]})
    if res.get("isError") is True:
        return None
    read = _numbers_of(res["structuredContent"])
    shown = _numbers_of(answer)
    return None if shown == read else f"{answer['id']}: answered {shown}, read {read}"


@pytest.mark.parametrize("seed", [0, 1, 2, 3])
async def test_every_kind_of_write_leaves_the_pick_a_refresh_would_make(
    events_db: RealDb, seed: int
) -> None:
    """Random writes through the real tools, routes and services: products made,
    filed, unfiled, made the usual and cleared, edited (numbers, source), typed by
    hand, archived (one food or several), merged (both routes), put away, filled from
    a barcode, followed from Open Food Facts, and the undo of any of them. After each,
    with its follow-up, no plain food's stored pick differs from what a refresh would
    choose now, an answer that shows a food shows the numbers a ``get_food`` reads
    right after, and the recipe meal planned for a day ahead holds the numbers of the
    food its recipe reads. A write that changes the Open Food Facts copy runs the
    sync's step after it, as only the sync changes the copy in the app.

    A seed makes the same choices in every run: foods and actions are picked by name
    and age, never by their random ids. A failure prints the writes that led to it."""
    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(events_db), events_db) as client:
        client.cookies.set("nm_session", token)
        real = _One(events_db.owner_url)
        try:
            await _the_model(real, seed, client)
        finally:
            real.connection.close()


async def _the_model(real: _One, seed: int, client: Any) -> None:
    real.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, 'off-follow', 'true'::jsonb)",
        (HH,),
    )
    CACHE.invalidate()
    place, shop, section = (str(uuid.uuid4()) for _ in range(3))
    real.execute(
        "insert into public.fridge_locations (id, household_id, name, sort_order) "
        "values (%s, %s, 'Fridge', 0)",
        (place, HH),
    )
    real.execute(
        "insert into public.grocery_stores (id, household_id, name, sort_order) "
        "values (%s, %s, 'Shop', 0)",
        (shop, HH),
    )
    real.execute(
        "insert into public.grocery_sections (id, household_id, store_id, name, "
        "sort_order, hidden, is_other) values (%s, %s, %s, 'A', 0, false, false)",
        (section, HH, shop),
    )
    # before any food: none can hold an older reading of it
    _copy(real, [(SCANNED, _off_doc("Model scanned"), None)])  # pyright: ignore[reportArgumentType]
    plain = await _make_event_food("Model eggs")
    scanned = await _make_event_food(
        "Model scanned",
        generic_food_id=plain.id,
        calories=400,
        protein_g=20,
        carbs_g=2,
        nutrition_source="openfoodfacts",
        off_source_id=SCANNED,
        nutrition_basis="100g",
    )
    real.execute(
        "insert into public.food_barcodes (household_id, barcode, food_id) "
        "values (%s, %s, %s)",
        (HH, SCANNED, scanned.id),
    )
    # A recipe of 100 g of a food, planned as a meal two days ahead: the meal follows
    # what the recipe reads, whatever the writes do to that food.
    planned: dict[str, str] = {}

    async def plan_a_meal(food: str) -> None:
        planned["recipe"], planned["meal"] = await _plan_a_meal(
            client, food, f"Model omelette {len(planned)}"
        )

    await plan_a_meal(plain.id)
    rng = random.Random(seed)  # noqa: S311 - a fixed seed, not a secret
    keys = ("calories", "protein_g", "carbs_g", "fat_g")

    def one(where: str) -> str | None:
        found = real.rows(
            "select id::text from public.foods where household_id = %s "  # noqa: S608
            f"and archived_at is null and kind = 'food' and {where} "
            "order by name, created_at, id",
            (HH,),
        )
        return str(rng.choice(found)[0]) if found else None

    def macros() -> dict[str, Any]:
        full = rng.random() < 0.7
        return {
            k: rng.randint(1, 90) if full or rng.random() < 0.5 else None for k in keys
        }

    refused: list[str] = []
    stale: list[str] = []

    async def shown(answer: Any) -> None:
        found = await _stale_answer(answer)
        if found is not None:
            stale.append(found)

    async def tool(name: str, args: dict[str, Any]) -> None:
        res = await call_tool(ME, name, args)
        if res.get("isError") is True:
            refused.append(text(res)[:60])
        else:
            await shown(res.get("structuredContent"))

    async def route(method: str, path: str, body: Any) -> None:
        res = await client.request(method, path, json=body)
        if res.status_code < 300 and res.content:
            await shown(res.json())

    async def the_planned_meal_reads_now() -> str | None:
        """None while the planned meal's calories are those of the food the recipe
        reads now (100 g of it, per 100 g). A meal whose food is gone is planned
        again on a food that is not."""
        food = real.scalar(
            "select i.food_id::text from public.recipe_ingredients i "
            "join public.foods f on f.id = i.food_id and f.archived_at is null "
            "where i.recipe_id = %s",
            (planned["recipe"],),
        )
        held = real.scalar(
            "select calories from public.meals where id = %s", (planned["meal"],)
        )
        gone = food is None or not real.rows(
            "select 1 from public.meals where id = %s", (planned["meal"],)
        )
        if gone:
            live = real.scalar(
                "select id::text from public.foods where household_id = %s "
                "and archived_at is null and kind = 'food' "
                "order by name, created_at, id limit 1",
                (HH,),
            )
            if live is not None:
                await plan_a_meal(live)
            return None
        async with run(ME) as tx:
            effective = await service.effective_foods_by_ids(
                FoodsStore(tx), HH, [str(food)]
            )
        reads = effective[str(food)].food.calories
        if reads is None or held is None or float(held) == float(reads):
            return None
        return f"the meal holds {held}, the recipe's food {food} reads {reads}"

    def name_of(food: str | None) -> Any:
        return real.scalar("select name from public.foods where id = %s", (food,))

    ran: dict[str, int] = {}
    did: list[str] = []  # each write and the foods it was offered
    brought = 0  # merges that gave a food with no numbers the pair of the dropped one
    for step in range(100):
        kind = rng.choice(_MODEL_WRITES)
        a_plain, a_product, any_food = (
            one("generic_food_id is null"),
            one("generic_food_id is not null"),
            one("true"),
        )
        offered = [name_of(food) for food in (a_plain, a_product, any_food)]
        did.append(f"{step} {kind} {offered}")
        if a_plain is None or any_food is None:
            # every food was archived: start again with one
            await tool("upsert_food", {"name": f"Again {step}", "new_food": True})
            continue
        try:
            if kind == "plain":
                await tool("upsert_food", {"name": f"Food {step}", "new_food": True})
            elif kind == "product":
                await tool(
                    "upsert_food",
                    {
                        "name": f"Prod {step}",
                        "generic_food_id": a_plain,
                        "brand": "B",
                        **macros(),
                    },
                )
            elif kind == "link":
                await tool(
                    "link_product", {"product_food_id": any_food, "food_id": a_plain}
                )
            elif kind == "unlink" and a_product:
                await tool(
                    "link_product", {"product_food_id": a_product, "food_id": None}
                )
            elif kind == "usual":
                await tool(
                    "set_usual_product",
                    {"food_id": a_plain, "product_food_id": any_food},
                )
            elif kind == "clear":
                await tool(
                    "set_usual_product", {"food_id": a_plain, "product_food_id": None}
                )
            elif kind == "edit":
                await tool("upsert_food", {"food_id": any_food, **macros()})
            elif kind == "source":
                await tool(
                    "upsert_food",
                    {
                        "food_id": any_food,
                        "nutrition_source": rng.choice(["manual", "estimate"]),
                    },
                )
            elif kind == "archive":
                await route(
                    "PATCH", f"/api/v1/foods/foods/{any_food}", {"archived": True}
                )
            elif kind == "park":
                # the scanned product filed under a plain food, which is then archived:
                # the product stands on its own and reads the row of its own code
                await tool(
                    "link_product", {"product_food_id": scanned.id, "food_id": a_plain}
                )
                await route(
                    "PATCH", f"/api/v1/foods/foods/{a_plain}", {"archived": True}
                )
            elif kind == "by_hand":
                await route(
                    "POST",
                    "/api/v1/foods/usuals",
                    {
                        "by_hand": {
                            "name": real.scalar(
                                "select name from public.foods where id = %s",
                                (a_plain,),
                            ),
                            "basis": "per_100g",
                            **{k: str(rng.randint(1, 90)) for k in keys},
                        }
                    },
                )
            elif kind == "patch":
                await route("PATCH", f"/api/v1/foods/foods/{any_food}", macros())
            elif kind == "pair":
                other = one("true")
                if other is not None:
                    await route(
                        "POST",
                        "/api/v1/foods/pair-merges",
                        {"keep_id": any_food, "drop_id": other},
                    )
            elif kind == "bulk":
                await route(
                    "POST",
                    "/api/v1/foods/saved-archives",
                    {"food_ids": sorted({any_food, one("true") or any_food})},
                )
            elif kind == "merge":
                other = one("true")
                if other is not None:
                    await tool("merge_foods", {"keep_id": any_food, "drop_id": other})
            elif kind == "off_merge":
                # a food holding an Open Food Facts pair, merged with a new food that
                # has no numbers: either way round
                holder = one(
                    "generic_food_id is null and fallback_off_code is not null"
                )
                if holder is None:
                    # its row joins the copy, until the next write that replaces the
                    # copy: the pair is then the last numbers the food had
                    real.execute(
                        "insert into public.off_products (code, product, "
                        "last_modified_t) values (%s, %s::jsonb, 1) "
                        "on conflict (code) do update set product = excluded.product",
                        (OAT_CODE, json.dumps(_off_milk("Oat milk", OAT_MILK))),
                    )
                    await _sync_files()
                    made = await _make_event_food(
                        f"Holder {step}",
                        nutrition_source="openfoodfacts",
                        off_source_id=OAT_CODE,
                    )
                    holder = made.id
                    await _foods(
                        lambda s, own=holder: service.refresh_fallback(s, HH, [own])
                    )
                await tool("upsert_food", {"name": f"Target {step}", "new_food": True})
                target = one(f"name = 'Target {step}'")
                if target is not None:
                    code = real.scalar(
                        "select fallback_off_code from public.foods where id = %s",
                        (holder,),
                    )
                    keep, drop = (
                        (target, holder) if rng.random() < 0.7 else (holder, target)
                    )
                    await tool("merge_foods", {"keep_id": keep, "drop_id": drop})
                    held = real.scalar(
                        "select fallback_off_code from public.foods where id = %s",
                        (target if keep == target else holder,),
                    )
                    brought += keep == target and held == code
            elif kind == "remove":
                await tool("remove_usual", {"food_id": a_plain})
            elif kind == "undo":
                actions = real.rows(
                    "select id::text from public.agent_actions "
                    "where undone_at is null and undoable order by created_at, id"
                )
                if actions:
                    action = str(rng.choice(actions)[0])
                    await undo_agent_action(HH, OWNER_ID, action)
            elif kind == "put":
                lines: list[str] = []
                for food in dict.fromkeys((any_food, one("true"), one("true"))):
                    line = str(uuid.uuid4())
                    lines.append(line)
                    real.execute(
                        "insert into public.grocery_lines (id, household_id, store_id, "
                        "section_id, kind, food_id, display_name, amount, unit, "
                        "checked, source) values (%s, %s, %s, %s, 'food', %s, 'x', 1, "
                        "'each', false, 'manual')",
                        (line, HH, shop, section, food),
                    )
                await kitchen_service.put_away_lines(
                    ME, HH, lines, location_id=place, restocked_on=None
                )
            elif kind == "scan":
                # the scanned product lost its fat (a raw edit, settled as an edit
                # does) since the last sync, and a lookup of its barcode fills it again
                _copy(real, [(SCANNED, _off_doc("Model scanned"), None)])  # pyright: ignore[reportArgumentType]
                await _sync_files()
                real.execute(
                    "update public.foods set fat_g = null, "
                    "nutrition_source = 'openfoodfacts' where id = %s "
                    "and archived_at is null",
                    (scanned.id,),
                )
                await _foods(lambda s: service.refresh_fallback(s, HH, [scanned.id]))
                await tool("lookup_barcode", {"barcode": SCANNED})
            elif kind == "follow":
                if rng.random() < 0.5:
                    # the product is short of its last macro; the step completes it
                    real.execute(
                        "update public.foods set fat_g = null, "
                        "nutrition_source = 'openfoodfacts' where id = %s "
                        "and archived_at is null",
                        (scanned.id,),
                    )
                    await _foods(
                        lambda s: service.refresh_fallback(s, HH, [scanned.id])
                    )
                document = _off_doc("Model scanned")
                document["nutriments"]["energy-kcal_100g"] = rng.randint(100, 500)
                _copy(real, [(SCANNED, document, None)])  # pyright: ignore[reportArgumentType]
                await _sync_files()
        except Exception as err:
            if "deadlock" in str(err):
                raise
            # a write the rules refuse (a merge of a food into itself) changes nothing
        ran[kind] = ran.get(kind, 0) + 1
        # a text, which pytest prints whole
        writes = "\n".join(did)
        assert await _stale_picks(real) == [], writes
        assert stale == [], writes
        meal = await the_planned_meal_reads_now()
        assert meal is None, f"{meal}\n{writes}"
    # most of the writes did something: a run of refusals proves nothing
    assert len(refused) < 50, refused
    # and a food with no numbers took the pair of the one merged into it
    assert brought > 0, ran


# ---------------------------------------------------------------------------
# An answer shows the numbers its own refresh gave, and an undo gives back the last
# numbers a merge took from the kept food


_ANSWERED = (*MACROS, "nutrition_source")


async def _get_food_numbers(food_id: str) -> dict[str, Any]:
    res = await call_tool(ME, "get_food", {"food_id": food_id})
    assert res.get("isError") is not True, text(res)
    got = res["structuredContent"]
    return {k: got.get(k) for k in _ANSWERED}


def _numbers_of(answer: Mapping[str, Any]) -> dict[str, Any]:
    return {k: answer.get(k) for k in _ANSWERED}


async def _sync_files() -> None:
    """What a file of the sync does: the follow step, the refresh, the recipes told."""
    async with run(SystemActor()) as tx:
        followed = await off_sync.follow_off_changes(tx)
        followed.add(await off_sync.refresh_off_fallbacks(tx, followed))
    await off_sync._tell_recipes(followed)  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("door", ["the agent's tool", "the route"])
async def test_an_edit_answers_with_the_numbers_its_own_refresh_gave(
    events_db: RealDb, door: str
) -> None:
    """Clearing one of four typed numbers hands the food to its product, so the
    answer reads the product's numbers, as the get_food that follows does."""
    plain = await _make_event_food(
        "Eggs", calories=100, protein_g=1, carbs_g=1, fat_g=1
    )
    product = await _event_product(plain, "Kirkland eggs")
    assert _pick(events_db, plain) is None
    if door == "the agent's tool":
        res = await call_tool(
            ME, "upsert_food", {"food_id": plain.id, "calories": None}
        )
        assert res.get("isError") is not True, text(res)
        answer = _numbers_of(res["structuredContent"])
    else:
        res = await _rest(
            events_db, "PATCH", f"/api/v1/foods/foods/{plain.id}", {"calories": None}
        )
        assert res.status_code == 200, res.text
        answer = _numbers_of(res.json())
    assert _pick(events_db, plain) == product.id
    assert answer == await _get_food_numbers(plain.id)
    assert {k: answer[k] for k in MACROS} == EVENT_MACROS


async def _merge_answer(
    real: RealDb, caller: str, keep: service.Food, drop: service.Food
) -> dict[str, Any]:
    ids: dict[str, Any] = {"keep_id": keep.id, "drop_id": drop.id}
    if caller == "the agent's tool":
        res = await call_tool(ME, "merge_foods", ids)
        assert res.get("isError") is not True, text(res)
        return _numbers_of(res["structuredContent"])
    paths = {
        "the merge route": "/api/v1/foods/merges",
        "the pair route": "/api/v1/foods/pair-merges",
    }
    got = await _rest(real, "POST", paths[caller], ids)
    assert got.status_code == 200, got.text
    return _numbers_of(got.json())


@pytest.mark.parametrize("caller", CALLERS)
async def test_a_merge_answers_with_the_numbers_its_follow_up_gave(
    events_db: RealDb, caller: str
) -> None:
    """The kept food has none of its own; the dropped one's product becomes its pick
    once the merge has committed. The answer is read after that."""
    keep = await _make_event_food("Penne")
    drop = await _make_event_food("Rigatoni")
    product = await _event_product(drop, "Barilla rigatoni")
    await _foods(lambda s: service.refresh_fallback(s, HH, [drop.id]))
    answer = await _merge_answer(events_db, caller, keep, drop)
    assert _pick(events_db, keep) == product.id
    assert answer == await _get_food_numbers(keep.id)
    assert {k: answer[k] for k in MACROS} == EVENT_MACROS


@pytest.mark.parametrize("caller", CALLERS)
async def test_a_merge_still_answers_when_its_follow_up_fails(
    events_db: RealDb, caller: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_args: object, **_kwargs: object) -> list[str]:
        raise RuntimeError("the follow-up failed")

    monkeypatch.setattr(recipe_follow, "_refresh", broken)
    keep = await _make_event_food("Penne")
    drop = await _make_event_food("Rigatoni")
    await _event_product(drop, "Barilla rigatoni")
    answer = await _merge_answer(events_db, caller, keep, drop)
    assert _pick(events_db, keep) is None
    assert answer == await _get_food_numbers(keep.id)


async def test_a_merge_answers_with_what_it_built_when_the_read_after_it_fails(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    keep = await _make_event_food("Penne")
    built = await _foods(lambda s: service.food_payload_of(s, HH, keep))

    async def broken(*_args: object, **_kwargs: object) -> dict[str, Any]:
        raise RuntimeError("the read failed")

    monkeypatch.setattr(service, "food_payload_of", broken)
    assert await service.payload_after_follow_up(ME, HH, built) == built


async def _a_product_to_take_out(real: RealDb) -> service.Food:
    """A product with no numbers of its own, scanned from Open Food Facts, filed under
    a plain food: taken out, it is a plain food that reads the row of its own code."""
    plain = await _make_event_food("Quail eggs")
    product = await _make_event_food(
        "Scanned eggs",
        generic_food_id=plain.id,
        nutrition_source="openfoodfacts",
        off_source_id=SCANNED,
    )
    _copy(real, [(SCANNED, _off_doc("Scanned eggs"), None)])
    return product


async def test_taking_a_product_out_answers_with_the_numbers_its_refresh_gave(
    events_db: RealDb,
) -> None:
    product = await _a_product_to_take_out(events_db)
    res = await call_tool(
        ME, "link_product", {"product_food_id": product.id, "food_id": None}
    )
    assert res.get("isError") is not True, text(res)
    answer = _numbers_of(res["structuredContent"])
    assert answer == await _get_food_numbers(product.id)
    assert (answer["calories"], answer["fat_g"]) == (410, 33)


async def test_an_edit_of_a_product_answers_with_its_own_numbers(
    events_db: RealDb,
) -> None:
    """The refresh an edit of a product makes changes its plain food, never the
    product: its answer is the row it saved."""
    plain = await _make_event_food("Eggs")
    product = await _event_product(plain, "Kirkland eggs", calories=300)
    res = await call_tool(ME, "upsert_food", {"food_id": product.id, "calories": 310})
    assert res.get("isError") is not True, text(res)
    answer = _numbers_of(res["structuredContent"])
    assert answer == await _get_food_numbers(product.id)
    assert answer["calories"] == 310


# ---- undoing a merge gives the kept food the last numbers it had


async def _a_kept_food_holding_the_last_off_numbers_of_a_row_that_is_gone(
    real: RealDb, name: str, **fields: Any
) -> service.Food:
    keep = await _make_event_food(
        name,
        nutrition_source="openfoodfacts",
        off_source_id=SCANNED,
        nutrition_basis="100g",
        **fields,
    )
    _copy(real, [(SCANNED, _off_doc(name), None)])
    await _sync_files()
    _copy(real, [])
    await _sync_files()
    assert _event_stored(real, keep)[1] == SCANNED
    return keep


def _only_action(real: RealDb) -> str:
    return str(
        real.scalar("select id::text from public.agent_actions where undone_at is null")
    )


async def test_an_undo_of_a_merge_that_brought_a_product_gives_back_the_last_off_numbers(
    events_db: RealDb,
) -> None:
    keep = await _a_kept_food_holding_the_last_off_numbers_of_a_row_that_is_gone(
        events_db, "Greek yogurt"
    )
    before = await _get_food_numbers(keep.id)
    assert (before["calories"], before["fat_g"]) == (410, 33)
    drop = await _make_event_food("Yoghurt greek")
    await _event_product(drop, "Store brand yogurt")
    res = await call_tool(ME, "merge_foods", {"keep_id": keep.id, "drop_id": drop.id})
    assert res.get("isError") is not True, text(res)
    assert (await _get_food_numbers(keep.id))["calories"] == 400
    undone = await undo_agent_action(HH, OWNER_ID, _only_action(events_db))
    assert undone.status == "undone"
    assert await _get_food_numbers(keep.id) == before
    await _sync_files()
    assert await _get_food_numbers(keep.id) == before


async def test_an_undo_of_a_merge_that_gave_typed_numbers_gives_back_the_last_off_numbers(
    events_db: RealDb,
) -> None:
    keep = await _a_kept_food_holding_the_last_off_numbers_of_a_row_that_is_gone(
        events_db, "Skyr"
    )
    before = await _get_food_numbers(keep.id)
    drop = await _make_event_food(
        "Skyr plain",
        calories=60,
        protein_g=11,
        carbs_g=4,
        fat_g=0,
        nutrition_basis="100g",
    )
    res = await call_tool(ME, "merge_foods", {"keep_id": keep.id, "drop_id": drop.id})
    assert res.get("isError") is not True, text(res)
    assert (await _get_food_numbers(keep.id))["calories"] == 60
    undone = await undo_agent_action(HH, OWNER_ID, _only_action(events_db))
    assert undone.status == "undone"
    assert await _get_food_numbers(keep.id) == before
    await _sync_files()
    assert await _get_food_numbers(keep.id) == before


async def test_an_undo_of_a_merge_leaves_a_pick_chosen_since(
    events_db: RealDb,
) -> None:
    """Something better was stored after the merge (here a different row): the undo
    does not put the old pair over it."""
    keep = await _a_kept_food_holding_the_last_off_numbers_of_a_row_that_is_gone(
        events_db, "Kefir"
    )
    drop = await _make_event_food("Kefir plain")
    await _event_product(drop, "Store kefir")
    res = await call_tool(ME, "merge_foods", {"keep_id": keep.id, "drop_id": drop.id})
    assert res.get("isError") is not True, text(res)
    newer = _off_doc("Kefir")
    newer["nutriments"]["energy-kcal_100g"] = 55
    events_db.execute(
        "update public.foods set fallback_product_id = null, "
        "fallback_off_code = '0000000000017', fallback_off = %s::jsonb where id = %s",
        (json.dumps(newer), keep.id),
    )
    undone = await undo_agent_action(HH, OWNER_ID, _only_action(events_db))
    assert undone.status == "undone"
    assert _event_stored(events_db, keep)[1] == "0000000000017"
    assert (await _get_food_numbers(keep.id))["calories"] == 55


async def test_an_undo_of_a_merge_lets_a_live_product_still_win(
    events_db: RealDb,
) -> None:
    """A product filed under the kept food since the merge is chosen by the refresh
    that follows the undo, over the pair the undo put back."""
    keep = await _a_kept_food_holding_the_last_off_numbers_of_a_row_that_is_gone(
        events_db, "Ayran"
    )
    drop = await _make_event_food("Ayran plain")
    await _event_product(drop, "Store ayran")
    res = await call_tool(ME, "merge_foods", {"keep_id": keep.id, "drop_id": drop.id})
    assert res.get("isError") is not True, text(res)
    newest = await _event_product(keep, "Bought ayran", calories=70)
    await _foods(lambda s: service.refresh_fallback(s, HH, [keep.id]))
    assert _pick(events_db, keep) == newest.id
    undone = await undo_agent_action(HH, OWNER_ID, _only_action(events_db))
    assert undone.status == "undone"
    assert _pick(events_db, keep) == newest.id
    assert (await _get_food_numbers(keep.id))["calories"] == 70


# ---- filing a plain food under another keeps its last Open Food Facts numbers


async def test_a_plain_food_filed_under_another_and_taken_out_keeps_its_last_off_numbers(
    events_db: RealDb,
) -> None:
    keep = await _a_kept_food_holding_the_last_off_numbers_of_a_row_that_is_gone(
        events_db, "Quark"
    )
    before = await _get_food_numbers(keep.id)
    assert (before["calories"], before["fat_g"]) == (410, 33)
    other = await _make_event_food("Dairy thing")
    res = await call_tool(
        ME, "link_product", {"product_food_id": keep.id, "food_id": other.id}
    )
    assert res.get("isError") is not True, text(res)
    # A product reads its own columns and is never refreshed; its pair stays.
    assert _event_stored(events_db, keep)[:2] == (None, SCANNED)
    assert (await _get_food_numbers(keep.id))["calories"] is None
    await _sync_files()
    assert _event_stored(events_db, keep)[:2] == (None, SCANNED)
    res = await call_tool(
        ME, "link_product", {"product_food_id": keep.id, "food_id": None}
    )
    assert res.get("isError") is not True, text(res)
    assert await _get_food_numbers(keep.id) == before


async def test_a_plain_food_filed_under_another_loses_a_product_pick(
    events_db: RealDb,
) -> None:
    """A product reads no fallback, so a product pick (here one left on a food that no
    longer has products) goes when the food becomes one."""
    plain = await _make_event_food("Eggs")
    elsewhere = await _make_event_food("Milk")
    product = await _event_product(elsewhere, "Organic milk")
    events_db.execute(
        "update public.foods set fallback_product_id = %s where id = %s",
        (product.id, plain.id),
    )
    assert _pick(events_db, plain) == product.id
    other = await _make_event_food("Dairy thing")
    res = await call_tool(
        ME, "link_product", {"product_food_id": plain.id, "food_id": other.id}
    )
    assert res.get("isError") is not True, text(res)
    assert _event_stored(events_db, plain) == (None, None, None)


# ---------------------------------------------------------------------------
# Filing a scanned product takes every food it needs before it writes one


async def _a_scanned_pair(
    real: RealDb, plain_first: bool
) -> tuple[service.Food, service.Food, service.Food]:
    """A plain food A, its scanned product P short of fat (the fill writes it), and
    a loose plain food B to file P under. A's id sorts before P's or after, as asked."""
    for n in range(200):
        plain = await _make_event_food(f"Quail eggs {n} {plain_first}")
        product = await _make_event_food(
            f"Scanned eggs {n} {plain_first}",
            generic_food_id=plain.id,
            calories=400,
            protein_g=20,
            carbs_g=2,
            nutrition_source="openfoodfacts",
            off_source_id=SCANNED,
            nutrition_basis="100g",
        )
        if (plain.id < product.id) is plain_first:
            break
        real.execute(
            "delete from public.foods where id in (%s, %s)", (product.id, plain.id)
        )
    else:  # pragma: no cover
        raise AssertionError("no pair of ids sorted the way asked")
    real.execute(
        "insert into public.food_barcodes (household_id, barcode, food_id) "
        "values (%s, %s, %s)",
        (HH, SCANNED, product.id),
    )
    _copy(real, [(SCANNED, _off_doc("Scanned eggs"), None)])
    return plain, product, await _make_event_food("Eggs to file under")


@pytest.mark.parametrize("scan_first", [True, False])
@pytest.mark.parametrize("plain_first", [True, False])
async def test_a_scan_and_an_edit_of_the_scanned_product_never_deadlock(
    events_db: RealDb,
    monkeypatch: pytest.MonkeyPatch,
    scan_first: bool,
    plain_first: bool,
) -> None:
    """Filing a scanned product under another food moves it off the plain food it is
    under now. An edit of the product takes that plain food and the product; the
    filing used to fill (write) the product and only then take the plain foods, so
    each waited for the other. The one that comes second now waits for the first, and
    both are answered, with the order of the ids either way."""
    _plain, product, target = await _a_scanned_pair(events_db, plain_first)
    entered, release = asyncio.Event(), asyncio.Event()
    if scan_first:
        original_add = service.add_product

        async def gated_add(*args: Any, **kwargs: Any) -> Any:
            entered.set()
            await release.wait()
            return await original_add(*args, **kwargs)

        monkeypatch.setattr(service, "add_product", gated_add)
    else:
        original_write = service.write_food

        async def gated_write(*args: Any, **kwargs: Any) -> Any:
            if not entered.is_set():
                entered.set()
                await release.wait()
            return await original_write(*args, **kwargs)

        monkeypatch.setattr(service, "write_food", gated_write)

    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(events_db), events_db) as client:
        client.cookies.set("nm_session", token)

        def scan() -> Any:
            return client.request(
                "POST",
                f"/api/v1/foods/foods/{target.id}/products",
                json={"barcode": SCANNED},
            )

        def edit() -> Any:
            return client.request(
                "PATCH", f"/api/v1/foods/foods/{product.id}", json={"calories": 401}
            )

        first, second = (scan, edit) if scan_first else (edit, scan)
        async with asyncio.timeout(60):
            started = asyncio.create_task(first())
            await asyncio.wait(
                [started, asyncio.create_task(entered.wait())],
                return_when=asyncio.FIRST_COMPLETED,
            )
            assert entered.is_set(), (await started).text
            queued = asyncio.create_task(second())
            await asyncio.sleep(0.5)
            release.set()
            answers = await asyncio.gather(started, queued)
    by_call = dict(zip((first, second), answers, strict=True))
    assert [by_call[scan].status_code, by_call[edit].status_code] == [201, 200], [
        a.text for a in answers
    ]
    assert (
        events_db.scalar(
            "select generic_food_id::text from public.foods where id = %s",
            (product.id,),
        )
        == target.id
    )


@pytest.mark.parametrize("plain_first", [True, False])
async def test_filing_a_scanned_product_takes_every_food_it_needs_in_its_first_lock_step(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch, plain_first: bool
) -> None:
    """The product the barcode names, the plain food it is under and the food it goes
    under are held together, in id order, before the fill writes the product."""
    plain, product, target = await _a_scanned_pair(events_db, plain_first)
    locks = _Locks(monkeypatch)
    locked_before_each_write: list[int] = []
    fill = FoodsStore.set_food_off_nutrition

    async def traced_fill(store: FoodsStore, *args: Any, **kwargs: Any) -> Any:
        locked_before_each_write.append(len(locks.calls))
        return await fill(store, *args, **kwargs)

    monkeypatch.setattr(FoodsStore, "set_food_off_nutrition", traced_fill)
    filed, _made_usual, left = await _foods(
        lambda s: service.file_scanned_product(s, HH, target.id, SCANNED)
    )
    assert filed.id == product.id
    assert left == plain.id
    assert set(locks.calls[0]) == {plain.id, product.id, target.id}
    assert locks.problems() == []
    # the fill wrote the product (it was short of fat), after those locks were taken
    assert locked_before_each_write
    assert min(locked_before_each_write) >= 1


async def test_filing_a_barcode_no_food_has_yet_takes_the_food_it_goes_under(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The product made for it is a row nobody else can hold, so only the food that
    exists is taken first."""
    target = await _make_event_food("Eggs to file under")
    _copy(events_db, [(SCANNED, _off_doc("Scanned eggs"), None)])
    locks = _Locks(monkeypatch)
    filed, _made_usual, left = await _foods(
        lambda s: service.file_scanned_product(s, HH, target.id, SCANNED)
    )
    assert left is None
    assert set(locks.calls[0]) == {target.id}
    assert locks.problems(own={filed.id}) == []
    assert (
        events_db.scalar(
            "select generic_food_id::text from public.foods where id = %s", (filed.id,)
        )
        == target.id
    )


async def test_filing_a_barcode_that_lands_on_a_food_by_its_name_holds_that_food_first(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No food has the barcode yet, but one is called what the row is: the fill
    attaches it there, so that food and the plain food it is under are held first."""
    plain = await _make_event_food("Quail eggs")
    named = await _event_product(plain, "Scanned eggs")
    target = await _make_event_food("Eggs to file under")
    _copy(events_db, [(SCANNED, _off_doc("Scanned eggs"), None)])
    locks = _Locks(monkeypatch)
    filed, _made_usual, left = await _foods(
        lambda s: service.file_scanned_product(s, HH, target.id, SCANNED)
    )
    assert filed.id == named.id
    assert left == plain.id
    assert set(locks.calls[0]) == {plain.id, named.id, target.id}
    assert locks.problems() == []


async def test_filing_a_scanned_product_holds_no_lock_while_it_looks_the_barcode_up(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = await _make_event_food("Eggs to file under")
    locks = _Locks(monkeypatch)
    held_at_lookup: list[int] = []

    async def lookup(_code: str) -> dict[str, Any]:
        held_at_lookup.append(len(locks.calls))
        return _off_doc("Scanned eggs")

    await _foods(
        lambda s: service.file_scanned_product(s, HH, target.id, SCANNED, lookup=lookup)
    )
    assert held_at_lookup == [0]
    assert set(locks.calls[0]) == {target.id}  # taken after the lookup, not never


# ---------------------------------------------------------------------------
# A usual typed by hand on a food that holds a pick takes its numbers


async def test_numbers_typed_by_hand_on_a_food_that_holds_a_pick_clear_the_pick(
    events_db: RealDb,
) -> None:
    plain = await _make_event_food("Eggs")
    product = await _event_product(plain, "Kirkland eggs")
    await _foods(lambda s: service.refresh_fallback(s, HH, [plain.id]))
    assert _pick(events_db, plain) == product.id
    res = await _rest(
        events_db,
        "POST",
        "/api/v1/foods/usuals",
        {
            "by_hand": {
                "name": "Eggs",
                "basis": "per_100g",
                "calories": "150",
                "protein_g": "12",
                "carbs_g": "1",
                "fat_g": "10",
            }
        },
    )
    assert res.status_code == 201, res.text
    assert _event_stored(events_db, plain) == (None, None, None)
    assert (await _get_food_numbers(plain.id))["calories"] == 150


async def test_archiving_a_plain_food_tells_the_recipes_reading_a_product_it_unfiles(
    events_db: RealDb,
) -> None:
    """A product keeps the Open Food Facts pair it held as a plain food, which it does
    not read while it is filed. Unfiled by the archive of its plain food it reads that
    pair again, though nothing stored changed: the meal planned from a recipe of it
    follows."""
    plain = await _make_event_food("Quail eggs")
    scanned = await _make_event_food(
        "Scanned eggs", nutrition_source="openfoodfacts", off_source_id=SCANNED
    )
    _copy(events_db, [(SCANNED, _off_doc("Scanned eggs"), None)])
    await _foods(lambda s: service.refresh_fallback(s, HH, [scanned.id]))
    assert _event_stored(events_db, scanned)[1] == SCANNED
    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(events_db), events_db) as client:
        client.cookies.set("nm_session", token)
        _recipe, meal = await _plan_a_meal(client, scanned.id, "Scanned omelette")
        assert (
            events_db.scalar("select calories from public.meals where id = %s", (meal,))
            == 410
        )
        filed = await call_tool(
            ME, "link_product", {"product_food_id": scanned.id, "food_id": plain.id}
        )
        assert filed.get("isError") is not True, text(filed)
        assert (
            events_db.scalar("select calories from public.meals where id = %s", (meal,))
            is None
        )
        archived = await client.request(
            "PATCH", f"/api/v1/foods/foods/{plain.id}", json={"archived": True}
        )
        assert archived.status_code == 200, archived.text
    assert (
        events_db.scalar("select calories from public.meals where id = %s", (meal,))
        == 410
    )


def _lookup_numbers(answer: str) -> dict[str, float]:
    """The four macros a lookup answers with (Open Food Facts' own words)."""
    found = re.search(
        r"Calories: ([\d.]+) kcal · Protein: ([\d.]+) g · Carbs: ([\d.]+) g · "
        r"Fat: ([\d.]+) g",
        answer,
    )
    assert found is not None, answer
    keys = ("calories", "protein_g", "carbs_g", "fat_g")
    return {k: float(v) for k, v in zip(keys, found.groups(), strict=True)}


async def test_a_lookup_answers_what_get_food_reads_next_for_a_plain_food_holding_a_pair(
    events_db: RealDb,
) -> None:
    """The lookup answers with the row Open Food Facts holds, never with a household
    food's own record, so no stored pick shows in it. For a plain food whose numbers
    are the stored pair's, it says what ``get_food`` says before and after."""
    keep = await _a_kept_food_holding_the_last_off_numbers_of_a_row_that_is_gone(
        events_db, "Quark"
    )
    events_db.execute(
        "insert into public.food_barcodes (household_id, barcode, food_id) "
        "values (%s, %s, %s)",
        (HH, SCANNED, keep.id),
    )
    _copy(events_db, [(SCANNED, _off_doc("Quark"), None)])
    before = await _get_food_numbers(keep.id)
    res = await call_tool(ME, "lookup_barcode", {"barcode": SCANNED})
    assert res.get("isError") is not True, text(res)
    after = await _get_food_numbers(keep.id)
    said = _lookup_numbers(text(res))
    assert before == after
    assert {k: after[k] for k in said} == said


async def test_a_lookup_that_fills_a_product_says_what_it_filled_and_get_food_reads_it(
    events_db: RealDb,
) -> None:
    """A product short of fat is filled with the fat Open Food Facts gives and keeps the
    numbers a person typed: the answer is Open Food Facts' row, and the fat it names
    is the one ``get_food`` reads next."""
    _plain, product = await _a_scanned_product_short_of_fat(events_db)
    res = await call_tool(ME, "lookup_barcode", {"barcode": SCANNED})
    assert res.get("isError") is not True, text(res)
    said = _lookup_numbers(text(res))
    got = await _get_food_numbers(product.id)
    assert got["fat_g"] == said["fat_g"]
    assert got["calories"] == 400  # typed, so kept; the answer's 410 is the row's own


# ---------------------------------------------------------------------------
# A merge keeps the numbers the dropped food read from Open Food Facts

OAT_CODE = "7394376616228"
RICE_CODE = "7394376616303"
OAT_MILK = {"calories": 46, "protein_g": 1, "carbs_g": 6.6, "fat_g": 1.5}
RICE_MILK = {"calories": 50, "protein_g": 0.5, "carbs_g": 9, "fat_g": 1}
UNKNOWN_MACROS: dict[str, Any] = dict.fromkeys(MACROS)
# What a scan of the oat milk leaves on a food: three of its numbers, and the code.
OAT_OWN: dict[str, Any] = {
    "nutrition_source": "openfoodfacts",
    "off_source_id": OAT_CODE,
    "nutrition_basis": "100g",
    "calories": 46,
    "protein_g": 1,
    "carbs_g": 6.6,
}
CUSTOM_MACROS: dict[str, Any] = {
    "nutrition_source": "manual",
    "nutrition_basis": "100g",
    "calories": 70,
    "protein_g": 2,
    "carbs_g": 8,
    "fat_g": 3,
}


def _off_milk(name: str, per_100: Mapping[str, float]) -> dict[str, Any]:
    return {
        "product_name": name,
        "nutriments": {
            "energy-kcal_100g": per_100["calories"],
            "proteins_100g": per_100["protein_g"],
            "carbohydrates_100g": per_100["carbs_g"],
            "fat_100g": per_100["fat_g"],
        },
    }


def _oat_copy(real: RealDb, oat: Mapping[str, float] = OAT_MILK) -> None:
    """The Open Food Facts copy holds the oat milk and a rice milk, both of the
    concept ``en:milk-substitute``."""
    _copy(
        real,
        [
            (OAT_CODE, _off_milk("Oat milk", oat), "en:milk-substitute"),
            (RICE_CODE, _off_milk("Rice milk", RICE_MILK), "en:milk-substitute"),
        ],
    )


def _hold_pair(
    real: RealDb, food: service.Food, code: str = OAT_CODE, per_100: Any = OAT_MILK
) -> None:
    """What ``refresh_fallback`` stores for a food that reads a row of the copy."""
    real.execute(
        "update public.foods set fallback_product_id = null, fallback_off_code = %s, "
        "fallback_off = %s::jsonb where id = %s",
        (
            code,
            json.dumps(
                _off_milk("Rice milk" if code == RICE_CODE else "Oat milk", per_100)
            ),
            food.id,
        ),
    )


async def _reads(food_id: str) -> dict[str, Any]:
    got = await _get_food_numbers(food_id)
    return {k: got[k] for k in MACROS}


async def _oat_milks(real: RealDb, shape: str) -> tuple[service.Food, service.Food]:
    """ "Oat milk" (kept, no numbers) and "Oat-milk" (dropped), which reads 46, 1, 6.6
    and 1.5 through the pair it stores: with its own code and three numbers of its own
    (``typed``), or with none of its own, matched by its concept (``concept``)."""
    _oat_copy(real)
    keep = await _make_event_food("Oat milk")
    if shape == "typed":
        drop = await _make_event_food("Oat-milk", **OAT_OWN)
    else:
        drop = await _make_event_food("Oat-milk")
        real.execute(
            "update public.foods set concept = 'en:milk-substitute', "
            "concept_source = 'name' where id = %s",
            (drop.id,),
        )
    await _foods(lambda s: service.refresh_fallback(s, HH, [drop.id]))
    assert _event_stored(real, drop)[1] == OAT_CODE
    assert await _reads(drop.id) == OAT_MILK
    assert await _reads(keep.id) == UNKNOWN_MACROS
    return keep, drop


@pytest.mark.parametrize("shape", ["typed", "concept"])
@pytest.mark.parametrize("caller", CALLERS)
async def test_a_merge_keeps_the_numbers_the_dropped_food_read_from_open_food_facts(
    events_db: RealDb, caller: str, shape: str
) -> None:
    keep, drop = await _oat_milks(events_db, shape)
    answer = await _merge_answer(events_db, caller, keep, drop)
    assert await _reads(keep.id) == OAT_MILK
    assert {k: answer[k] for k in MACROS} == OAT_MILK
    product, code, document = _event_stored(events_db, keep)
    assert (product, code) == (None, OAT_CODE)
    assert document["product_name"] == "Oat milk"
    # the kept food never takes the dropped food's code: the sync follows its pair
    assert (
        events_db.scalar(
            "select off_source_id from public.foods where id = %s", (keep.id,)
        )
        is None
    )
    # neither a refresh nor a sync repairs or loses it
    assert await _foods(lambda s: service.refresh_fallback(s, HH, [keep.id])) == []
    await _sync_files()
    assert await _reads(keep.id) == OAT_MILK
    # and the pair follows its row
    _oat_copy(events_db, {**OAT_MILK, "calories": 48})
    await _sync_files()
    assert (await _reads(keep.id))["calories"] == 48


async def test_the_meals_planned_from_a_recipe_of_the_dropped_food_keep_what_it_read(
    events_db: RealDb,
) -> None:
    keep, drop = await _oat_milks(events_db, "typed")
    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(events_db), events_db) as client:
        client.cookies.set("nm_session", token)
        _recipe, meal = await _plan_a_meal(client, drop.id, "Oat porridge")

        def planned() -> tuple[float, ...]:
            row = events_db.rows(
                "select calories::float8, protein_g::float8, carbs_g::float8, "
                "fat_g::float8 from public.meals where id = %s",
                (meal,),
            )[0]
            return tuple(round(v, 6) for v in row)

        assert planned() == (46, 1, 6.6, 1.5)
        res = await call_tool(
            ME, "merge_foods", {"keep_id": keep.id, "drop_id": drop.id}
        )
        assert res.get("isError") is not True, text(res)
        assert planned() == (46, 1, 6.6, 1.5)


# What goes with the numbers, and what does not. Each case is a merge of "Oat-milk"
# into "Oat milk": the pair the kept food holds right after the merge (before its
# follow-up) and what it reads once the follow-up has run.


async def _case_nothing_in_the_way(real: RealDb) -> tuple[service.Food, service.Food]:
    return (
        await _make_event_food("Oat milk"),
        await _make_event_food("Oat-milk", **OAT_OWN),
    )


async def _case_the_dropped_food_has_no_numbers(
    real: RealDb,
) -> tuple[service.Food, service.Food]:
    return await _make_event_food("Oat milk"), await _make_event_food("Oat-milk")


async def _case_the_kept_food_has_custom_numbers(
    real: RealDb,
) -> tuple[service.Food, service.Food]:
    return (
        await _make_event_food("Oat milk", **CUSTOM_MACROS),
        await _make_event_food("Oat-milk", **OAT_OWN),
    )


async def _case_the_kept_food_has_a_number_of_its_own(
    real: RealDb,
) -> tuple[service.Food, service.Food]:
    return (
        await _make_event_food(
            "Oat milk", calories=10, nutrition_source="manual", nutrition_basis="100g"
        ),
        await _make_event_food("Oat-milk", **OAT_OWN),
    )


async def _case_the_kept_food_has_a_number_the_dropped_food_lacks(
    real: RealDb,
) -> tuple[service.Food, service.Food]:
    return (
        await _make_event_food(
            "Oat milk", calories=10, nutrition_source="manual", nutrition_basis="100g"
        ),
        await _make_event_food("Oat-milk"),
    )


async def _case_the_kept_food_has_a_pair_of_its_own(
    real: RealDb,
) -> tuple[service.Food, service.Food]:
    keep = await _make_event_food("Oat milk")
    _hold_pair(real, keep, RICE_CODE, RICE_MILK)
    return keep, await _make_event_food("Oat-milk", **OAT_OWN)


async def _case_the_kept_food_has_a_product_pick(
    real: RealDb,
) -> tuple[service.Food, service.Food]:
    keep = await _make_event_food("Oat milk")
    await _event_product(keep, "Bought oat milk")
    await _foods(lambda s: service.refresh_fallback(s, HH, [keep.id]))
    assert _pick(real, keep) is not None
    return keep, await _make_event_food("Oat-milk", **OAT_OWN)


async def _case_the_dropped_food_is_a_quick_log(
    real: RealDb,
) -> tuple[service.Food, service.Food]:
    return (
        await _make_event_food("Oat milk"),
        await _make_event_food(
            "Oat-milk",
            quick_logged=True,
            calories=120,
            nutrition_source="manual",
            nutrition_basis="100g",
        ),
    )


async def _case_the_dropped_food_has_custom_numbers_and_a_stale_pair(
    real: RealDb,
) -> tuple[service.Food, service.Food]:
    return await _make_event_food("Oat milk"), await _make_event_food(
        "Oat-milk", **CUSTOM_MACROS
    )


async def _case_the_dropped_food_is_a_product(
    real: RealDb,
) -> tuple[service.Food, service.Food]:
    plain = await _make_event_food("Milk")
    return await _make_event_food("Oat milk"), await _make_event_food(
        "Oat-milk", generic_food_id=plain.id
    )


async def _case_the_kept_food_is_a_product(
    real: RealDb,
) -> tuple[service.Food, service.Food]:
    plain = await _make_event_food("Milk")
    return await _make_event_food(
        "Oat milk", generic_food_id=plain.id
    ), await _make_event_food("Oat-milk", **OAT_OWN)


async def _case_the_dropped_food_has_all_four_numbers_of_its_own(
    real: RealDb,
) -> tuple[service.Food, service.Food]:
    return await _make_event_food("Oat milk"), await _make_event_food(
        "Oat-milk", **OAT_OWN, fat_g=1.5
    )


# (builder, the pair the kept food holds right after the merge, what it reads once
# the follow-up has run); the dropped food holds the oat milk pair in each
_PAIR_RULE = [
    pytest.param(_case_nothing_in_the_way, OAT_CODE, OAT_MILK, id="the pair goes"),
    pytest.param(
        _case_the_dropped_food_has_no_numbers,
        OAT_CODE,
        OAT_MILK,
        id="the pair goes though the dropped food has no numbers",
    ),
    pytest.param(
        _case_the_kept_food_has_custom_numbers,
        None,
        {"calories": 70, "protein_g": 2, "carbs_g": 8, "fat_g": 3},
        id="custom numbers on the kept food stay",
    ),
    pytest.param(
        _case_the_kept_food_has_a_number_of_its_own,
        None,
        {**UNKNOWN_MACROS, "calories": 10},
        id="a number of its own on the kept food stays",
    ),
    pytest.param(
        _case_the_kept_food_has_a_number_the_dropped_food_lacks,
        None,
        {**UNKNOWN_MACROS, "calories": 10},
        id="a number of its own on the kept food stays, the dropped food has none",
    ),
    pytest.param(
        _case_the_kept_food_has_a_pair_of_its_own,
        RICE_CODE,
        RICE_MILK,
        id="the kept food's own pair stays",
    ),
    pytest.param(
        _case_the_kept_food_has_a_product_pick,
        None,
        EVENT_MACROS,
        id="the kept food's product pick stays, with no pair beside it",
    ),
    pytest.param(
        _case_the_dropped_food_is_a_quick_log,
        None,
        UNKNOWN_MACROS,
        id="a quick log gives nothing",
    ),
    pytest.param(
        _case_the_dropped_food_has_custom_numbers_and_a_stale_pair,
        None,
        {"calories": 70, "protein_g": 2, "carbs_g": 8, "fat_g": 3},
        id="custom numbers coming over clear a pair",
    ),
    pytest.param(
        _case_the_dropped_food_is_a_product,
        None,
        UNKNOWN_MACROS,
        id="a product's unread pair is not taken",
    ),
    pytest.param(
        _case_the_kept_food_is_a_product,
        None,
        {**OAT_MILK, "fat_g": None},
        id="a kept food that is a product takes none",
    ),
    pytest.param(
        _case_the_dropped_food_has_all_four_numbers_of_its_own,
        None,
        OAT_MILK,
        id="four numbers of its own need no pair",
    ),
]


@pytest.mark.parametrize(("build", "kept", "reads"), _PAIR_RULE)
async def test_a_merge_takes_the_dropped_foods_pair_only_with_numbers_it_stands_on(
    events_db: RealDb,
    build: Callable[[RealDb], Awaitable[tuple[service.Food, service.Food]]],
    kept: str | None,
    reads: dict[str, Any],
) -> None:
    _oat_copy(events_db)
    keep, drop = await build(events_db)
    _hold_pair(events_db, drop)
    held_product = _pick(events_db, keep)
    await _foods(lambda s: service.merge_foods(s, HH, keep.id, drop.id))
    product, code, document = _event_stored(events_db, keep)
    assert (product, code) == (held_product, kept)
    # never half a pair, and never a pair beside a product pick
    assert (code is None) == (document is None)
    assert product is None or code is None
    await service.refresh_after_commit(ME, HH, [keep.id, drop.id])
    assert await _reads(keep.id) == reads
    assert await _foods(lambda s: service.refresh_fallback(s, HH, [keep.id])) == []


async def test_a_merge_does_not_take_the_dropped_foods_code(events_db: RealDb) -> None:
    keep, drop = await _oat_milks(events_db, "typed")
    await _foods(lambda s: service.merge_foods(s, HH, keep.id, drop.id))
    assert (
        events_db.scalar(
            "select off_source_id from public.foods where id = %s", (keep.id,)
        )
        is None
    )
    assert _event_stored(events_db, keep)[1] == OAT_CODE


async def test_a_pair_merge_whose_picks_gave_the_kept_food_numbers_takes_no_pair(
    events_db: RealDb,
) -> None:
    """The person picked the dropped food's calories for a kept food that has some of
    its own: those numbers stand, and the pair of the food they came from is left."""
    _oat_copy(events_db)
    keep = await _make_event_food(
        "Oat milk", calories=50, nutrition_source="manual", nutrition_basis="100g"
    )
    drop = await _make_event_food("Oat-milk", **OAT_OWN)
    _hold_pair(events_db, drop)
    res = await _rest(
        events_db,
        "POST",
        "/api/v1/foods/pair-merges",
        {"keep_id": keep.id, "drop_id": drop.id, "picks": {"calories": drop.id}},
    )
    assert res.status_code == 200, res.text
    assert _event_stored(events_db, keep) == (None, None, None)
    assert await _reads(keep.id) == {**UNKNOWN_MACROS, "calories": 46}


async def test_a_merge_that_brought_a_pair_is_followed_by_a_merge_that_brings_a_product(
    events_db: RealDb,
) -> None:
    keep, drop = await _oat_milks(events_db, "typed")
    other = await _make_event_food("Oat drink")
    product = await _event_product(other, "Bought oat drink")
    for dropped in (drop, other):
        res = await call_tool(
            ME, "merge_foods", {"keep_id": keep.id, "drop_id": dropped.id}
        )
        assert res.get("isError") is not True, text(res)
        if dropped is drop:
            assert _event_stored(events_db, keep)[1] == OAT_CODE
    # the product wins, and the pair is gone with it: never both
    assert _event_stored(events_db, keep) == (product.id, None, None)
    assert await _reads(keep.id) == EVENT_MACROS


async def test_a_merge_that_brought_a_pair_is_followed_by_a_merge_that_brings_custom_numbers(
    events_db: RealDb,
) -> None:
    keep, drop = await _oat_milks(events_db, "typed")
    other = await _make_event_food("Oat drink", **CUSTOM_MACROS)
    for dropped in (drop, other):
        res = await call_tool(
            ME, "merge_foods", {"keep_id": keep.id, "drop_id": dropped.id}
        )
        assert res.get("isError") is not True, text(res)
        if dropped is drop:
            assert _event_stored(events_db, keep)[1] == OAT_CODE
    assert _event_stored(events_db, keep) == (None, None, None)
    assert await _reads(keep.id) == {k: CUSTOM_MACROS[k] for k in MACROS}


async def test_a_merge_that_brings_a_pair_takes_no_lock_a_merge_without_one_does_not(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    keep, drop = await _oat_milks(events_db, "typed")
    plain_keep = await _make_event_food("Rice")
    plain_drop = await _make_event_food("Rice-grain", calories=130, protein_g=3)
    locks = _Locks(monkeypatch)
    await _foods(lambda s: service.merge_foods(s, HH, keep.id, drop.id))
    with_a_pair = [sorted(call.values()) for call in locks.calls]
    assert _event_stored(events_db, keep)[1] == OAT_CODE
    assert locks.problems() == []
    locks.calls.clear()
    await _foods(lambda s: service.merge_foods(s, HH, plain_keep.id, plain_drop.id))
    assert with_a_pair == [sorted(call.values()) for call in locks.calls]
    assert with_a_pair  # the kept and the dropped food, held ``for update``
    assert "update" in with_a_pair[0]


async def _row_of(real: RealDb, food_id: str) -> Any:
    """Everything a food row holds but the time it was last written."""
    return real.scalar(
        "select to_jsonb(f) - 'updated_at' from public.foods f where id = %s",
        (food_id,),
    )


@pytest.mark.parametrize("sync", [False, True], ids=["as it was", "numbers synced"])
@pytest.mark.parametrize("shape", ["typed", "concept"])
async def test_an_undo_of_a_merge_gives_both_foods_back_what_they_held(
    events_db: RealDb, shape: str, sync: bool
) -> None:
    keep, drop = await _oat_milks(events_db, shape)
    held = {f.id: await _row_of(events_db, f.id) for f in (keep, drop)}
    res = await call_tool(ME, "merge_foods", {"keep_id": keep.id, "drop_id": drop.id})
    assert res.get("isError") is not True, text(res)
    assert await _reads(keep.id) == OAT_MILK
    if sync:
        # the row changed after the merge: the sync gives the kept food its numbers
        _oat_copy(events_db, {**OAT_MILK, "calories": 48})
        await _sync_files()
        assert (await _reads(keep.id))["calories"] == 48
    undone = await undo_agent_action(HH, OWNER_ID, _only_action(events_db))
    assert undone.status == "undone"
    assert await _row_of(events_db, keep.id) == held[keep.id]
    assert await _reads(keep.id) == UNKNOWN_MACROS
    # the dropped food is live again and reads a pair, as it did
    live = await _row_of(events_db, drop.id)
    assert live["archived_at"] is None
    assert live["fallback_off_code"] == OAT_CODE
    if not sync:
        assert live == held[drop.id]
        assert await _reads(drop.id) == OAT_MILK
    await _sync_files()
    assert await _reads(keep.id) == UNKNOWN_MACROS


# ============================================================================
# The four macros a write that names a food needs, on real Postgres: ``require_numbers``
# for a new food, an existing one, a short usual product and two adds at once, with the
# flag on and off, and what a refusal leaves behind (nothing).
# ============================================================================

FULL = {
    "basis": "per_100g",
    "calories": "120",
    "protein_g": "4",
    "carbs_g": "20",
    "fat_g": "2",
}


@pytest.fixture
def foods(real_db: RealDb) -> dict[str, str]:
    seed_household(real_db)
    return seed_macro_foods(real_db)


def macros(**over: Any) -> Any:
    return service.MacroInput(**{**FULL, **over})


async def required(
    food_id: str, sent: Any = None, *, make: str | None = None
) -> service.Food:
    """``require_numbers`` for a food (or a new one by name) in one transaction."""
    async with run(ME) as tx:
        store = FoodsStore(tx)
        if make is not None:
            food = await service.find_or_create_manual_food(store, HH, "food", make)
        else:
            food = await service.find_food_by_id(store, HH, food_id)
        return await service.require_numbers(store, HH, food, sent)


def stored(real: RealDb, food_id: str) -> tuple[Any, ...]:
    return real.rows(
        "select calories, protein_g, carbs_g, fat_g, nutrition_source, "
        "nutrition_basis, quick_logged from public.foods where id = %s",
        (food_id,),
    )[0]


def count_foods(real: RealDb) -> int:
    return real.scalar("select count(*) from public.foods")


# ---- a food with all four macros


@pytest.mark.parametrize("strict", [False, True])
async def test_a_food_with_all_four_macros_passes_and_its_numbers_are_kept(
    real_db: RealDb, foods: dict[str, str], strict: bool
) -> None:
    set_strict_macros(real_db, strict)
    before = stored(real_db, foods["rice"])
    got = await required(foods["rice"], macros(calories="999"))
    assert got.id == foods["rice"]
    assert stored(real_db, foods["rice"]) == before


async def test_a_supply_needs_no_numbers(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    got = await required(foods["salt"], macros())
    assert got.kind == "supply"
    assert stored(real_db, foods["salt"])[:4] == (None, None, None, None)


async def test_the_flag_on_changes_no_row_until_an_act_is_tried(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    """Switching it on over foods without numbers writes nothing and reads fine; the
    first act that would use one is the one that is refused, and it changes nothing."""

    def rows() -> dict[str, tuple[int, str]]:
        # The switch itself is a row of the flags table.
        return {
            k: v for k, v in table_state(real_db).items() if k != "feature_flag_values"
        }

    before = rows()
    set_strict_macros(real_db, True)
    async with run(ME) as tx:
        read = await service.effective_foods_by_ids(
            FoodsStore(tx), HH, list(foods.values())
        )
    assert read[foods["pasta"]].food.protein_g is None
    assert rows() == before
    with pytest.raises(ApiError) as refused:
        await required(foods["pasta"])
    assert refused.value.code == Code.needs_macros
    assert rows() == before


# ---- a short food


async def test_a_short_food_is_refused_with_the_flag_on_naming_what_is_missing(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    with pytest.raises(ApiError) as refused:
        await required(foods["pasta"])
    err = refused.value
    assert err.code == Code.needs_macros
    assert err.ext["missing"] == ["protein_g", "carbs_g", "fat_g"]
    assert err.ext["food_id"] == foods["pasta"]
    assert err.ext["foods"] == [
        {
            "food_id": foods["pasta"],
            "name": "Dry Pasta",
            "missing": ["protein_g", "carbs_g", "fat_g"],
        }
    ]
    assert "Dry Pasta" in str(err.detail)
    assert "protein, carbs and fat" in str(err.detail)


async def test_a_short_food_is_left_as_it_is_with_the_flag_off(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, False)
    before = stored(real_db, foods["pasta"])
    got = await required(foods["pasta"])
    assert got.id == foods["pasta"]
    assert stored(real_db, foods["pasta"]) == before


async def test_a_food_with_nothing_names_all_four(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    with pytest.raises(ApiError) as refused:
        await required(foods["tea"])
    assert refused.value.ext["missing"] == MACRO_FIELDS


MACRO_FIELDS = ["calories", "protein_g", "carbs_g", "fat_g"]


async def test_a_refusal_for_an_agent_names_the_food_and_upsert_food(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    with pytest.raises(ApiError) as refused:
        await required(foods["pasta"])
    said = str(cast("Any", to_tool_result(refused.value).content[0]).text)
    assert said.startswith("Error: Dry Pasta needs its protein, carbs and fat")
    assert "upsert_food" in said
    assert f"food_id {foods['pasta']}" in said
    assert "call upsert_food with it" in said


# ---- typed macros


@pytest.mark.parametrize("strict", [False, True])
async def test_typed_macros_are_saved_as_the_foods_custom_numbers(
    real_db: RealDb, foods: dict[str, str], strict: bool
) -> None:
    set_strict_macros(real_db, strict)
    got = await required(foods["pasta"], macros(calories="371"))
    assert got.id == foods["pasta"]
    # the four typed values replace the one it had; it is typed, so manual
    assert stored(real_db, foods["pasta"]) == (371, 4, 20, 2, "manual", "100g", False)


async def test_typed_macros_per_serving_are_stored_per_100(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    sent = macros(
        basis="per_serving", serving_amount="50", serving_unit="g", calories="100"
    )
    await required(foods["tea"], sent)
    assert stored(real_db, foods["tea"])[:4] == (200, 8, 40, 4)
    assert stored(real_db, foods["tea"])[5] == "100g"


async def test_typed_macros_end_a_quick_logs_mark(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    real_db.execute(
        "update public.foods set quick_logged = true where id = %s", (foods["pasta"],)
    )
    await required(foods["pasta"], macros())
    assert stored(real_db, foods["pasta"])[6] is False


async def test_typed_macros_for_a_new_food_make_it_with_them(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    made = await required("", macros(), make="Lentils")
    assert stored(real_db, made.id)[:5] == (120, 4, 20, 2, "manual")


async def test_a_new_food_without_macros_is_refused_and_not_made(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    before = count_foods(real_db)
    with pytest.raises(ApiError) as refused:
        await required("", make="Lentils")
    assert refused.value.code == Code.needs_macros
    # the food is rolled back with the refusal: an id for it would name nothing
    assert refused.value.ext["food_id"] is None
    assert refused.value.ext["missing"] == MACRO_FIELDS
    assert "Lentils is new to your household" in str(refused.value.detail)
    assert count_foods(real_db) == before
    assert (
        real_db.scalar("select count(*) from public.foods where name = 'Lentils'") == 0
    )


async def test_a_new_food_with_the_flag_off_is_made_without_numbers(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    made = await required("", make="Lentils")
    assert stored(real_db, made.id)[:4] == (None, None, None, None)


@pytest.mark.parametrize("strict", [False, True])
async def test_bad_typed_macros_refuse_and_save_nothing(
    real_db: RealDb, foods: dict[str, str], strict: bool
) -> None:
    set_strict_macros(real_db, strict)
    before = stored(real_db, foods["pasta"])
    with pytest.raises(ApiError) as refused:
        await required(foods["pasta"], macros(protein_g="-1"))
    assert refused.value.code == Code.invalid_input
    assert refused.value.ext == {"field": "protein_g"}
    assert stored(real_db, foods["pasta"]) == before


# ---- one table of the equivalent forms of a typed value (numbers)

VALUES = [
    ("0", 0),
    ("-0", 0),
    ("007", 7),
    (" 7 ", 7),
    ("0.1", 0.1),
    ("20000", 20000),
    ("", "Enter the calories."),
    ("-1", "The calories must be a number, zero or more."),
    ("1,5", "The calories must be a number, zero or more."),
    ("NaN", "The calories must be a number, zero or more."),
    ("Infinity", "The calories must be a number, zero or more."),
    ("٣", "The calories must be a number, zero or more."),
    ("1e9", "The calories must be a number from 0 to 20000."),
    ("9007199254740993", "The calories must be a number from 0 to 20000."),
    ("20000.5", "The calories must be a number from 0 to 20000."),
]


@pytest.mark.parametrize(("typed", "result"), VALUES)
async def test_a_typed_value_is_a_number_from_zero_to_its_limit(
    real_db: RealDb, foods: dict[str, str], typed: str, result: Any
) -> None:
    before = stored(real_db, foods["tea"])
    sent = macros(calories=typed)
    if isinstance(result, str):
        with pytest.raises(ApiError) as refused:
            await required(foods["tea"], sent)
        assert refused.value.detail == result
        assert refused.value.ext == {"field": "calories"}
        assert stored(real_db, foods["tea"]) == before
    else:
        await required(foods["tea"], sent)
        assert float(stored(real_db, foods["tea"])[0]) == float(result)


@pytest.mark.parametrize(
    ("field", "typed", "message"),
    [
        ("protein_g", "5000.1", "The protein must be a number from 0 to 5000."),
        ("carbs_g", "5001", "The carbs must be a number from 0 to 5000."),
        ("fat_g", "1e9", "The fat must be a number from 0 to 5000."),
    ],
)
async def test_each_macro_has_its_own_limit(
    real_db: RealDb, foods: dict[str, str], field: str, typed: str, message: str
) -> None:
    with pytest.raises(ApiError) as refused:
        await required(foods["tea"], macros(**{field: typed}))
    assert refused.value.detail == message
    assert refused.value.ext == {"field": field}


@pytest.mark.parametrize(
    ("basis", "serving_amount", "serving_unit", "message"),
    [
        (
            "per_week",
            None,
            None,
            "Pick what the macros are per: 100 g, 100 ml or a serving.",
        ),
        ("per_serving", None, None, "Enter the serving size, more than zero."),
        ("per_serving", "0", "g", "The serving size must be more than zero."),
        (
            "per_serving",
            "30",
            "cup",
            "Enter the serving in g or ml. Anything else (each, cup) needs a weight or volume Foodable would have to guess, so use per 100 g or per 100 ml instead.",
        ),
        ("per_100ml", "30", "g", "The serving must be in ml to match the macros."),
    ],
)
async def test_a_bad_basis_or_serving_refuses_and_saves_nothing(
    real_db: RealDb,
    foods: dict[str, str],
    basis: str,
    serving_amount: str | None,
    serving_unit: str | None,
    message: str,
) -> None:
    before = stored(real_db, foods["tea"])
    sent = macros(basis=basis, serving_amount=serving_amount, serving_unit=serving_unit)
    with pytest.raises(ApiError) as refused:
        await required(foods["tea"], sent)
    assert refused.value.detail == message
    assert stored(real_db, foods["tea"]) == before


# ---- a short usual product


async def test_a_short_usual_product_is_the_row_that_is_refused(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    """Oat Milk has three macros of its own, but its usual product, Alpro, has only
    calories and a usual with any number is the one the food reads: so Alpro is short,
    and the refusal names it, and the plain food it belongs to."""
    set_strict_macros(real_db, True)
    with pytest.raises(ApiError) as refused:
        await required(foods["oat_milk"])
    err = refused.value
    assert err.ext["food_id"] == foods["alpro"]
    assert err.ext["name"] == "Alpro"
    assert err.ext["missing"] == ["protein_g", "carbs_g", "fat_g"]
    assert "Alpro (the usual of Oat Milk)" in str(err.detail)


async def test_the_row_a_short_food_is_filled_on_is_named_as_the_refusal_names_it(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    """``short_food_of`` is the one rule for which row is short and what it lacks: the
    usual product when its numbers are the ones read, else the food itself, none for
    a food whose numbers are all there."""
    async with run(ME) as tx:
        read = await service.effective_foods_by_ids(
            FoodsStore(tx),
            HH,
            [foods[k] for k in ("oat_milk", "pasta", "tea", "rice", "bread")],
        )
    assert service.short_food_of(read[foods["oat_milk"]]) == service.ShortFood(
        "Alpro", ("protein_g", "carbs_g", "fat_g"), foods["alpro"], "Oat Milk"
    )
    assert service.short_food_of(read[foods["pasta"]]) == service.ShortFood(
        "Dry Pasta", ("protein_g", "carbs_g", "fat_g"), foods["pasta"]
    )
    assert service.short_food_of(read[foods["tea"]]) == service.ShortFood(
        "Tea", ("calories", "protein_g", "carbs_g", "fat_g"), foods["tea"]
    )
    assert service.short_food_of(read[foods["rice"]]) is None
    # A usual with a number hides the food's own four: the usual is the short row.
    assert service.short_food_of(read[foods["bread"]]) == service.ShortFood(
        "Sourdough", ("protein_g", "carbs_g", "fat_g"), foods["bread_usual"], "Bread"
    )


async def test_typed_macros_for_a_short_usual_go_on_the_usual_product(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    oat_milk_before = stored(real_db, foods["oat_milk"])
    got = await required(foods["oat_milk"], macros(calories="48"))
    assert got.id == foods["oat_milk"]
    assert stored(real_db, foods["alpro"])[:5] == (48, 4, 20, 2, "manual")
    assert stored(real_db, foods["oat_milk"]) == oat_milk_before


async def test_a_short_usual_hides_the_foods_own_complete_numbers(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    """Bread has all four typed on it, but its usual has only calories and reads over
    them: the usual is the row that is short."""
    set_strict_macros(real_db, True)
    with pytest.raises(ApiError) as refused:
        await required(foods["bread"])
    assert refused.value.ext["food_id"] == foods["bread_usual"]


async def test_a_usual_with_all_four_macros_passes(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    got = await required(foods["honey"])
    assert got.id == foods["honey"]


async def test_typed_macros_clear_a_stale_fallback_of_the_plain_food(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    """A fallback short of a macro counts as none, so the food reads its own two macros
    and is short. The four typed values are its custom numbers, and the refresh in the
    same transaction clears the fallback the food no longer needs."""
    real_db.execute(
        "update public.foods set calories = 100, protein_g = 1, "
        "nutrition_source = 'manual', fallback_product_id = %s where id = %s",
        (foods["local_honey"], foods["tea"]),
    )
    real_db.execute(
        "update public.foods set generic_food_id = %s, carbs_g = null, fat_g = null "
        "where id = %s",
        (foods["tea"], foods["local_honey"]),
    )
    real_db.execute(
        "update public.foods set usual_product_id = null where id = %s",
        (foods["honey"],),
    )
    set_strict_macros(real_db, True)
    with pytest.raises(ApiError):
        await required(foods["tea"])
    await required(foods["tea"], macros(calories="55"))
    assert stored(real_db, foods["tea"])[:5] == (55, 4, 20, 2, "manual")
    assert (
        real_db.scalar(
            "select fallback_product_id from public.foods where id = %s",
            (foods["tea"],),
        )
        is None
    )


async def test_a_food_held_by_a_stored_fallback_passes_with_the_flag_on(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    real_db.execute(
        "update public.foods set generic_food_id = %s, usual_product_id = null "
        "where id = %s",
        (foods["tea"], foods["local_honey"]),
    )
    real_db.execute(
        "update public.foods set usual_product_id = null where id = %s",
        (foods["honey"],),
    )
    real_db.execute(
        "update public.foods set fallback_product_id = %s where id = %s",
        (foods["local_honey"], foods["tea"]),
    )
    set_strict_macros(real_db, True)
    got = await required(foods["tea"])
    assert got.id == foods["tea"]
    assert stored(real_db, foods["tea"])[:4] == (None, None, None, None)


# ---- several foods in one write


async def test_a_batch_names_every_food_that_is_short_not_only_the_first(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    async with run(ME) as tx:
        store = FoodsStore(tx)
        wanted = [
            (await service.find_food_by_id(store, HH, foods[k]), None)
            for k in ("rice", "pasta", "tea", "oat_milk")
        ]
        with pytest.raises(ApiError) as refused:
            await service.require_numbers_all(store, HH, wanted)
    err = refused.value
    assert [f["name"] for f in err.ext["foods"]] == ["Dry Pasta", "Tea", "Alpro"]
    assert err.ext["food_id"] == foods["pasta"]


async def test_a_refusal_in_a_batch_saves_none_of_the_macros_sent_before_it(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    before = stored(real_db, foods["pasta"])

    async def both() -> None:
        async with run(ME) as tx:
            store = FoodsStore(tx)
            await service.require_numbers_all(
                store,
                HH,
                [
                    (
                        await service.find_food_by_id(store, HH, foods["pasta"]),
                        macros(),
                    ),
                    (await service.find_food_by_id(store, HH, foods["tea"]), None),
                ],
            )

    with pytest.raises(ApiError):
        await both()
    assert stored(real_db, foods["pasta"]) == before


# ---- two adds at once, each carrying macros


async def test_two_adds_that_carry_macros_leave_the_first_ones_and_both_add(
    real_db: RealDb, foods: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each add locks the food first and reads it again: the second finds the numbers
    the first saved, ignores its own and still adds. The first is held after it has
    read the food and before it writes, so the second meets it there."""
    food_id = foods["pasta"]
    entered, release = asyncio.Event(), asyncio.Event()
    held: list[bool] = []
    save = service._save_typed_macros  # pyright: ignore[reportPrivateUsage]

    async def hold_the_first(*args: Any) -> Any:
        if not held:
            held.append(True)
            entered.set()
            await release.wait()
        return await save(*args)

    monkeypatch.setattr(service, "_save_typed_macros", hold_the_first)

    async def add(calories: str) -> service.Food:
        async with run(ME) as tx:
            store = FoodsStore(tx)
            food = await service.find_food_by_id(store, HH, food_id)
            return await service.require_numbers(
                store, HH, food, macros(calories=calories)
            )

    async with asyncio.timeout(60):
        first = asyncio.create_task(add("111"))
        await entered.wait()
        second = asyncio.create_task(add("222"))
        await asyncio.sleep(0.3)
        release.set()
        got_first, got_second = await asyncio.gather(first, second)
    assert got_first.calories == 111
    assert got_second.calories == 111
    assert stored(real_db, food_id)[:4] == (111, 4, 20, 2)


# ============================================================================
# Products and numbers while ``strict-macros`` is on: a product can't become a food's
# usual, be filed under it or be scanned without its four macros (``macros`` sent with the
# write are saved on it first), a typed product and a new food made by ``upsert_food``
# need all four, and nothing takes a food's last numbers away (archive, unfile, move,
# Take off Usuals, filing a plain food, clearing). Every refusal leaves every table as it
# was, and with the flag off each call does what it did.
# ============================================================================

type Step = Callable[[FoodsStore], Awaitable[Any]]

FOUR = ["calories", "protein_g", "carbs_g", "fat_g"]


async def do(step: Step) -> Any:
    """``step(store)`` in one transaction as the owner."""
    async with run(ME) as tx:
        return await step(FoodsStore(tx))


async def refused(step: Step) -> ApiError:
    with pytest.raises(ApiError) as caught:
        await do(step)
    return caught.value


def macro_row(real: RealDb, food_id: str) -> tuple[Any, ...]:
    return real.rows(
        "select calories::float8, protein_g::float8, carbs_g::float8, fat_g::float8, "
        "nutrition_source, generic_food_id::text, usual_product_id::text, "
        "archived_at is not null from public.foods where id = %s",
        (food_id,),
    )[0]


def fake_scan(monkeypatch: pytest.MonkeyPatch, **per100: float) -> None:
    """The local Open Food Facts copy knows ``SCANNED``: a product with these numbers."""

    async def lookup(_code: str) -> dict[str, Any]:
        return {
            "name": "Scanned Spread",
            "brand": "Acme",
            "per_100": per100 or None,
            "nutrition_basis": "100g",
            "serving": "100g",
        }

    monkeypatch.setattr(food_source, "lookup_barcode", lookup)


# ---- setting a usual product


@pytest.mark.parametrize("strict", [False, True])
async def test_a_product_short_of_macros_becomes_the_usual_only_with_the_flag_off(
    real_db: RealDb, foods: dict[str, str], strict: bool
) -> None:
    set_strict_macros(real_db, strict)
    before = table_state(real_db)
    pasta, honey = foods["pasta"], foods["honey"]

    async def step(store: FoodsStore) -> Any:
        return await service.set_usual_product(store, HH, honey, pasta, None, None)

    if not strict:
        await do(step)
        assert macro_row(real_db, honey)[6] == pasta
        return
    err = await refused(step)
    assert err.code == Code.needs_macros
    assert err.ext["food_id"] == pasta
    assert err.ext["name"] == "Dry Pasta"
    assert err.ext["missing"] == ["protein_g", "carbs_g", "fat_g"]
    assert table_state(real_db) == before


@pytest.mark.parametrize("strict", [False, True])
async def test_macros_sent_with_the_usual_are_saved_on_the_product_first(
    real_db: RealDb, foods: dict[str, str], strict: bool
) -> None:
    set_strict_macros(real_db, strict)
    pasta, honey = foods["pasta"], foods["honey"]
    await do(
        lambda s: service.set_usual_product(s, HH, honey, pasta, None, None, macros())
    )
    assert macro_row(real_db, pasta)[:5] == (120, 4, 20, 2, "manual")
    assert macro_row(real_db, honey)[6] == pasta


async def test_a_usual_product_that_has_its_four_macros_ignores_the_ones_sent(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    rice = foods["rice"]
    tea = foods["tea"]
    before = macro_row(real_db, rice)[:5]
    await do(
        lambda s: service.set_usual_product(
            s, HH, tea, rice, None, None, macros(calories="999")
        )
    )
    assert macro_row(real_db, rice)[:5] == before


async def test_clearing_a_usual_is_not_checked(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    await do(
        lambda s: service.set_usual_product(s, HH, foods["honey"], None, None, None)
    )
    assert macro_row(real_db, foods["honey"])[6] is None


# ---- filing a product under a food


@pytest.mark.parametrize("strict", [False, True])
async def test_a_picked_product_short_of_macros_is_filed_only_with_the_flag_off(
    real_db: RealDb, foods: dict[str, str], strict: bool
) -> None:
    set_strict_macros(real_db, strict)
    before = table_state(real_db)
    pasta, tea = foods["pasta"], foods["tea"]

    async def step(store: FoodsStore) -> Any:
        return await service.add_product(store, HH, tea, pasta, None)

    if not strict:
        await do(step)
        assert macro_row(real_db, pasta)[5] == tea
        return
    err = await refused(step)
    assert err.code == Code.needs_macros
    assert err.ext["name"] == "Dry Pasta"
    assert table_state(real_db) == before


@pytest.mark.parametrize("strict", [False, True])
async def test_a_short_product_filed_under_a_food_that_has_a_usual_is_refused_too(
    real_db: RealDb, foods: dict[str, str], strict: bool
) -> None:
    """It would not be the usual, but a product filed under a food has its four macros
    all the same."""
    set_strict_macros(real_db, strict)
    before = table_state(real_db)
    honey, tea = foods["honey"], foods["tea"]

    async def step(store: FoodsStore) -> Any:
        return await service.add_product(store, HH, honey, tea, None)

    if not strict:
        await do(step)
        assert macro_row(real_db, tea)[5] == honey
        assert macro_row(real_db, honey)[6] == foods["local_honey"]
        return
    err = await refused(step)
    assert err.code == Code.needs_macros
    assert err.ext["name"] == "Tea"
    assert err.ext["missing"] == FOUR
    assert table_state(real_db) == before


async def test_a_picked_product_with_macros_sent_is_completed_and_filed(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    pasta, tea = foods["pasta"], foods["tea"]
    _, made_usual = await do(
        lambda s: service.add_product(s, HH, tea, pasta, None, macros())
    )
    assert made_usual is True
    assert macro_row(real_db, pasta)[:6] == (120, 4, 20, 2, "manual", tea)
    assert macro_row(real_db, tea)[6] == pasta


@pytest.mark.parametrize("make_usual", [True, False])
@pytest.mark.parametrize("strict", [False, True])
async def test_a_product_typed_with_only_calories_is_made_only_with_the_flag_off(
    real_db: RealDb, foods: dict[str, str], strict: bool, make_usual: bool
) -> None:
    set_strict_macros(real_db, strict)
    before = table_state(real_db)
    typed = {"calories": 10}

    async def step(store: FoodsStore) -> Any:
        return await service.create_product(
            store, HH, foods["rice"], "Tiny Rice", typed, None, make_usual=make_usual
        )

    if not strict:
        made = await do(step)
        assert macro_row(real_db, made.id)[:4] == (10, None, None, None)
        return
    err = await refused(step)
    assert err.code == Code.needs_macros
    assert err.ext["missing"] == ["protein_g", "carbs_g", "fat_g"]
    assert err.ext["name"] == "Tiny Rice"
    assert err.ext["food_id"] is None
    assert table_state(real_db) == before


async def test_a_product_typed_with_all_four_is_made_the_usual_with_the_flag_on(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    typed = {"calories": 10, "protein_g": 1, "carbs_g": 2, "fat_g": 3}
    made = await do(
        lambda s: service.create_product(
            s, HH, foods["tea"], "Green Tea", typed, None, make_usual=True
        )
    )
    assert macro_row(real_db, made.id)[:4] == (10, 1, 2, 3)
    assert macro_row(real_db, foods["tea"])[6] == made.id


# ---- a barcode scan and a scanned product


@pytest.mark.parametrize("strict", [False, True])
async def test_a_scan_short_of_macros_is_refused_naming_the_product(
    real_db: RealDb,
    foods: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    strict: bool,
) -> None:
    set_strict_macros(real_db, strict)
    fake_scan(monkeypatch, calories=530.0)
    before = table_state(real_db)

    async def step(store: FoodsStore) -> Any:
        return await service.resolve_scan(store, HH, SCANNED)

    if not strict:
        scan = await do(step)
        assert scan.kind == "found"
        return
    err = await refused(step)
    assert err.code == Code.needs_macros
    assert err.ext["name"] == "Scanned Spread"
    assert err.ext["missing"] == ["protein_g", "carbs_g", "fat_g"]
    assert table_state(real_db) == before


async def test_a_scan_with_macros_sent_saves_them_on_the_product(
    real_db: RealDb, foods: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    set_strict_macros(real_db, True)
    fake_scan(monkeypatch, calories=530.0)
    scan = await do(lambda s: service.resolve_scan(s, HH, SCANNED, macros()))
    assert scan.kind == "found"
    assert scan.product_id is not None
    assert macro_row(real_db, scan.product_id)[:5] == (120, 4, 20, 2, "manual")


async def test_a_scan_of_a_product_with_all_four_passes_with_the_flag_on(
    real_db: RealDb, foods: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    set_strict_macros(real_db, True)
    fake_scan(monkeypatch, calories=530.0, protein_g=6.0, carbs_g=58.0, fat_g=30.0)
    scan = await do(lambda s: service.resolve_scan(s, HH, SCANNED))
    assert scan.product_id is not None
    assert macro_row(real_db, scan.product_id)[:4] == (530, 6, 58, 30)


async def test_a_scan_of_a_product_the_household_has_that_lacks_macros_is_refused(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    real_db.execute(
        "insert into public.food_barcodes (household_id, barcode, food_id) "
        "values (%s, %s, %s)",
        (HH, SCANNED, foods["pasta"]),
    )
    before = table_state(real_db)
    err = await refused(lambda s: service.resolve_scan(s, HH, SCANNED))
    assert err.code == Code.needs_macros
    assert err.ext["food_id"] == foods["pasta"]
    assert table_state(real_db) == before


@pytest.mark.parametrize("strict", [False, True])
async def test_a_scanned_product_short_of_macros_is_filed_under_a_food_only_with_the_flag_off(
    real_db: RealDb,
    foods: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    strict: bool,
) -> None:
    set_strict_macros(real_db, strict)
    fake_scan(monkeypatch, calories=530.0)
    before = table_state(real_db)

    async def step(store: FoodsStore) -> Any:
        return await service.file_scanned_product(store, HH, foods["tea"], SCANNED)

    if not strict:
        product, made_usual, _ = await do(step)
        assert made_usual is True
        assert macro_row(real_db, product.id)[5] == foods["tea"]
        return
    err = await refused(step)
    assert err.code == Code.needs_macros
    assert err.ext["name"] == "Scanned Spread"
    assert table_state(real_db) == before


# ---- a usual added from a product


@pytest.mark.parametrize("strict", [False, True])
async def test_a_plain_product_short_of_macros_is_a_usual_as_it_is_only_with_the_flag_off(
    real_db: RealDb, foods: dict[str, str], strict: bool
) -> None:
    set_strict_macros(real_db, strict)
    before = table_state(real_db)

    async def step(store: FoodsStore) -> Any:
        return await service.add_usual_from_product(
            store,
            HH,
            product_id=foods["pasta"],
            food_id=None,
            new_food_name=None,
            new_food=False,
            purchase=None,
            created_by=OWNER_ID,
            notify=None,
        )

    if not strict:
        await do(step)
        stamped = real_db.scalar(
            "select usual_added_at is not null from public.foods where id = %s",
            (foods["pasta"],),
        )
        assert stamped is True
        return
    err = await refused(step)
    assert err.code == Code.needs_macros
    assert err.ext["food_id"] == foods["pasta"]
    assert table_state(real_db) == before


async def test_a_short_product_under_a_new_food_makes_neither_and_with_macros_makes_both(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    before = table_state(real_db)

    def step(sent: Any) -> Any:
        async def go(store: FoodsStore) -> Any:
            return await service.add_usual_from_product(
                store,
                HH,
                product_id=foods["pasta"],
                food_id=None,
                new_food_name="Noodles",
                new_food=True,
                purchase=None,
                created_by=OWNER_ID,
                notify=None,
                macros=sent,
            )

        return go

    err = await refused(step(None))
    assert err.code == Code.needs_macros
    assert err.ext["food_id"] == foods["pasta"]
    assert table_state(real_db) == before
    made = await do(step(macros()))
    assert made.name == "Noodles"
    assert macro_row(real_db, foods["pasta"])[:6] == (120, 4, 20, 2, "manual", made.id)


# ---- upsert_food


UPSERT_RICE = {"name": "Brown Rice", "kind": "food", "new_food": True}


@pytest.mark.parametrize("strict", [False, True])
async def test_upsert_food_makes_a_food_short_of_macros_only_with_the_flag_off(
    real_db: RealDb, foods: dict[str, str], strict: bool
) -> None:
    set_strict_macros(real_db, strict)
    before = table_state(real_db)
    res = await call_tool(ME, "upsert_food", {**UPSERT_RICE, "calories": 150})
    if not strict:
        assert res.get("isError") is not True, text(res)
        return
    assert res["isError"] is True
    message = text(res)
    assert "Brown Rice" in message
    assert "protein, carbs and fat" in message
    assert "upsert_food" in message
    assert table_state(real_db) == before


async def test_the_refusal_for_a_new_food_names_no_id_of_the_row_it_rolls_back(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    """``require_new_food_numbers`` is handed a food that has an id (it was just made),
    and the refusal rolls that food back: an id for it would name nothing."""
    set_strict_macros(real_db, True)
    async with run(ME) as tx:
        made = await service.find_food_by_id(FoodsStore(tx), HH, foods["pasta"])
    assert made.id
    with pytest.raises(ApiError) as refused:
        await service.require_new_food_numbers(HH, made)
    assert refused.value.code == Code.needs_macros
    assert refused.value.ext["food_id"] is None
    assert [f["food_id"] for f in refused.value.ext["foods"]] == [None]
    assert refused.value.ext["missing"] == ["protein_g", "carbs_g", "fat_g"]


async def test_an_agent_refused_for_a_new_food_is_told_its_name_and_no_id(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    res = await call_tool(ME, "upsert_food", {**UPSERT_RICE, "calories": 150})
    assert res["isError"] is True
    message = text(res)
    assert "call upsert_food with it" in message
    assert "for the name 'Brown Rice'" in message
    assert re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", message) is None, message
    assert (
        real_db.scalar("select count(*) from public.foods where name = 'Brown Rice'")
        == 0
    )


async def test_upsert_food_makes_a_food_with_all_four_macros_with_the_flag_on(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    res = await call_tool(
        ME,
        "upsert_food",
        {**UPSERT_RICE, "calories": 150, "protein_g": 3, "carbs_g": 30, "fat_g": 1},
    )
    assert res.get("isError") is not True, text(res)
    assert res["structuredContent"]["calories"] == 150


async def test_upsert_food_makes_a_supply_without_macros_with_the_flag_on(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    res = await call_tool(
        ME, "upsert_food", {"name": "Twine", "kind": "supply", "new_food": True}
    )
    assert res.get("isError") is not True, text(res)


async def test_upsert_food_sets_the_numbers_of_a_short_food_by_its_id(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    res = await call_tool(
        ME,
        "upsert_food",
        {
            "food_id": foods["pasta"],
            "calories": 350,
            "protein_g": 12,
            "carbs_g": 70,
            "fat_g": 2,
        },
    )
    assert res.get("isError") is not True, text(res)
    assert macro_row(real_db, foods["pasta"])[:4] == (350, 12, 70, 2)


# ---- the last product with numbers


def archive(food_id: str) -> Step:
    return lambda s: service.update_food(
        s, HH, food_id, service.FoodPatch(archived=True)
    )


ACTS: dict[str, Callable[[dict[str, str]], Step]] = {
    "archive": lambda ids: archive(ids["local_honey"]),
    "unfile": lambda ids: (
        lambda s: service.link_product(s, HH, ids["local_honey"], None)
    ),
    "move": lambda ids: (
        lambda s: service.link_product(s, HH, ids["local_honey"], ids["rice"])
    ),
    "take off usuals": lambda ids: lambda s: service.remove_usual(s, HH, ids["honey"]),
    "remove the product": lambda ids: (
        lambda s: service.remove_product(s, HH, ids["honey"], ids["local_honey"])
    ),
}


@pytest.mark.parametrize("act", sorted(ACTS))
async def test_the_last_product_with_numbers_is_refused_and_leaves_every_table(
    real_db: RealDb, foods: dict[str, str], act: str
) -> None:
    set_strict_macros(real_db, True)
    before = table_state(real_db)
    err = await refused(ACTS[act](foods))
    assert err.code == Code.last_product_numbers
    assert str(err.detail) == "This is the last product with numbers for Honey."
    assert err.ext["food_id"] == foods["honey"]
    assert table_state(real_db) == before


@pytest.mark.parametrize("act", sorted(ACTS))
async def test_the_last_product_with_numbers_goes_with_the_flag_off(
    real_db: RealDb, foods: dict[str, str], act: str
) -> None:
    set_strict_macros(real_db, False)
    await do(ACTS[act](foods))
    assert macro_row(real_db, foods["honey"])[6] is None


@pytest.mark.parametrize("act", sorted(ACTS))
async def test_a_product_goes_when_the_food_keeps_numbers_of_its_own(
    real_db: RealDb, foods: dict[str, str], act: str
) -> None:
    set_strict_macros(real_db, True)
    real_db.execute(
        "update public.foods set calories = 300, protein_g = 1, carbs_g = 80, "
        "fat_g = 0, nutrition_source = 'manual' where id = %s",
        (foods["honey"],),
    )
    await do(ACTS[act](foods))
    assert macro_row(real_db, foods["honey"])[6] is None


async def test_a_product_that_gave_the_food_no_complete_numbers_goes_with_the_flag_on(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    """Alpro has calories only: archiving it takes no numbers away."""
    set_strict_macros(real_db, True)
    await do(archive(foods["alpro"]))
    assert macro_row(real_db, foods["alpro"])[7] is True


async def test_archiving_a_plain_food_with_its_products_works_with_the_flag_on(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    await do(archive(foods["honey"]))
    assert macro_row(real_db, foods["honey"])[7] is True
    assert macro_row(real_db, foods["local_honey"])[5] is None


async def test_a_batch_archive_of_a_food_and_its_product_works_whatever_the_order(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    status, count, _ = await do(
        lambda s: service.archive_saved_foods(
            s, HH, [foods["local_honey"], foods["honey"]]
        )
    )
    assert (status, count) == ("applied", 2)


async def test_a_batch_archive_of_only_the_product_is_refused_whole(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    before = table_state(real_db)
    err = await refused(
        lambda s: service.archive_saved_foods(
            s, HH, [foods["rice"], foods["local_honey"]]
        )
    )
    assert err.code == Code.last_product_numbers
    assert table_state(real_db) == before


# ---- filing a plain food as a product


def off_fallback(real: RealDb, food_id: str) -> None:
    """The food reads all four macros from an Open Food Facts product it falls back to
    and none of its own."""
    document = {
        "product_name": "Cheddar",
        "nutriments": {
            "energy-kcal_100g": 410,
            "proteins_100g": 25,
            "carbohydrates_100g": 1.3,
            "fat_100g": 33,
        },
    }
    real.execute(
        "update public.foods set fallback_off_code = '0123456789012', "
        "fallback_off = %s::jsonb where id = %s",
        (json.dumps(document), food_id),
    )


async def test_a_plain_food_whose_numbers_came_from_its_fallback_is_not_filed_as_a_product(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    off_fallback(real_db, foods["tea"])
    before = table_state(real_db)
    err = await refused(
        lambda s: service.link_product(s, HH, foods["tea"], foods["rice"])
    )
    assert err.code == Code.last_numbers
    assert str(err.detail) == "These are the last numbers for Tea."
    assert table_state(real_db) == before


async def test_a_plain_food_whose_numbers_came_from_its_fallback_is_filed_with_the_flag_off(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, False)
    off_fallback(real_db, foods["tea"])
    await do(lambda s: service.link_product(s, HH, foods["tea"], foods["rice"]))
    assert macro_row(real_db, foods["tea"])[5] == foods["rice"]


async def test_a_plain_food_with_numbers_of_its_own_is_filed_with_the_flag_on(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    await do(lambda s: service.link_product(s, HH, foods["rice"], foods["tea"]))
    assert macro_row(real_db, foods["rice"])[5] == foods["tea"]


# ---- clearing numbers, and an edit that leaves fewer


def clear(food_id: str, *keys: str) -> Step:
    return lambda s: service.update_food(
        s, HH, food_id, service.FoodPatch(**dict.fromkeys(keys))
    )


@pytest.mark.parametrize("food", ["rice", "pasta"])
async def test_clearing_the_last_numbers_of_a_food_is_refused_with_the_flag_on(
    real_db: RealDb, foods: dict[str, str], food: str
) -> None:
    set_strict_macros(real_db, True)
    before = table_state(real_db)
    err = await refused(clear(foods[food], *FOUR))
    assert err.code == Code.last_numbers
    assert err.ext["food_id"] == foods[food]
    assert table_state(real_db) == before


async def test_clearing_numbers_works_with_the_flag_off(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, False)
    await do(clear(foods["rice"], *FOUR))
    assert macro_row(real_db, foods["rice"])[:4] == (None, None, None, None)


async def test_clearing_a_food_that_falls_back_on_another_source_is_let_through(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    """With a stored fallback the food reads it once its own are cleared: the refresh
    runs first and the check reads what it left."""
    set_strict_macros(real_db, True)
    off_fallback(real_db, foods["rice"])
    await do(clear(foods["rice"], *FOUR))
    assert macro_row(real_db, foods["rice"])[:4] == (None, None, None, None)


async def test_an_edit_that_leaves_fewer_macros_is_refused_with_the_flag_on(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    before = table_state(real_db)
    err = await refused(clear(foods["rice"], "fat_g"))
    assert err.code == Code.needs_macros
    assert err.ext["missing"] == ["fat_g"]
    assert err.ext["food_id"] == foods["rice"]
    assert table_state(real_db) == before


async def test_an_edit_that_leaves_fewer_macros_works_with_the_flag_off(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, False)
    await do(clear(foods["rice"], "fat_g"))
    assert macro_row(real_db, foods["rice"])[3] is None


async def test_clearing_all_four_of_a_product_is_an_edit_that_leaves_fewer(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    err = await refused(clear(foods["local_honey"], *FOUR))
    assert err.code == Code.needs_macros


async def test_an_edit_that_changes_a_number_keeps_all_four_with_the_flag_on(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    await do(
        lambda s: service.update_food(
            s, HH, foods["rice"], service.FoodPatch(calories=140)
        )
    )
    assert macro_row(real_db, foods["rice"])[0] == 140


async def test_a_refusal_over_mcp_says_what_to_do(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    real_db.execute("update public.household_members set agents_can_delete = true")
    res = await call_tool(ME, "remove_usual", {"food_id": foods["honey"]})
    assert res["isError"] is True
    message = text(res)
    assert "This is the last product with numbers for Honey." in message
    assert "Nothing was changed" in message
    assert "Ask the person" in message
    assert macro_row(real_db, foods["local_honey"])[5] == foods["honey"]


# ---- the routes: macros need food.edit, and a refusal is a problem answer


async def request(
    real: RealDb, method: str, path: str, body: dict[str, Any], token: str
) -> Any:
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(method, f"/api/v1/foods{path}", json=body)


async def test_the_usual_route_saves_macros_and_answers_a_short_product_as_needs_macros(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    token = await create_session(OWNER_ID, None, None)
    path = f"/foods/{foods['honey']}/usual-product"
    before = table_state(real_db)
    refused_ = await request(
        real_db, "PUT", path, {"product_id": foods["pasta"]}, token
    )
    assert refused_.status_code == 400, refused_.text
    body = refused_.json()
    assert body["code"] == "needs_macros"
    assert body["food_id"] == foods["pasta"]
    assert body["missing"] == ["protein_g", "carbs_g", "fat_g"]
    assert table_state(real_db) == before
    sent = await request(
        real_db, "PUT", path, {"product_id": foods["pasta"], "macros": FULL}, token
    )
    assert sent.status_code == 200, sent.text
    assert macro_row(real_db, foods["pasta"])[:5] == (120, 4, 20, 2, "manual")
    assert macro_row(real_db, foods["honey"])[6] == foods["pasta"]


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("PUT", "/foods/{honey}/usual-product", {"product_id": "{pasta}"}),
        ("POST", "/foods/{tea}/products", {"product_id": "{pasta}"}),
        ("POST", "/scans", {"barcode": SCANNED}),
        ("POST", "/usuals", {"from_product": {"product_id": "{pasta}"}}),
    ],
)
async def test_macros_need_the_right_to_edit_foods_and_nothing_is_read_or_written(
    real_db: RealDb,
    foods: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    body: dict[str, Any],
) -> None:
    set_strict_macros(real_db, True)
    held = {
        role: tuple(a for a in actions if a != "food.edit")
        for role, actions in permissions.ROLE_ACTIONS.items()
    }
    monkeypatch.setattr(permissions, "ROLE_ACTIONS", held)
    token = await create_session(MEMBER_ID, None, None)
    before = table_state(real_db)
    wanted = dict(foods)

    def fill(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: fill(v) for k, v in cast("dict[str, Any]", value).items()}
        return value.format(**wanted) if isinstance(value, str) else value

    sent = {**fill(body)}
    target = next(iter(sent.values())) if "from_product" in sent else sent
    target["macros"] = FULL
    res = await request(real_db, method, path.format(**wanted), sent, token)
    assert res.status_code == 403, res.text
    assert res.json()["code"] == "forbidden"
    assert table_state(real_db) == before


# ============================================================================
# The macro checks, round two: several adds of one short food in one write, typed macros
# on another basis, a product under a supply, a refusal that opens no connection of its
# own, and a plain food filed as a product.
# ============================================================================


async def check_all(real: RealDb, *wanted: tuple[str, Any]) -> list[service.Food]:
    """``require_numbers_all`` for these foods (by id, with the macros sent) in one
    transaction."""
    async with run(ME) as tx:
        store = FoodsStore(tx)
        return await service.require_numbers_all(
            store,
            HH,
            [
                (await service.find_food_by_id(store, HH, food_id), sent)
                for food_id, sent in wanted
            ],
        )


async def test_the_same_short_food_twice_with_macros_on_the_second_is_not_refused(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    pasta = foods["pasta"]
    got = await check_all(real_db, (pasta, None), (pasta, macros()))
    assert [food.calories for food in got] == [120, 120]
    assert stored(real_db, pasta)[:4] == (120, 4, 20, 2)


async def test_the_first_macros_sent_for_one_food_win(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    pasta = foods["pasta"]
    await check_all(
        real_db,
        (pasta, None),
        (pasta, macros(calories="111")),
        (pasta, macros(calories="222")),
    )
    assert stored(real_db, pasta)[0] == 111


async def test_a_short_food_named_twice_is_named_once_in_the_refusal(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    pasta = foods["pasta"]
    with pytest.raises(ApiError) as caught:
        await check_all(real_db, (pasta, None), (pasta, None))
    assert [f["food_id"] for f in caught.value.ext["foods"]] == [pasta]


@pytest.mark.parametrize("plain_first", [True, False])
async def test_a_short_usual_product_named_beside_its_food_is_named_once_in_the_refusal(
    real_db: RealDb, foods: dict[str, str], plain_first: bool
) -> None:
    """Oat Milk reads through its usual, Alpro, which is short; a write that names both
    names the one row that is short once."""
    set_strict_macros(real_db, True)
    named = [(foods["oat_milk"], None), (foods["alpro"], None)]
    with pytest.raises(ApiError) as caught:
        await check_all(real_db, *(named if plain_first else named[::-1]))
    assert [f["food_id"] for f in caught.value.ext["foods"]] == [foods["alpro"]]
    assert str(caught.value.detail).count("needs its") == 1


async def test_a_second_short_food_without_macros_is_still_refused_and_nothing_is_saved(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    before = table_state(real_db)
    with pytest.raises(ApiError) as caught:
        await check_all(
            real_db,
            (foods["pasta"], None),
            (foods["pasta"], macros()),
            (foods["tea"], None),
        )
    assert [f["food_id"] for f in caught.value.ext["foods"]] == [foods["tea"]]
    assert table_state(real_db) == before


async def test_with_the_flag_off_a_short_item_beside_one_with_macros_is_not_refused(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    """Every ``macros`` sent is saved with the flag off, and no food is refused for
    what it lacks: the judging loop of ``require_numbers_all`` waits for the flag."""
    set_strict_macros(real_db, False)
    tea_before = stored(real_db, foods["tea"])
    got = await check_all(real_db, (foods["pasta"], macros()), (foods["tea"], None))
    assert [food.id for food in got] == [foods["pasta"], foods["tea"]]
    assert stored(real_db, foods["pasta"])[:4] == (120, 4, 20, 2)
    assert stored(real_db, foods["tea"]) == tea_before


OTHER_NUTRIENTS = {
    "fiber_g": 3,
    "sugar_g": 5,
    "saturated_fat_g": 1,
    "alcohol_g": 0.2,
    "caffeine_mg": 4,
}


def other_nutrients(real: RealDb, food_id: str) -> tuple[Any, ...]:
    return real.rows(
        "select nutrition_basis, fiber_g::float8, sugar_g::float8, "
        "saturated_fat_g::float8, alcohol_g::float8, caffeine_mg::float8 "
        "from public.foods where id = %s",
        (food_id,),
    )[0]


@pytest.mark.parametrize(
    ("was", "typed", "kept"),
    [
        ("100ml", "per_100g", False),
        ("100g", "per_100ml", False),
        ("100g", "per_100g", True),
        ("100ml", "per_100ml", True),
        (None, "per_100g", True),
        (None, "per_100ml", False),
    ],
)
async def test_typed_macros_keep_the_other_nutrients_only_on_the_same_basis(
    real_db: RealDb, foods: dict[str, str], was: str | None, typed: str, kept: bool
) -> None:
    pasta = foods["pasta"]
    real_db.execute(
        "update public.foods set nutrition_basis = %s, fiber_g = 3, sugar_g = 5, "
        "saturated_fat_g = 1, alcohol_g = 0.2, caffeine_mg = 4 where id = %s",
        (was, pasta),
    )
    await required(pasta, macros(basis=typed))
    basis, *others = other_nutrients(real_db, pasta)
    assert basis == ("100ml" if typed == "per_100ml" else "100g")
    assert others == (list(OTHER_NUTRIENTS.values()) if kept else [None] * 5)


async def test_typed_macros_on_a_short_usual_product_clear_that_products_other_nutrients(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    """The row the numbers go on is the one whose other nutrients mean the old basis."""
    alpro = foods["alpro"]
    real_db.execute(
        "update public.foods set nutrition_basis = '100ml', fiber_g = 3 where id = %s",
        (alpro,),
    )
    set_strict_macros(real_db, True)
    await required(foods["oat_milk"], macros(basis="per_100g"))
    assert other_nutrients(real_db, alpro)[:2] == ("100g", None)


# ---- a product typed under a supply needs no numbers


async def test_a_product_typed_under_a_supply_is_made_with_the_flag_on(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    made = await do(
        lambda s: service.create_product(s, HH, foods["salt"], "Brand Salt", {})
    )
    assert made.generic_food_id == foods["salt"]


async def test_upsert_food_makes_a_product_of_a_supply_with_the_flag_on(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    res = await call_tool(
        ME,
        "upsert_food",
        {"name": "Brand Salt", "kind": "supply", "generic_food_id": foods["salt"]},
    )
    assert res.get("isError") is not True, text(res)
    assert (
        real_db.scalar(
            "select generic_food_id::text from public.foods where name = 'Brand Salt'"
        )
        == foods["salt"]
    )


async def test_a_product_typed_under_a_food_with_only_calories_is_still_refused(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    err = await refused(
        lambda s: service.create_product(
            s, HH, foods["rice"], "Brand Rice", {"calories": 100}
        )
    )
    assert err.code == Code.needs_macros


# ---- the locks a write that checks numbers takes first


async def test_the_locks_for_checking_a_product_name_its_plain_food_and_its_products(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    second = "00000000-0000-4000-8000-0e00000000f1"
    real_db.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "calories, nutrition_source, generic_food_id) "
        "values (%s, %s, 'food', 'Oatly', 'oatly', 40, 'manual', %s)",
        (second, HH, foods["oat_milk"]),
    )
    locks = await do(
        lambda s: service.numbers_locks(
            s, HH, [foods["alpro"], foods["salt"], foods["rice"], None]
        )
    )
    assert locks == {
        foods["alpro"]: "no key update",
        foods["oat_milk"]: "no key update",
        foods["rice"]: "no key update",
        second: "key share",
    }


# ---- a refusal opens no connection of its own


async def test_a_refusal_for_numbers_opens_no_connection_of_the_owner_pool(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    """The write knows which foods it made: the refusal does not ask the database,
    through the owner's pool, which of the foods it names exist."""
    set_strict_macros(real_db, True)
    await required(foods["rice"])  # reads the flag, so its cache is warm
    asked = real_db.pools.owner.get_stats()["requests_num"]
    with pytest.raises(ApiError) as caught:
        await required("", make="Brand New Lentils")
    assert caught.value.ext["food_id"] is None
    with pytest.raises(ApiError) as caught:
        await required(foods["pasta"])
    assert caught.value.ext["food_id"] == foods["pasta"]
    assert real_db.pools.owner.get_stats()["requests_num"] == asked


async def test_a_food_made_in_the_refused_write_has_no_id_but_one_made_before_has(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    async with run(ME) as tx:
        store = FoodsStore(tx)
        made = await service.find_or_create_manual_food(store, HH, "food", "Barley")
        pasta = await service.find_food_by_id(store, HH, foods["pasta"])
        with pytest.raises(ApiError) as caught:
            await service.require_numbers_all(store, HH, [(made, None), (pasta, None)])
    shown = {f["name"]: f["food_id"] for f in caught.value.ext["foods"]}
    assert shown == {"Barley": None, "Dry Pasta": foods["pasta"]}


# ---- filing a plain food as a product drops its concept


async def test_a_plain_food_filed_as_a_product_loses_its_concept_and_keeps_its_off_pair(
    events_db: RealDb,
) -> None:
    keep = await _a_kept_food_holding_the_last_off_numbers_of_a_row_that_is_gone(
        events_db, "Cottage cheese"
    )
    events_db.execute(
        "update public.foods set concept = 'en:cottage-cheese', "
        "concept_source = 'name' where id = %s",
        (keep.id,),
    )
    other = await _make_event_food("Dairy spread")
    res = await call_tool(
        ME, "link_product", {"product_food_id": keep.id, "food_id": other.id}
    )
    assert res.get("isError") is not True, text(res)
    assert concept_of(events_db, keep.id) == (None, None)
    assert _event_stored(events_db, keep)[:2] == (None, SCANNED)
    res = await call_tool(
        ME, "link_product", {"product_food_id": keep.id, "food_id": None}
    )
    assert res.get("isError") is not True, text(res)
    # Taken out again it is a product with none, and none a person chose: no name
    # match gives it one.
    assert concept_of(events_db, keep.id) == (None, "person")
    assert _event_stored(events_db, keep)[:2] == (None, SCANNED)


def concept_of(real: RealDb, food_id: str) -> tuple[Any, ...]:
    return real.rows(
        "select concept, concept_source from public.foods where id = %s", (food_id,)
    )[0]


# ---- an edit that clears every number is judged on what it does to the food, not on
# the keys it sends


@pytest.mark.parametrize(
    "extra",
    [{"archived": False}, {"archived": None}, {"archived": False, "name": "Rice"}],
    ids=["archived-false", "archived-null", "archived-false-with-the-name"],
)
async def test_clearing_all_four_of_a_live_food_is_refused_whatever_else_the_body_holds(
    real_db: RealDb, foods: dict[str, str], extra: dict[str, Any]
) -> None:
    set_strict_macros(real_db, True)
    before = table_state(real_db)
    err = await refused(
        lambda s: service.update_food(
            s,
            HH,
            foods["rice"],
            service.FoodPatch(**dict.fromkeys(FOUR), **extra),
        )
    )
    assert err.code == Code.last_numbers
    assert err.ext["food_id"] == foods["rice"]
    assert table_state(real_db) == before
    # The same key beside an edit that leaves the food its numbers takes nothing away.
    # (An archived food is not editable at all, so no edit brings one back.)
    await do(
        lambda s: service.update_food(
            s, HH, foods["rice"], service.FoodPatch(calories=131, **extra)
        )
    )
    assert float(macro_row(real_db, foods["rice"])[0]) == 131


# ---- filing a plain food as a product reads the row it will be, not what it falls back
# on: the numbers sent with the write go on that row first

FILING_WAYS = [
    "add_product",
    "set_usual_product",
    "add_usual_from_product",
    "file_scanned_product",
]


def filing(way: str, foods: dict[str, str], sent: Any = None) -> Step:
    """Files Tea (a plain food) under Rice, one way or another."""
    rice, tea = foods["rice"], foods["tea"]

    async def step(store: FoodsStore) -> Any:
        if way == "add_product":
            return await service.add_product(store, HH, rice, tea, None, sent)
        if way == "set_usual_product":
            return await service.set_usual_product(
                store, HH, rice, tea, None, None, sent
            )
        if way == "add_usual_from_product":
            return await service.add_usual_from_product(
                store,
                HH,
                product_id=tea,
                food_id=rice,
                new_food_name=None,
                new_food=False,
                purchase=None,
                created_by=None,
                notify=None,
                macros=sent,
            )
        return await service.file_scanned_product(
            store, HH, rice, SCANNED, None, None, sent
        )

    return step


def tea_has_a_barcode(real: RealDb, monkeypatch: pytest.MonkeyPatch, tea: str) -> None:
    real.execute(
        "insert into public.food_barcodes (household_id, barcode, food_id) "
        "values (%s, %s, %s)",
        (HH, SCANNED, tea),
    )
    fake_scan(monkeypatch)


@pytest.mark.parametrize("strict", [False, True], ids=["flag-off", "flag-on"])
@pytest.mark.parametrize("way", FILING_WAYS)
async def test_a_plain_food_that_falls_back_is_given_the_numbers_sent_before_it_is_filed(
    real_db: RealDb,
    foods: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    way: str,
    strict: bool,
) -> None:
    set_strict_macros(real_db, strict)
    off_fallback(real_db, foods["tea"])
    tea_has_a_barcode(real_db, monkeypatch, foods["tea"])
    await do(filing(way, foods, macros()))
    row = macro_row(real_db, foods["tea"])
    assert row[:5] == (120.0, 4.0, 20.0, 2.0, "manual")
    assert row[5] == foods["rice"]


@pytest.mark.parametrize("way", FILING_WAYS)
async def test_a_plain_food_that_falls_back_is_still_refused_when_nothing_was_sent(
    real_db: RealDb,
    foods: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    way: str,
) -> None:
    set_strict_macros(real_db, True)
    off_fallback(real_db, foods["tea"])
    tea_has_a_barcode(real_db, monkeypatch, foods["tea"])
    before = table_state(real_db)
    err = await refused(filing(way, foods))
    assert err.code == Code.last_numbers
    assert table_state(real_db) == before


@pytest.mark.parametrize("way", FILING_WAYS)
async def test_a_plain_food_that_falls_back_is_filed_as_before_with_the_flag_off(
    real_db: RealDb,
    foods: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    way: str,
) -> None:
    """Flag off and nothing sent: it is filed and keeps no numbers, as it always
    did. Passes before: nothing about this path changes."""
    set_strict_macros(real_db, False)
    off_fallback(real_db, foods["tea"])
    tea_has_a_barcode(real_db, monkeypatch, foods["tea"])
    await do(filing(way, foods))
    row = macro_row(real_db, foods["tea"])
    assert row[:4] == (None, None, None, None)
    assert row[5] == foods["rice"]


@pytest.mark.parametrize("way", FILING_WAYS)
async def test_a_plain_food_short_with_nothing_to_lose_is_asked_for_its_numbers(
    real_db: RealDb,
    foods: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    way: str,
) -> None:
    """No fallback: nothing is lost by filing it, so what is refused is the missing
    numbers. Passes before: the refusal for a short product is the one that stays."""
    set_strict_macros(real_db, True)
    tea_has_a_barcode(real_db, monkeypatch, foods["tea"])
    before = table_state(real_db)
    err = await refused(filing(way, foods))
    assert err.code == Code.needs_macros
    assert err.ext["food_id"] == foods["tea"]
    assert table_state(real_db) == before


# ---- the limits of the four macros hold wherever a person or an agent types them

MACRO_LIMITS = [
    ("calories", "calories", 20000),
    ("protein_g", "protein", 5000),
    ("carbs_g", "carbs", 5000),
    ("fat_g", "fat", 5000),
]


def over_the_limit(label: str, limit: int) -> str:
    return f"The {label} must be a number from 0 to {limit}."


@pytest.mark.parametrize("strict", [False, True], ids=["flag-off", "flag-on"])
@pytest.mark.parametrize(("key", "label", "limit"), MACRO_LIMITS)
async def test_a_food_edit_over_a_macro_s_limit_is_refused_and_one_at_it_is_saved(
    real_db: RealDb,
    foods: dict[str, str],
    key: str,
    label: str,
    limit: int,
    strict: bool,
) -> None:
    set_strict_macros(real_db, strict)
    before = table_state(real_db)
    err = await refused(
        lambda s: service.update_food(
            s, HH, foods["rice"], service.FoodPatch(**{key: limit + 1})
        )
    )
    assert err.code == Code.invalid_input
    assert str(err.detail) == over_the_limit(label, limit)
    assert table_state(real_db) == before
    await do(
        lambda s: service.update_food(
            s, HH, foods["rice"], service.FoodPatch(**{key: limit})
        )
    )
    assert real_db.scalar(
        f"select {key}::float8 from public.foods where id = %s",  # noqa: S608  # pyright: ignore[reportArgumentType]
        (foods["rice"],),
    ) == float(limit)


@pytest.mark.parametrize("strict", [False, True], ids=["flag-off", "flag-on"])
async def test_an_edit_is_not_refused_for_a_number_it_leaves_as_it_was(
    real_db: RealDb, foods: dict[str, str], strict: bool
) -> None:
    """A food that already holds more than the limit keeps it: an edit that names
    another field, or sends the same number again, is no edit of it. Only a different
    number over the limit is refused."""
    real_db.execute(
        "update public.foods set calories = 99999 where id = %s", (foods["rice"],)
    )
    set_strict_macros(real_db, strict)
    await do(
        lambda s: service.update_food(
            s, HH, foods["rice"], service.FoodPatch(name="Basmati Rice")
        )
    )
    await do(
        lambda s: service.update_food(
            s, HH, foods["rice"], service.FoodPatch(calories=99999, protein_g=3)
        )
    )
    assert macro_row(real_db, foods["rice"])[:2] == (99999, 3)
    err = await refused(
        lambda s: service.update_food(
            s, HH, foods["rice"], service.FoodPatch(calories=99998)
        )
    )
    assert err.code == Code.invalid_input


async def test_a_pair_merge_carries_a_stored_number_over_the_limit(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    """The number picked is the dropped food's own, not one someone typed."""
    real_db.execute(
        "update public.foods set calories = 99999 where id = %s", (foods["tea"],)
    )
    merged = await do(
        lambda s: service.merge_food_pair(
            s, HH, foods["rice"], foods["tea"], {"calories": foods["tea"]}
        )
    )
    assert merged.calories == 99999
    assert macro_row(real_db, foods["rice"])[0] == 99999


@pytest.mark.parametrize("key", ["fiber_g", "sugar_g", "alcohol_g", "caffeine_mg"])
async def test_the_other_nutrients_have_no_upper_limit(
    real_db: RealDb, foods: dict[str, str], key: str
) -> None:
    """Passes before: only the four macros have a limit."""
    set_strict_macros(real_db, True)
    await do(
        lambda s: service.update_food(
            s, HH, foods["rice"], service.FoodPatch(**{key: 99999})
        )
    )


def typed_by_an_agent(**numbers: float) -> dict[str, Any]:
    return {"calories": 100, "protein_g": 1, "carbs_g": 1, "fat_g": 1, **numbers}


@pytest.mark.parametrize("strict", [False, True], ids=["flag-off", "flag-on"])
@pytest.mark.parametrize(("key", "label", "limit"), MACRO_LIMITS)
@pytest.mark.parametrize("way", ["new food", "food by id", "new product"])
async def test_upsert_food_refuses_a_macro_over_its_limit_and_writes_nothing(
    real_db: RealDb,
    foods: dict[str, str],
    way: str,
    key: str,
    label: str,
    limit: int,
    strict: bool,
) -> None:
    set_strict_macros(real_db, strict)
    arguments: dict[str, Any] = {
        "new food": {"name": "Lard"},
        "food by id": {"food_id": foods["rice"]},
        "new product": {"name": "Brand Rice", "generic_food_id": foods["rice"]},
    }[way]
    before = table_state(real_db)
    res = await call_tool(
        ME, "upsert_food", {**arguments, **typed_by_an_agent(**{key: limit + 1})}
    )
    assert res["isError"] is True
    assert over_the_limit(label, limit) in text(res)
    assert table_state(real_db) == before
    res = await call_tool(
        ME, "upsert_food", {**arguments, **typed_by_an_agent(**{key: limit})}
    )
    assert res.get("isError") is not True, text(res)


@pytest.mark.parametrize("key", [m[0] for m in MACRO_LIMITS])
async def test_a_usual_typed_by_hand_is_refused_over_a_macro_s_limit(
    real_db: RealDb, foods: dict[str, str], key: str
) -> None:
    label, limit = next((m[1], m[2]) for m in MACRO_LIMITS if m[0] == key)
    typed = {"calories": "100", "protein_g": "1", "carbs_g": "1", "fat_g": "1"}
    typed[key] = str(limit + 1)
    before = table_state(real_db)
    err = await refused(
        lambda s: service.add_usual_by_hand(
            s,
            HH,
            service.ByHand(
                name="Lard",
                basis="per_100g",
                serving_amount=None,
                serving_unit=None,
                barcode=None,
                purchase=None,
                created_by=None,
                **typed,  # type: ignore[arg-type]
            ),
            None,
        )
    )
    assert err.code == Code.invalid_input
    assert str(err.detail) == over_the_limit(label, limit)
    assert getattr(err, "field", None) == key
    assert table_state(real_db) == before


async def test_a_usual_typed_by_hand_per_serving_is_judged_after_the_conversion(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    """500 kcal in a 2 g serving is 25000 per 100 g: refused, though 500 is small."""
    err = await refused(
        lambda s: service.add_usual_by_hand(
            s,
            HH,
            service.ByHand(
                name="Powder",
                basis="per_serving",
                serving_amount="2",
                serving_unit="g",
                calories="500",
                protein_g="1",
                carbs_g="1",
                fat_g="1",
                barcode=None,
                purchase=None,
                created_by=None,
            ),
            None,
        )
    )
    assert str(err.detail) == over_the_limit("calories", 20000)


# ---- an edit that only fills what a food lacks keeps the basis its numbers are on


def per_100_ml(real: RealDb, food_id: str, **held: float | None) -> None:
    """The food holds only ``held`` of its eight nutrients, per 100 ml."""
    values = {
        key: held.get(key)
        for key in ("calories", "protein_g", "carbs_g", "fat_g", "fiber_g")
    }
    real.execute(
        "update public.foods set calories = %(calories)s, protein_g = %(protein_g)s, "
        "carbs_g = %(carbs_g)s, fat_g = %(fat_g)s, fiber_g = %(fiber_g)s, "
        "sugar_g = null, alcohol_g = null, caffeine_mg = null, "
        "nutrition_basis = '100ml' where id = %(id)s",
        {**values, "id": food_id},
    )


def basis_of(real: RealDb, food_id: str) -> str | None:
    return real.scalar(
        "select nutrition_basis from public.foods where id = %s", (food_id,)
    )


async def test_filling_what_a_food_lacks_keeps_its_basis_with_the_flag_on(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    per_100_ml(real_db, foods["rice"], calories=64, protein_g=3.4)
    set_strict_macros(real_db, True)
    await do(
        lambda s: service.update_food(
            s,
            HH,
            foods["rice"],
            service.FoodPatch(calories=64, carbs_g=4.8, fat_g=3.6),
        )
    )
    assert macro_row(real_db, foods["rice"])[:4] == (64, 3.4, 4.8, 3.6)
    assert basis_of(real_db, foods["rice"]) == "100ml"


async def test_filling_what_a_food_lacks_keeps_its_basis_with_the_flag_off(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    per_100_ml(real_db, foods["rice"], calories=64, protein_g=3.4)
    set_strict_macros(real_db, False)
    await do(
        lambda s: service.update_food(
            s, HH, foods["rice"], service.FoodPatch(carbs_g=4.8, fat_g=3.6)
        )
    )
    assert macro_row(real_db, foods["rice"])[:4] == (64, 3.4, 4.8, 3.6)
    assert basis_of(real_db, foods["rice"]) == "100ml"


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("via", ["upsert_food", "upsert_food by barcode"])
async def test_filling_what_a_drink_lacks_through_upsert_food_keeps_its_basis_flag_on_or_off(
    real_db: RealDb, foods: dict[str, str], strict: bool, via: str
) -> None:
    per_100_ml(real_db, foods["rice"], calories=45)
    set_strict_macros(real_db, strict)
    args: dict[str, Any] = {
        "food_id": foods["rice"],
        "protein_g": 0.5,
        "carbs_g": 10.4,
        "fat_g": 0.1,
    }
    if via == "upsert_food by barcode":
        args["barcode"] = "5449000000996"
    res = await call_tool(ME, "upsert_food", args)
    assert res.get("isError") is not True, text(res)
    assert macro_row(real_db, foods["rice"])[:4] == (45, 0.5, 10.4, 0.1)
    assert basis_of(real_db, foods["rice"]) == "100ml"


@pytest.mark.parametrize(
    "patch",
    [
        {"calories": 70, "carbs_g": 4.8, "fat_g": 3.6},
        {"protein_g": None, "carbs_g": 4.8, "fat_g": 3.6},
    ],
    ids=["changes-a-number-it-has", "clears-a-number-it-has"],
)
async def test_an_edit_that_changes_a_number_the_food_has_still_drops_the_basis(
    real_db: RealDb, foods: dict[str, str], patch: dict[str, Any]
) -> None:
    """Passes before: every edit of a number dropped the basis."""
    per_100_ml(real_db, foods["rice"], calories=64, protein_g=3.4)
    set_strict_macros(real_db, True)
    await do(
        lambda s: service.update_food(s, HH, foods["rice"], service.FoodPatch(**patch))
    )
    assert basis_of(real_db, foods["rice"]) is None


async def test_an_edit_that_fills_fibre_beside_the_macros_keeps_the_basis_too(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    per_100_ml(real_db, foods["rice"], calories=64, protein_g=3.4)
    set_strict_macros(real_db, True)
    await do(
        lambda s: service.update_food(
            s,
            HH,
            foods["rice"],
            service.FoodPatch(carbs_g=4.8, fat_g=3.6, fiber_g=1),
        )
    )
    assert basis_of(real_db, foods["rice"]) == "100ml"


async def test_numbers_typed_on_a_food_that_holds_none_have_no_basis_to_keep(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    per_100_ml(real_db, foods["rice"])
    set_strict_macros(real_db, True)
    await do(
        lambda s: service.update_food(
            s,
            HH,
            foods["rice"],
            service.FoodPatch(calories=64, protein_g=3.4, carbs_g=4.8, fat_g=3.6),
        )
    )
    assert basis_of(real_db, foods["rice"]) is None


# ---- what an agent is told is true of the tool it called

HINT_TAIL = (
    " Ask the person for what is missing, then call upsert_food with it (per 100 g, or "
    "per 100 ml for a food whose numbers are per 100 ml) for {target}. Leave the "
    "numbers a food already has as they are; a new food needs all four, and a new "
    "product keeps its generic_food_id. Then send any other refused write again, "
    "naming a new food by its food_id."
)


async def test_an_edit_through_upsert_food_that_leaves_fewer_macros_is_told_what_to_send(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    res = await call_tool(
        ME, "upsert_food", {"food_id": foods["rice"], "protein_g": None}
    )
    assert res["isError"] is True
    assert text(res).endswith(HINT_TAIL.format(target=f"food_id {foods['rice']}"))
    assert "save them with upsert_food" not in text(res)


async def test_a_new_product_refused_through_upsert_food_is_told_to_keep_its_generic_food_id(
    real_db: RealDb, foods: dict[str, str]
) -> None:
    set_strict_macros(real_db, True)
    res = await call_tool(
        ME,
        "upsert_food",
        {"name": "Brand Rice", "generic_food_id": foods["rice"], "calories": 100},
    )
    assert res["isError"] is True
    assert text(res).endswith(HINT_TAIL.format(target="the name 'Brand Rice'"))


@pytest.mark.parametrize("via", ["upsert_food", "update_food"])
async def test_clearing_a_food_s_last_numbers_is_not_told_to_give_it_its_own(
    real_db: RealDb, foods: dict[str, str], via: str
) -> None:
    set_strict_macros(real_db, True)
    if via == "update_food":
        err = await refused(clear(foods["rice"], *FOUR))
        said = to_tool_result(err).to_mcp_result().content[0].text  # type: ignore[union-attr]
    else:
        res = await call_tool(
            ME, "upsert_food", {"food_id": foods["rice"], **dict.fromkeys(FOUR)}
        )
        assert res["isError"] is True
        said = text(res)
    assert said == (
        "Error: These are the last numbers for Rice. Nothing was changed, because the "
        "food would be left without numbers. Ask the person whether to leave it as it "
        "is or to give it other numbers first."
    )


# ============================================================================
# ``foods_without_numbers``: the foods the write check would refuse, listed by the row
# that is short, on real Postgres as ``foodable_app``

TYPED_NUMBERS = (120.0, 5.0, 20.0, 3.0)


def uid(rng: random.Random) -> str:
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


def add_food(
    real: RealDb,
    food_id: str,
    name: str,
    *,
    household: str = HOUSEHOLD_ID,
    kind: str = "food",
    numbers: int = 0,
    source: str | None = "manual",
    filed_under: str | None = None,
    archived: bool = False,
) -> None:
    """A food with its first ``numbers`` macros set."""
    values = [TYPED_NUMBERS[i] if i < numbers else None for i in range(4)]
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "calories, protein_g, carbs_g, fat_g, nutrition_source, generic_food_id, "
        "archived_at) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
        "case when %s then now() end)",
        (
            food_id,
            household,
            kind,
            name,
            f"{name.lower()}-{food_id[-6:]}",
            *values,
            source if numbers else None,
            filed_under,
            archived,
        ),
    )


async def listed(real: RealDb | None = None) -> list[service.Food]:
    async with run(ME) as tx:
        return await service.foods_without_numbers(FoodsStore(tx), HOUSEHOLD_ID)


async def refused_row(food_id: str) -> str | None:
    """The row ``require_numbers`` names when it refuses this food, else ``None``."""
    async with run(ME) as tx:
        store = FoodsStore(tx)
        food = await service.find_food_by_id(store, HOUSEHOLD_ID, food_id)
        try:
            await service.require_numbers(store, HOUSEHOLD_ID, food)
        except ApiError as err:
            refusal = err
        else:
            return None
    assert refusal.code == Code.needs_macros
    return str(refusal.ext["food_id"])


# ---- agrees with the write check, over random kitchens


def random_kitchen(real: RealDb, rng: random.Random) -> list[str]:
    """Plain foods with every kind of source of numbers, products filed under them
    (one a usual, others not), supplies, archived foods and a second household's
    foods, all from ``rng``. Returns the ids of the household's live foods."""
    live: list[str] = []
    products: list[str] = []
    off_documents = [EGG_OFF, PER_SERVING_OFF, CREAM_OFF]
    for n in range(rng.randint(3, 9)):
        plain = uid(rng)
        archived = rng.random() < 0.1
        supply = rng.random() < 0.1
        own = rng.choice([0, 0, 1, 2, 3, 4, 4])
        add_food(
            real,
            plain,
            f"Plain {n}",
            kind="supply" if supply else "food",
            numbers=own,
            source=rng.choice(["manual", "openfoodfacts", "estimate", None]),
            archived=archived,
        )
        if not archived:
            live.append(plain)
        mine: list[str] = []
        for m in range(rng.choice([0, 0, 1, 2, 3])):
            product = uid(rng)
            add_food(
                real,
                product,
                f"Plain {n} product {m}",
                numbers=rng.choice([0, 1, 3, 4, 4]),
                filed_under=plain,
                archived=rng.random() < 0.2,
            )
            mine.append(product)
            products.append(product)
        for product in mine:
            if not real.scalar(
                "select archived_at is not null from public.foods where id = %s",
                (product,),
            ):
                live.append(product)
        if mine and rng.random() < 0.7:
            real.execute(
                "update public.foods set usual_product_id = %s where id = %s",
                (rng.choice(mine), plain),
            )
        elif products and rng.random() < 0.1:
            # A usual that is filed under another food reads as no usual.
            real.execute(
                "update public.foods set usual_product_id = %s where id = %s",
                (rng.choice(products), plain),
            )
        pick = rng.random()
        if mine and pick < 0.3:
            real.execute(
                "update public.foods set fallback_product_id = %s where id = %s",
                (rng.choice(mine), plain),
            )
        elif pick < 0.6:
            document = rng.choice(off_documents)
            real.execute(
                "update public.foods set fallback_off_code = %s, "
                "fallback_off = %s::jsonb where id = %s",
                (
                    EGG_CODE if document is not CREAM_OFF else CREAM_CODE,
                    json.dumps(document),
                    plain,
                ),
            )
    # Another household's short foods never count here.
    add_food(real, uid(rng), "Elsewhere", household=OTHER_HOUSEHOLD_ID, numbers=0)
    return live


async def test_foods_without_numbers_lists_what_the_write_check_refuses_by_the_row_that_is_short(
    bare: RealDb,
) -> None:
    set_strict_macros(bare, True)
    seen: set[str] = set()
    some_listed = some_clear = 0
    for seed in range(40):
        rng = random.Random(seed)  # noqa: S311 - a seeded bare, not a secret
        bare.execute("delete from public.foods")
        live = random_kitchen(bare, rng)
        refused: dict[str, str | None] = {}
        for food_id in live:
            refused[food_id] = await refused_row(food_id)
        async with run(ME) as tx:
            resolved = await service.effective_foods_by_ids(
                FoodsStore(tx), HOUSEHOLD_ID, live
            )
        seen |= {eff.source for eff in resolved.values()}
        got = [food.id for food in await listed()]
        wanted = {row for row in refused.values() if row is not None}
        assert len(got) == len(set(got)), f"seed {seed}: listed twice"
        assert set(got) == wanted, f"seed {seed}"
        passing = {food_id for food_id, row in refused.items() if row is None}
        assert not passing & set(got), f"seed {seed}: a food it lets through"
        some_listed += bool(got)
        some_clear += bool(passing)
    # The kitchens met every source of numbers, short and complete.
    assert seen == {"usual", "custom", "fallback", "own"}
    assert some_listed > 10
    assert some_clear > 10


async def test_a_short_product_that_is_not_a_usual_is_listed_with_its_plain_food_complete(
    bare: RealDb,
) -> None:
    add_food(bare, "00000000-0000-4000-8000-0a0000000001", "Oats", numbers=4)
    add_food(
        bare,
        "00000000-0000-4000-8000-0a0000000002",
        "Quaker Oats",
        numbers=2,
        filed_under="00000000-0000-4000-8000-0a0000000001",
    )
    assert [food.name for food in await listed()] == ["Quaker Oats"]


async def test_a_plain_food_short_only_because_its_usual_is_short_is_listed_as_the_usual_once(
    bare: RealDb,
) -> None:
    plain = "00000000-0000-4000-8000-0a0000000011"
    usual = "00000000-0000-4000-8000-0a0000000012"
    set_strict_macros(bare, True)
    add_food(bare, plain, "Oat milk", numbers=4)
    add_food(bare, usual, "Alpro", numbers=3, filed_under=plain)
    bare.execute(
        "update public.foods set usual_product_id = %s where id = %s", (usual, plain)
    )
    assert [food.name for food in await listed()] == ["Alpro"]
    assert await refused_row(plain) == usual


async def test_supplies_archived_foods_and_other_households_foods_are_not_listed(
    bare: RealDb,
) -> None:
    add_food(bare, "00000000-0000-4000-8000-0a0000000021", "Foil", kind="supply")
    add_food(bare, "00000000-0000-4000-8000-0a0000000022", "Old", archived=True)
    add_food(
        bare,
        "00000000-0000-4000-8000-0a0000000023",
        "Theirs",
        household=OTHER_HOUSEHOLD_ID,
    )
    add_food(bare, "00000000-0000-4000-8000-0a0000000024", "Rice", numbers=4)
    assert await listed() == []


async def test_the_list_is_by_name_as_the_saved_list_sorts_it(bare: RealDb) -> None:
    for n, name in enumerate(["banana", "Banana", "apple", "Zucchini", "éclair"]):
        add_food(bare, f"00000000-0000-4000-8000-0a00000001{n:02d}", name)
    assert [food.name for food in await listed()] == [
        "apple",
        "banana",
        "Banana",
        "éclair",
        "Zucchini",
    ]


# ---- how it reads the household


def many_foods(real: RealDb, count: int) -> None:
    """``count`` plain foods (one in four with no numbers) and a product under each
    of the first half, a usual that is short for every other one."""
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "calories, protein_g, carbs_g, fat_g, nutrition_source) "
        "select ('00000000-0000-4000-8000-' || lpad(i::text, 12, '0'))::uuid, %s, "
        "'food', 'Food ' || lpad(i::text, 6, '0'), 'food ' || lpad(i::text, 6, '0'), "
        "case when i %% 4 = 0 then null else 100 end, "
        "case when i %% 4 = 0 then null else 5 end, "
        "case when i %% 4 = 0 then null else 20 end, "
        "case when i %% 4 = 0 then null else 3 end, "
        "case when i %% 4 = 0 then null else 'manual' end "
        "from generate_series(1, %s) i",
        (HOUSEHOLD_ID, count),
    )
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "calories, generic_food_id, nutrition_source) "
        "select ('10000000-0000-4000-8000-' || lpad(i::text, 12, '0'))::uuid, %s, "
        "'food', 'Product ' || lpad(i::text, 6, '0'), "
        "'product ' || lpad(i::text, 6, '0'), "
        "case when i %% 2 = 0 then 90 end, "
        "('00000000-0000-4000-8000-' || lpad(i::text, 12, '0'))::uuid, "
        "case when i %% 2 = 0 then 'manual' end "
        "from generate_series(1, %s) i",
        (HOUSEHOLD_ID, count // 2),
    )
    real.execute(
        "update public.foods f set usual_product_id = "
        "('10000000-0000-4000-8000-' || right(f.id::text, 12))::uuid "
        "where f.household_id = %s and f.generic_food_id is null "
        "and right(f.id::text, 12)::bigint <= %s",
        (HOUSEHOLD_ID, count // 2),
    )


async def statements_for(size: int, real: RealDb) -> tuple[int, list[service.Food]]:
    real.execute("delete from public.foods")
    many_foods(real, size)
    async with run(ME) as tx:
        store = FoodsStore(tx)
        with recorded_statements() as seen:
            found = await service.foods_without_numbers(store, HOUSEHOLD_ID)
    lowered = [text.lower() for text in seen]
    assert not [t for t in lowered if " for " in t or t.endswith(" for update")], seen
    return len(seen), found


async def test_it_reads_a_household_in_the_same_number_of_statements_whatever_its_size(
    bare: RealDb,
) -> None:
    small, few = await statements_for(20, bare)
    large, many = await statements_for(400, bare)
    assert small == large == 1
    # Each product (half the size) is short, and so is each plain food with no usual
    # (the upper half) whose number is a multiple of four: 10 + 3 and 200 + 50.
    assert (len(few), len(many)) == (13, 250)


OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
SAID = "Mum's lasagne came from a quick log. Edit its numbers first."


async def _quick_food(name: str = "Mum's lasagne") -> service.Food:
    """The food a quick log of these numbers makes, through the real path."""
    async with run(OWNER) as tx:
        return await nutrition.quick_log_food(
            service.store_of(tx),
            HOUSEHOLD_ID,
            OWNER,
            name,
            nutrition.MealTotals(calories=612.4, protein_g=31.25, carbs_g=60, fat_g=24),
        )


# ---------------------------------------------------------------------------
# A food a quick log made cannot be filed as a product or made a usual product, with
# ``strict-macros`` on or off: its numbers are for one serving, and the plain food it
# went under would read them as 100 g. Adding it to Usuals by itself stays allowed.


async def _quick_in[T](fn: Callable[[FoodsStore], Awaitable[T]]) -> T:
    async with run(OWNER) as tx:
        return await fn(FoodsStore(tx))


FILINGS: list[tuple[str, Callable[[str], Awaitable[Any]]]] = [
    (
        "link_product",
        lambda quick: _quick_in(
            lambda s: service.link_product(s, HOUSEHOLD_ID, quick, MILK)
        ),
    ),
    (
        "set_usual_product",
        lambda quick: _quick_in(
            lambda s: service.set_usual_product(s, HOUSEHOLD_ID, MILK, quick)
        ),
    ),
    (
        "add_product",
        lambda quick: _quick_in(
            lambda s: service.add_product(s, HOUSEHOLD_ID, MILK, quick, None)
        ),
    ),
    (
        "add_usual_from_product",
        lambda quick: _quick_in(
            lambda s: service.add_usual_from_product(
                s,
                HOUSEHOLD_ID,
                product_id=quick,
                food_id=MILK,
                new_food_name=None,
                new_food=False,
                purchase=None,
                created_by=OWNER_ID,
                notify=None,
            )
        ),
    ),
]


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize(("path", "file"), FILINGS, ids=[f[0] for f in FILINGS])
async def test_a_quick_logged_food_is_not_filed_as_a_product_or_made_a_usual_product(
    seeded: RealDb,
    strict: bool,
    path: str,
    file: Callable[[str], Awaitable[Any]],
) -> None:
    set_strict_macros(seeded, strict)
    quick = await _quick_food()
    before = table_state(seeded)

    with pytest.raises(ApiError) as refused:
        await file(quick.id)

    assert refused.value.code == Code.quick_logged_food, path
    assert refused.value.detail == SAID
    assert table_state(seeded) == before


@pytest.mark.parametrize("strict", [False, True])
async def test_a_quick_logged_product_already_filed_under_a_food_cannot_be_made_its_usual(
    seeded: RealDb, strict: bool
) -> None:
    """A quick log that older data left under a plain food as a product is still no
    usual product, since the plain food would read its one serving as 100 g."""
    set_strict_macros(seeded, strict)
    quick = await _quick_food()
    seeded.execute(
        "update public.foods set generic_food_id = %s where id = %s",
        (MILK, quick.id),
    )
    before = table_state(seeded)

    with pytest.raises(ApiError) as refused:
        await _quick_in(
            lambda s: service.set_usual_product(s, HOUSEHOLD_ID, MILK, quick.id)
        )

    assert refused.value.code == Code.quick_logged_food
    assert refused.value.detail == SAID
    assert table_state(seeded) == before


@pytest.mark.parametrize("strict", [False, True])
async def test_the_mcp_tools_refuse_a_quick_logged_food_by_name(
    seeded: RealDb, strict: bool
) -> None:
    set_strict_macros(seeded, strict)
    quick = await _quick_food()
    before = table_state(seeded)

    linked = await call_tool(
        OWNER, "link_product", {"product_food_id": quick.id, "food_id": MILK}
    )
    usual = await call_tool(
        OWNER, "set_usual_product", {"food_id": MILK, "product_food_id": quick.id}
    )

    for answered in (linked, usual):
        assert answered["isError"] is True
        assert text(answered) == f"Error: {SAID}"
    assert table_state(seeded) == before


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("PATCH", "/api/v1/foods/foods/{quick}", {"generic_food_id": MILK}),
        (
            "PUT",
            "/api/v1/foods/foods/" + MILK + "/usual-product",
            {"product_id": "{quick}"},
        ),
        (
            "POST",
            "/api/v1/foods/foods/" + MILK + "/products",
            {"product_id": "{quick}"},
        ),
        (
            "POST",
            "/api/v1/foods/usuals",
            {"from_product": {"product_id": "{quick}", "food_id": MILK}},
        ),
    ],
    ids=["patch-filing", "put-usual-product", "post-product", "post-usual"],
)
async def test_the_routes_answer_a_quick_logged_food_with_a_400_and_its_code(
    seeded: RealDb, strict: bool, method: str, path: str, body: dict[str, Any]
) -> None:
    set_strict_macros(seeded, strict)
    quick = await _quick_food()
    before = table_state(seeded)

    def fill(value: Any) -> Any:
        return value.replace("{quick}", quick.id) if isinstance(value, str) else value

    sent = {k: fill(v) for k, v in body.items()}
    if "from_product" in sent:
        sent = {"from_product": {k: fill(v) for k, v in sent["from_product"].items()}}
    res = await call(seeded, MEMBER_ID, method, fill(path), sent)

    assert res.status_code == 400, res.text
    assert res.json()["code"] == "quick_logged_food"
    assert res.json()["detail"] == SAID
    assert table_state(seeded) == before


async def test_a_quick_logged_food_can_still_be_a_usual_by_itself_and_keeps_its_mark(
    seeded: RealDb,
) -> None:
    quick = await _quick_food()
    assert quick.quick_logged is True

    saved = await _quick_in(
        lambda s: service.add_usual_from_product(
            s,
            HOUSEHOLD_ID,
            product_id=quick.id,
            food_id=None,
            new_food_name=None,
            new_food=False,
            purchase=None,
            created_by=OWNER_ID,
            notify=None,
        )
    )

    assert saved.id == quick.id
    assert saved.usual_added_at is not None
    assert saved.quick_logged is True


async def test_editing_a_number_ends_the_mark_and_the_food_can_be_filed(
    seeded: RealDb,
) -> None:
    quick = await _quick_food()
    assert quick.quick_logged is True
    await _quick_in(
        lambda s: service.update_food(
            s, HOUSEHOLD_ID, quick.id, service.FoodPatch(calories=400)
        )
    )

    filed = await _quick_in(
        lambda s: service.link_product(s, HOUSEHOLD_ID, quick.id, LARGE_EGGS)
    )

    assert filed.generic_food_id == LARGE_EGGS
    assert filed.quick_logged is False


# ---------------------------------------------------------------------------
# A merge cannot file a quick-logged food either: kept over a product that is filed
# under a plain food, it would end filed there with its mark, as ``link_product``
# refuses. A merge that ends on the other food's numbers (a person picked them) has
# no mark left, and one that files nothing is as it always was.


async def _filed_product(name: str = "Acme lasagne") -> service.Food:
    """An Open Food Facts product filed under the plain food Milk."""
    return await _quick_in(
        lambda s: service.insert_food(
            s,
            new_food(
                HOUSEHOLD_ID,
                "food",
                name,
                brand="Acme",
                generic_food_id=MILK,
                calories=150,
                protein_g=8,
                carbs_g=15,
                fat_g=6,
                nutrition_source="openfoodfacts",
                nutrition_basis="100g",
            ),
        )
    )


async def _merge_refused(how: str, real: RealDb, keep: str, drop: str) -> str:
    """The text a merge of ``drop`` into ``keep`` is refused with, by each way a
    person or an agent can ask for one."""
    if how == "tool":
        answered = await call_tool(
            OWNER, "merge_foods", {"keep_id": keep, "drop_id": drop}
        )
        assert answered["isError"] is True
        return text(answered).removeprefix("Error: ")
    if how in ("route", "pair route"):
        path = "/api/v1/foods/" + ("merges" if how == "route" else "pair-merges")
        res = await call(
            real, MEMBER_ID, "POST", path, {"keep_id": keep, "drop_id": drop}
        )
        assert res.status_code == 400, res.text
        assert res.json()["code"] == "quick_logged_food"
        return str(res.json()["detail"])
    with pytest.raises(ApiError) as refused:
        await _quick_in(
            lambda s: (
                service.merge_foods(s, HOUSEHOLD_ID, keep, drop)
                if how == "service"
                else service.merge_food_pair(s, HOUSEHOLD_ID, keep, drop, {})
            )
        )
    assert refused.value.code == Code.quick_logged_food
    return str(refused.value.detail)


@pytest.mark.parametrize("how", ["service", "pair", "tool", "route", "pair route"])
async def test_a_merge_that_would_file_a_quick_logged_food_is_refused_and_writes_nothing(
    seeded: RealDb, how: str
) -> None:
    seeded.execute("update public.household_members set agents_can_delete = true")
    quick = await _quick_food()
    product = await _filed_product()
    before = table_state(seeded)

    said = await _merge_refused(how, seeded, quick.id, product.id)

    assert said == SAID
    # No row changed and no guard record was made: the product is still live and
    # filed, and the quick log is still no one's product.
    assert table_state(seeded) == before
    assert seeded.scalar("select count(*) from public.agent_actions") == 0


@pytest.mark.parametrize(
    ("kept", "usual_of", "refused"),
    [
        pytest.param(
            {"generic_food_id": MILK}, [], True, id="filed under a plain food"
        ),
        pytest.param(
            {}, ["dropped"], True, id="made a usual by taking the dropped one's place"
        ),
        pytest.param({}, ["kept"], True, id="already a food's usual product"),
        pytest.param({}, [], False, id="files nothing"),
        pytest.param(
            {"quick_logged": False, "generic_food_id": MILK},
            [],
            False,
            id="no mark left",
        ),
        pytest.param(
            {"quick_logged": False}, ["dropped"], False, id="no mark left, a usual"
        ),
    ],
)
def test_a_merge_is_refused_only_when_it_ends_with_a_mark_and_files_the_food(
    kept: dict[str, Any], usual_of: list[str], refused: bool
) -> None:
    food = new_food(
        HOUSEHOLD_ID, "food", "Mum's lasagne", quick_logged=True, calories=612
    )
    kept_next = replace(food, **kept)
    dropped = new_food(HOUSEHOLD_ID, "food", "Acme lasagne")
    others = [
        new_food(
            HOUSEHOLD_ID,
            "food",
            f"Plain {who}",
            usual_product_id=kept_next.id if who == "kept" else dropped.id,
        )
        for who in usual_of
    ]

    if not refused:
        service.refuse_merge_that_files_a_quick_log(kept_next, dropped.id, others)
        return
    with pytest.raises(ApiError) as refusal:
        service.refuse_merge_that_files_a_quick_log(kept_next, dropped.id, others)
    assert refusal.value.code == Code.quick_logged_food
    assert refusal.value.detail == SAID


async def test_a_pair_merge_that_ends_on_the_products_numbers_files_the_food_without_its_mark(
    seeded: RealDb,
) -> None:
    quick = await _quick_food()
    product = await _filed_product()
    picks = {key: product.id for key in MACROS}

    merged = await _quick_in(
        lambda s: service.merge_food_pair(s, HOUSEHOLD_ID, quick.id, product.id, picks)
    )

    assert merged.id == quick.id
    assert merged.generic_food_id == MILK
    assert (merged.quick_logged, merged.calories) == (False, 150)


# ---------------------------------------------------------------------------
# A plain food's ingredient: matched by its name, or set by a person
#
# ``off_concepts`` is OFF's ingredients taxonomy. The load folds each entry's English
# name and its slug through ``plural_free_food_key``, the same function a food's name
# goes through, so the match is one equality on both sides.

# A taxonomy entry as OFF writes it: its id, its English name (None where it has no
# English one) and the foods named in a household that should be matched to it.
_INGREDIENTS: dict[str, tuple[str | None, tuple[str, ...]]] = {
    "en:egg": ("Egg", ("Egg", "eggs", "EGGS", "  Eggs  ", "egg", "Egg  ")),
    "en:tomato": ("Tomato", ("tomato", "Tomatoes", "TOMATOES", "tomatoes ")),
    "en:strawberry": ("Strawberry", ("Strawberries", "strawberry", "STRAWBERRY")),
    "en:cherry": ("Cherry", ("cherries", "Cherry", "CHERRIES")),
    "en:peach": ("Peach", ("peaches", "Peach")),
    "en:radish": ("Radish", ("radishes", "Radish")),
    "en:potato": ("Potato", ("Potatoes", "potato")),
    "en:wheat-flour": (
        "Wheat flour",
        ("wheat flour", "Wheat-flour", "WHEAT  FLOUR", "wheat flours", "wheat_flour"),
    ),
    "en:sunflower-oil": ("Sunflower oil", ("sunflower oil", "Sunflower-Oil")),
    "en:jalapeno": ("Jalapeño", ("jalapeño", "JALAPEÑO", "jalapeno", "Jalapenos")),
    "en:sea-salt": (None, ("sea salt", "Sea-Salt", "SEA SALT", "sea salts")),
    "en:chickpea": ("Chickpea", ("chickpeas", "Chickpea", "Chickpeas")),
    "en:blueberry": ("Blueberry", ("Blueberries", "blueberry")),
    "en:olive-oil": ("Olive oil", ("olive oil", "Olive-Oil", "olive   oil")),
    "en:basil": ("Basil", ("basil", "Basil ", "BASIL")),
    "en:oat": ("Oat", ("Oats", "oat", "OATS")),
    "en:anchovy": ("Anchovy", ("anchovies", "Anchovy")),
    "en:leaf-lettuce": ("Leaf lettuce", ("leaf lettuce", "Leaf-Lettuces")),
}


def _seed_ingredients(
    real: RealDb, entries: Mapping[str, tuple[str | None, Any]] | None = None
) -> None:
    """Replace ``off_concepts`` with these entries, read as the sync reads the
    taxonomy file (``parse_taxonomy``), so ``folded`` and ``folded_slug`` are what a
    load stores."""
    named = entries if entries is not None else _INGREDIENTS
    body: dict[str, object] = {
        f"en:filler-{n}": {"name": {"en": f"filler {n}"}, "parents": []}
        for n in range(off_sync.MIN_TAXONOMY_ENTRIES)
    }
    for concept_id, (name_en, _foods_named) in named.items():
        body[concept_id] = {
            "name": {"en": name_en} if name_en else {},
            "parents": [],
        }
    parsed = [
        c
        for c in off_sync.parse_taxonomy(json.dumps(body).encode())
        if not c.id.startswith("en:filler-")
    ]
    real.execute("delete from public.off_concepts")
    real.execute(
        "insert into public.off_concepts (id, name_en, folded, folded_slug, parents) "
        "select r.id, r.name_en, r.folded, r.folded_slug, '{}' "
        "from jsonb_to_recordset(%s::jsonb) "
        "as r(id text, name_en text, folded text, folded_slug text)",
        (
            json.dumps(
                [
                    {
                        "id": c.id,
                        "name_en": c.name_en,
                        "folded": c.folded,
                        "folded_slug": c.folded_slug,
                    }
                    for c in parsed
                ]
            ),
        ),
    )


async def _matched(name: str) -> str | None:
    return await _foods(lambda s: service.assign_concept(s, name))


_INGREDIENT_NAMES = [
    pytest.param(concept_id, name, id=f"{concept_id}:{name!r}")
    for concept_id, (_label, names) in _INGREDIENTS.items()
    for name in names
]


@pytest.mark.parametrize(("concept_id", "name"), _INGREDIENT_NAMES)
async def test_a_name_that_folds_to_one_ingredient_gets_it_by_name_or_slug(
    events_db: RealDb, concept_id: str, name: str
) -> None:
    _seed_ingredients(events_db)

    assert await _matched(name) == concept_id


async def test_every_ingredient_name_and_slug_is_folded_by_the_foods_own_function(
    events_db: RealDb,
) -> None:
    # The two sides agree because ``load`` folds through ``plural_free_food_key``;
    # nothing here recomputes the fold the way the code does: the literals say what
    # each real-shaped name and slug come to.
    _seed_ingredients(events_db)

    stored = {
        r[0]: (r[1], r[2])
        for r in events_db.rows(
            "select id, folded, folded_slug from public.off_concepts"
        )
    }

    assert stored["en:strawberry"] == ("strawberri", "strawberri")
    assert stored["en:tomato"] == ("tomato", "tomato")
    assert stored["en:wheat-flour"] == ("wheat flour", "wheat flour")
    assert stored["en:jalapeno"] == ("jalape o", "jalapeno")
    assert stored["en:sea-salt"] == ("sea salt", "sea salt")
    assert stored["en:peach"] == ("peach", "peach")
    assert stored["en:anchovy"] == ("anchovi", "anchovi")


@pytest.mark.parametrize(
    "name",
    [
        "Eggs benedict",
        "egg whites",
        "Free range eggs",
        "Tomato sauce",
        "xyzzy",
        "",
        "   ",
        "123",
        "wheat",
        "Jalape",
    ],
)
async def test_a_name_no_ingredient_folds_to_has_no_concept(
    events_db: RealDb, name: str
) -> None:
    _seed_ingredients(events_db)

    assert await _matched(name) is None
    # A name of one ingredient does get it, from the same entries.
    assert await _matched("Tomato") == "en:tomato"


async def test_a_name_two_ingredients_fold_to_has_no_concept(
    events_db: RealDb,
) -> None:
    # One matches by its name, the other by its slug: two ingredients, so none.
    _seed_ingredients(
        events_db,
        {
            "en:chilli-pepper": ("Chili pepper", ()),
            "en:hot-pepper": ("Chilli pepper", ()),
            "en:sweet-pepper": ("Sweet pepper", ()),
            "en:bell-pepper": ("Sweet pepper", ()),
        },
    )

    assert await _matched("Chilli pepper") is None
    assert await _matched("Chili pepper") == "en:chilli-pepper"
    assert await _matched("Hot pepper") == "en:hot-pepper"
    # Two entries with the same English name are two entries.
    assert await _matched("Sweet pepper") is None


async def test_an_entry_that_matches_by_name_and_by_slug_is_one_entry(
    events_db: RealDb,
) -> None:
    _seed_ingredients(events_db, {"en:egg": ("Egg", ())})

    assert await _matched("eggs") == "en:egg"


@pytest.mark.parametrize("plurals", [True, False])
async def test_the_plurals_setting_makes_no_difference_to_the_match(
    events_db: RealDb, plurals: bool
) -> None:
    _seed_ingredients(events_db)
    _plurals(events_db, plurals)

    assert await _matched("Strawberries") == "en:strawberry"
    assert await _matched("strawberry") == "en:strawberry"
    assert await _matched("Eggs") == "en:egg"


def _assigned(real: RealDb, on: bool = True) -> None:
    """The copy is whole: ready, of the version and the region the sync is set to, and
    matched to ingredients by the sync's first pass (or not yet, when ``on`` is false)."""
    real.execute(
        "insert into public.off_sync_state "
        "(id, region, ready, kept_version, concepts_assigned_at) "
        "values (1, %s, true, %s, case when %s then now() end) "
        "on conflict (id) do update set region = excluded.region, ready = true, "
        "kept_version = excluded.kept_version, "
        "concepts_assigned_at = excluded.concepts_assigned_at",
        (off_sync.current_region(), off_sync.KEPT_VERSION, on),
    )


# Each of these takes one part away from "the copy is whole now": the sync's first match
# has finished, the copy is ready, of the version the code keeps and of the region the
# sync is set to. A copy short of any one is half filled or of another shape, and no
# event searches it.
_COPY_NOT_WHOLE = {
    "the first match has not finished": (
        "update public.off_sync_state set concepts_assigned_at = null"
    ),
    "the copy is not ready": "update public.off_sync_state set ready = false",
    "a rewrite is owed": (
        "update public.off_sync_state set kept_version = kept_version - 1"
    ),
    "the region changed": (
        "update public.off_sync_state set region = region || '-elsewhere'"
    ),
    "the sync has no state": "delete from public.off_sync_state",
}


# Ingredients a household's foods are named after: "Eggs" is one entry, "Pepper" two
# (by name and by slug), "Quinoa" none.
_CALLER_INGREDIENTS: dict[str, tuple[str | None, Any]] = {
    "en:egg": ("Egg", ()),
    "en:oat": ("Oat", ()),
    "en:black-pepper": ("Pepper", ()),
    "en:pepper": ("Black pepper", ()),
}
_CALLER_NAMES = [
    pytest.param("Eggs", "en:egg", id="one match"),
    pytest.param("Pepper", None, id="several matches"),
    pytest.param("Quinoa", None, id="no match"),
]


def _ingredient_world(real: RealDb) -> None:
    """Ingredients, a copy with one row for eggs and the sync's first match done."""
    _seed_ingredients(real, _CALLER_INGREDIENTS)
    _copy(real, [("0001", _off_doc("Large eggs"), "en:egg")])
    _assigned(real)


async def _stored_concept(
    real: RealDb, food_id: str
) -> tuple[str | None, str | None, str | None]:
    row = real.rows(
        "select concept, concept_source, fallback_off_code from public.foods "
        "where id = %s",
        (food_id,),
    )[0]
    return row[0], row[1], row[2]


async def _made_by_find_or_create(real: RealDb, name: str) -> str:
    made = await _foods(
        lambda s: service.find_or_create_manual_food(s, HH, "food", name)
    )
    return made.id


async def _made_by_the_upsert_tool(real: RealDb, name: str) -> str:
    result = await call_tool(ME, "upsert_food", {"name": name, "new_food": True})
    return str(result["structuredContent"]["id"])


async def _made_as_a_usual_by_hand(real: RealDb, name: str) -> str:
    return (await _by_hand(name)).id


async def _made_as_a_usual_from_a_product(real: RealDb, name: str) -> str:
    product = await _plain_food("Kirkland bars", brand="Kirkland", **EVENT_MACROS)
    made = await add(product.id, new_food_name=name)
    return made.id


async def _made_by_a_shared_recipe(real: RealDb, name: str) -> str:
    none = dict.fromkeys(
        (
            "calories",
            "protein_g",
            "carbs_g",
            "fat_g",
            "fiber_g",
            "sugar_g",
            "saturated_fat_g",
            "alcohol_g",
            "caffeine_mg",
            "grams_per_ml",
            "grams_per_each",
        )
    )
    doc = {
        "version": 1,
        "name": f"Soup of {name}",
        "portions": 4,
        "instructions": "Simmer.",
        "tags": [],
        "ingredients": [
            {"food_name": name, "amount": 200, "unit": "g", "food": none},
        ],
    }
    async with run(ME) as tx:
        done = await recipes_service.import_shared_document(tx, HH, OWNER_ID, doc)
    return done.ingredients[0].food_id


_MATCHING_CALLERS = {
    "find_or_create_manual_food": _made_by_find_or_create,
    "the upsert_food tool": _made_by_the_upsert_tool,
    "add_usual_by_hand": _made_as_a_usual_by_hand,
    "add_usual_from_product": _made_as_a_usual_from_a_product,
    "a shared recipe": _made_by_a_shared_recipe,
}


@pytest.mark.parametrize(("name", "concept"), _CALLER_NAMES)
@pytest.mark.parametrize("caller", list(_MATCHING_CALLERS))
async def test_every_path_that_makes_a_plain_food_matches_its_name_to_an_ingredient(
    events_db: RealDb, caller: str, name: str, concept: str | None
) -> None:
    _ingredient_world(events_db)

    food_id = await _MATCHING_CALLERS[caller](events_db, name)

    stored = await _stored_concept(events_db, food_id)
    assert stored[:2] == ((concept, "name") if concept is not None else (None, None))
    # The food that got an ingredient reads the numbers of a row of it in the same
    # transaction, unless numbers of its own come first (a usual made by hand, a
    # product made its usual); one with none reads none.
    own = caller in ("add_usual_by_hand", "add_usual_from_product")
    assert stored[2] == ("0001" if concept is not None and not own else None)


async def _made_as_a_product_of_a_plain_food(real: RealDb, name: str) -> str:
    plain = await _plain_food("Dairy free spread")
    made = await _foods(
        lambda s: service.create_product(
            s, HH, plain.id, name, {"calories": 400, "protein_g": 20, "carbs_g": 2}
        )
    )
    return made.id


async def _made_from_a_scanned_hit(real: RealDb, name: str) -> str:
    hit = {
        "name": name,
        "brand": None,
        "per_100": {"calories": 70, "protein_g": 1, "carbs_g": 10, "fat_g": 1},
    }
    made, created = await _foods(
        lambda s: service.find_or_create_food_by_barcode_from_hit(
            s, HH, "5012345678900", hit
        )
    )
    assert created
    return made.id


async def _made_as_a_quick_log(real: RealDb, name: str) -> str:
    made = await _foods(
        lambda s: service.find_or_create_manual_food(
            s,
            HH,
            "food",
            name,
            fields={"quick_logged": True, "calories": 400, "protein_g": 20},
        )
    )
    return made.id


async def _made_as_a_supply(real: RealDb, name: str) -> str:
    made = await _foods(
        lambda s: service.find_or_create_manual_food(s, HH, "supply", name)
    )
    return made.id


async def _made_with_a_brand(real: RealDb, name: str) -> str:
    return (await _branded(name)).id


_SKIPPING_CALLERS = {
    "create_product": _made_as_a_product_of_a_plain_food,
    "find_or_create_food_by_barcode_from_hit": _made_from_a_scanned_hit,
    "a quick log's food": _made_as_a_quick_log,
    "a supply": _made_as_a_supply,
    "a branded food": _made_with_a_brand,
}


@pytest.mark.parametrize(("name", "_concept"), _CALLER_NAMES)
@pytest.mark.parametrize("caller", list(_SKIPPING_CALLERS))
async def test_a_product_a_scanned_food_a_quick_log_a_supply_and_a_branded_food_get_no_ingredient(
    events_db: RealDb, caller: str, name: str, _concept: str | None
) -> None:
    _ingredient_world(events_db)

    food_id = await _SKIPPING_CALLERS[caller](events_db, name)

    assert await _stored_concept(events_db, food_id) == (None, None, None)
    # A plain food made the same way next to it does get its ingredient.
    plain_id = await _made_by_find_or_create(events_db, "Oats")
    assert (await _stored_concept(events_db, plain_id))[:2] == ("en:oat", "name")


# ---- strict macros: a brand new food asks for its numbers, an existing one does not


async def test_with_strict_macros_a_food_made_by_name_still_asks_for_its_numbers_though_its_ingredient_has_some(
    events_db: RealDb,
) -> None:
    _ingredient_world(events_db)
    set_strict_macros(events_db, True)

    with pytest.raises(ApiError) as refused:
        await required("", make="Eggs")

    assert refused.value.code == Code.needs_macros
    assert refused.value.ext["missing"] == [
        "calories",
        "protein_g",
        "carbs_g",
        "fat_g",
    ]
    # The refusal rolled the food back, so the body names no id for it.
    assert refused.value.ext["food_id"] is None
    assert (
        events_db.scalar("select count(*) from public.foods where name = 'Eggs'") == 0
    )


async def test_with_strict_macros_the_numbers_sent_for_a_food_made_by_name_are_saved_as_its_own(
    events_db: RealDb,
) -> None:
    _ingredient_world(events_db)
    set_strict_macros(events_db, True)

    made = await required("", macros(), make="Eggs")

    assert stored(events_db, made.id)[:5] == (120, 4, 20, 2, "manual")
    # Numbers of its own come before any fallback: the one it read is let go.
    assert await _stored_concept(events_db, made.id) == ("en:egg", "name", None)


async def test_with_strict_macros_a_food_the_household_already_has_passes_on_its_ingredients_numbers(
    events_db: RealDb,
) -> None:
    _ingredient_world(events_db)
    existing = await _plain_food("Eggs")
    assert (await _stored_concept(events_db, existing.id))[2] == "0001"
    set_strict_macros(events_db, True)

    got = await required(existing.id)

    assert got.id == existing.id


async def test_without_strict_macros_a_food_made_by_name_reads_its_ingredients_numbers(
    events_db: RealDb,
) -> None:
    _ingredient_world(events_db)

    made = await required("", make="Eggs")

    assert made.fallback_off_code == "0001"
    eff = (await _foods(lambda s: service.effective_foods_by_ids(s, HH, [made.id])))[
        made.id
    ]
    assert (eff.food.calories, eff.food.protein_g) == (410, 25)


async def test_the_upsert_food_tool_answers_a_new_food_with_the_numbers_its_ingredient_gives_it(
    events_db: RealDb,
) -> None:
    _ingredient_world(events_db)

    made = await call_tool(ME, "upsert_food", {"name": "Eggs", "new_food": True})

    assert made.get("isError") is not True, text(made)
    answer = made["structuredContent"]
    assert (answer["calories"], answer["protein_g"], answer["carbs_g"]) == (
        410,
        25,
        1.3,
    )
    assert answer["fat_g"] == 33


async def test_with_strict_macros_the_upsert_food_tool_still_asks_a_new_food_for_its_numbers(
    events_db: RealDb,
) -> None:
    _ingredient_world(events_db)
    set_strict_macros(events_db, True)

    refused = await call_tool(ME, "upsert_food", {"name": "Eggs", "new_food": True})

    assert refused["isError"] is True
    # The refusal names the numbers the new food lacks, not only the food.
    assert (
        "Eggs is new to your household, so it needs calories, protein, carbs and fat."
        in text(refused)
    )
    assert (
        events_db.scalar("select count(*) from public.foods where name = 'Eggs'") == 0
    )


# ---- a person sets or clears a plain food's ingredient

_PERSON_INGREDIENTS: dict[str, tuple[str | None, Any]] = {
    "en:egg": ("Egg", ()),
    "en:oat": ("Oat", ()),
    "en:flour": ("Flour", ()),
}


def _oat_doc() -> dict[str, Any]:
    return {
        "product_name": "Rolled oats",
        "nutriments": {
            "energy-kcal_100g": 370,
            "proteins_100g": 13,
            "carbohydrates_100g": 60,
            "fat_100g": 7,
        },
    }


def _person_world(real: RealDb) -> None:
    """Three ingredients, a copy with a row for eggs and one for oats, the sync's
    first match done."""
    _seed_ingredients(real, _PERSON_INGREDIENTS)
    _copy(
        real,
        [("0001", _off_doc("Large eggs"), "en:egg"), ("0002", _oat_doc(), "en:oat")],
    )
    _assigned(real)


async def _set_concept(food_id: str, concept: str | None) -> service.Food:
    return await _foods(lambda s: service.set_concept(s, HH, food_id, concept))


def _concept_row(real: RealDb, food_id: str) -> tuple[Any, ...]:
    return real.rows(
        "select concept, concept_source, fallback_off_code, fallback_product_id::text, "
        "updated_at from public.foods where id = %s",
        (food_id,),
    )[0]


async def test_a_person_sets_a_plain_foods_ingredient_and_it_reads_that_rows_numbers(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    porridge = await _plain_food("Porridge")
    assert await _stored_concept(events_db, porridge.id) == (None, None, None)

    done = await _set_concept(porridge.id, "en:oat")

    assert (done.concept, done.concept_source) == ("en:oat", "person")
    assert done.fallback_off_code == "0002"
    assert await _stored_concept(events_db, porridge.id) == (
        "en:oat",
        "person",
        "0002",
    )


async def test_a_new_ingredient_lets_go_of_the_old_ones_pick_but_not_of_a_bought_product(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    assert (await _stored_concept(events_db, eggs.id))[2] == "0001"
    # A person's other ingredient with no row at all: nothing replaces the old pick.
    await _set_concept(eggs.id, "en:flour")
    assert await _stored_concept(events_db, eggs.id) == ("en:flour", "person", None)

    # A bought product's pick is not a pick of the ingredient: it stays.
    plain = await _plain_food("Oat drink")
    product = await _event_product(plain, "Brand oat drink")
    events_db.execute(
        "update public.foods set concept = 'en:oat', concept_source = 'name' "
        "where id = %s",
        (plain.id,),
    )
    await _set_concept(plain.id, "en:egg")
    assert _pick(events_db, plain) == product.id


async def test_letting_go_of_a_pick_spares_the_code_it_is_told_to_keep_and_a_bought_product(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    assert _name_and_pick(events_db, eggs.id)[3] == "0001"

    await _foods(lambda s: s.drop_concept_pick(HH, eggs.id, "0001"))
    assert _name_and_pick(events_db, eggs.id)[3] == "0001"

    await _foods(lambda s: s.drop_concept_pick(HH, eggs.id, "5000112637922"))
    assert _name_and_pick(events_db, eggs.id)[3] is None

    product = await _event_product(eggs, "Brand eggs")
    await _foods(lambda s: service.refresh_for_event(s, HH, [eggs.id]))
    assert _pick(events_db, eggs) == product.id
    await _foods(lambda s: s.drop_concept_pick(HH, eggs.id, None))
    assert _pick(events_db, eggs) == product.id


async def test_a_foods_own_open_food_facts_code_is_not_a_pick_of_its_ingredient(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    events_db.execute(
        "update public.foods set off_source_id = '5000112637922', "
        "nutrition_source = 'openfoodfacts' where id = %s",
        (eggs.id,),
    )
    events_db.execute(
        "update public.foods set fallback_off_code = '5000112637922' where id = %s",
        (eggs.id,),
    )
    # (The copy holds its own row under the code OFF writes it by.)
    events_db.execute(
        "insert into public.off_products (code, product, last_modified_t, concept) "
        "values ('5000112637922', %s::jsonb, 1, null)",
        (json.dumps(_off_doc("Its own row")),),
    )
    events_db.execute(
        "update public.foods set fallback_off = %s::jsonb where id = %s",
        (json.dumps(_off_doc("Its own row")), eggs.id),
    )

    await _set_concept(eggs.id, "en:flour")

    assert (await _stored_concept(events_db, eggs.id))[2] == "5000112637922"


async def test_clearing_a_foods_ingredient_keeps_it_a_persons_so_a_rename_does_not_match_it_again(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")

    cleared = await _set_concept(eggs.id, None)

    assert (cleared.concept, cleared.concept_source) == (None, "person")
    assert await _stored_concept(events_db, eggs.id) == (None, "person", None)

    await _renamed_by_patch(eggs.id, "Oats")

    assert _name_and_pick(events_db, eggs.id) == ("Oats", None, "person", None)


async def test_setting_the_ingredient_a_food_has_changes_only_who_set_it_and_keeps_its_pick(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    before = _concept_row(events_db, eggs.id)
    assert before[:3] == ("en:egg", "name", "0001")
    # Before the sync's first match no search runs, so a pick let go of is gone.
    _assigned(events_db, False)

    await _set_concept(eggs.id, "en:egg")

    after = _concept_row(events_db, eggs.id)
    assert after[:3] == ("en:egg", "person", "0001")
    assert after[4] > before[4]


async def test_setting_the_same_ingredient_again_and_clearing_an_empty_one_again_write_nothing(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    quinoa = await _plain_food("Quinoa")
    await _set_concept(eggs.id, "en:egg")
    await _set_concept(quinoa.id, None)
    first = (_concept_row(events_db, eggs.id), _concept_row(events_db, quinoa.id))

    await _set_concept(eggs.id, "en:egg")
    await _set_concept(quinoa.id, None)

    assert (
        _concept_row(events_db, eggs.id),
        _concept_row(events_db, quinoa.id),
    ) == first


async def test_an_ingredient_the_taxonomy_does_not_have_is_refused_and_nothing_is_written(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    before = _concept_row(events_db, eggs.id)

    with pytest.raises(ApiError) as refused:
        await _set_concept(eggs.id, "en:no-such-thing")

    assert refused.value.code == Code.unknown_concept
    assert _concept_row(events_db, eggs.id) == before


@pytest.mark.parametrize("kind", ["supply", "product"])
async def test_only_a_plain_food_has_an_ingredient_to_set(
    events_db: RealDb, kind: str
) -> None:
    _person_world(events_db)
    plain = await _plain_food("Oat drink")
    if kind == "supply":
        target = await _foods(
            lambda s: service.find_or_create_manual_food(s, HH, "supply", "Foil")
        )
    else:
        target = await _event_product(plain, "Brand oat drink")

    with pytest.raises(ApiError) as refused:
        await _set_concept(target.id, "en:oat")

    assert refused.value.code == Code.not_a_plain_food
    assert _concept_row(events_db, target.id)[:2] == (None, None)


@pytest.mark.parametrize("gone", ["archived", "unknown", "not_a_uuid"])
async def test_an_archived_or_unknown_food_has_no_ingredient_to_set(
    events_db: RealDb, gone: str
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    if gone == "archived":
        events_db.execute(
            "update public.foods set archived_at = now() where id = %s", (eggs.id,)
        )
    target = {
        "archived": eggs.id,
        "unknown": str(uuid.uuid4()),
        "not_a_uuid": "not-a-uuid",
    }[gone]

    with pytest.raises(service.FoodsInputError) as refused:
        await _set_concept(target, "en:oat")

    assert refused.value.detail == "Unknown food."


async def test_a_person_can_set_an_ingredient_on_a_branded_food_that_the_name_never_matches(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    branded = await _branded("Eggs", brand="Kirkland")
    assert await _stored_concept(events_db, branded.id) == (None, None, None)

    done = await _set_concept(branded.id, "en:egg")

    assert (done.concept, done.concept_source) == ("en:egg", "person")


async def test_with_strict_macros_an_ingredient_change_that_leaves_a_food_no_numbers_is_refused(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    assert (await _stored_concept(events_db, eggs.id))[2] == "0001"
    set_strict_macros(events_db, True)
    before = _concept_row(events_db, eggs.id)

    with pytest.raises(ApiError) as refused:
        await _set_concept(eggs.id, "en:flour")

    assert refused.value.code == Code.last_numbers
    assert _concept_row(events_db, eggs.id) == before
    # An ingredient with a row to read instead is no loss.
    done = await _set_concept(eggs.id, "en:oat")
    assert done.fallback_off_code == "0002"


async def test_a_new_ingredient_waits_for_the_sync_before_it_searches_the_copy(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    _assigned(events_db, False)
    porridge = await _plain_food("Porridge")

    done = await _set_concept(porridge.id, "en:oat")

    # The ingredient is kept; the sync's first match chooses the row.
    assert (done.concept, done.fallback_off_code) == ("en:oat", None)

    # Once the sync has matched the whole copy, a new ingredient reads its row at once.
    _assigned(events_db)
    again = await _set_concept(porridge.id, "en:egg")

    assert (again.concept, again.fallback_off_code) == ("en:egg", "0001")


# ---- a rename matches the new name again, unless a person chose the ingredient


def _renamed_by_patch(food_id: str, name: str, **more: Any) -> Awaitable[service.Food]:
    return _foods(
        lambda s: service.update_food(
            s, HH, food_id, service.FoodPatch(name=name, **more)
        )
    )


def _name_and_pick(real: RealDb, food_id: str) -> tuple[Any, ...]:
    return real.rows(
        "select name, concept, concept_source, fallback_off_code "
        "from public.foods where id = %s",
        (food_id,),
    )[0]


async def test_a_rename_to_a_name_with_no_ingredient_clears_it_and_lets_go_of_its_pick(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    assert _name_and_pick(events_db, eggs.id) == ("Eggs", "en:egg", "name", "0001")

    await _renamed_by_patch(eggs.id, "Quinoa")

    assert _name_and_pick(events_db, eggs.id) == ("Quinoa", None, None, None)


async def test_a_rename_to_a_name_of_another_ingredient_takes_that_ingredient_and_its_row(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")

    await _renamed_by_patch(eggs.id, "Oats")

    assert _name_and_pick(events_db, eggs.id) == ("Oats", "en:oat", "name", "0002")


async def test_a_rename_that_gives_a_food_with_no_ingredient_one_gives_it_its_row(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    quinoa = await _plain_food("Quinoa")
    assert _name_and_pick(events_db, quinoa.id)[1:] == (None, None, None)

    await _renamed_by_patch(quinoa.id, "Eggs")

    assert _name_and_pick(events_db, quinoa.id) == ("Eggs", "en:egg", "name", "0001")


@pytest.mark.parametrize("assigned", [True, False])
async def test_a_rename_to_a_name_of_the_same_ingredient_keeps_the_pick(
    events_db: RealDb, assigned: bool
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    # Before the sync's first match no search runs, so a pick let go of is gone.
    _assigned(events_db, assigned)

    await _renamed_by_patch(eggs.id, "Egg")

    assert _name_and_pick(events_db, eggs.id) == ("Egg", "en:egg", "name", "0001")


@pytest.mark.parametrize("chosen", ["en:oat", None])
async def test_a_rename_never_touches_an_ingredient_a_person_chose_or_cleared(
    events_db: RealDb, chosen: str | None
) -> None:
    _person_world(events_db)
    food = await _plain_food("Porridge")
    await _set_concept(food.id, chosen)
    before = _name_and_pick(events_db, food.id)

    await _renamed_by_patch(food.id, "Eggs")

    after = _name_and_pick(events_db, food.id)
    assert after[0] == "Eggs"
    assert after[1:] == before[1:] == (chosen, "person", "0002" if chosen else None)


async def test_a_rename_keeps_a_bought_product_s_pick_and_the_foods_own_code(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    plain = await _plain_food("Eggs")
    product = await _event_product(plain, "Brand eggs")
    await _foods(lambda s: service.refresh_for_event(s, HH, [plain.id]))
    assert _pick(events_db, plain) == product.id

    await _renamed_by_patch(plain.id, "Quinoa")

    assert _pick(events_db, plain) == product.id
    assert _name_and_pick(events_db, plain.id)[1:3] == (None, None)

    scanned = await _plain_food("Oats")
    # Nothing searches before the sync's first match: a pick let go of would stay gone.
    _assigned(events_db, False)
    events_db.execute(
        "update public.foods set off_source_id = '5000112637922', "
        "nutrition_source = 'openfoodfacts' where id = %s",
        (scanned.id,),
    )
    events_db.execute(
        "insert into public.off_products (code, product, last_modified_t, concept) "
        "values ('5000112637922', %s::jsonb, 1, null)",
        (json.dumps(_off_doc("Its own row")),),
    )
    events_db.execute(
        "update public.foods set fallback_off_code = '5000112637922', "
        "fallback_off = %s::jsonb where id = %s",
        (json.dumps(_off_doc("Its own row")), scanned.id),
    )

    await _renamed_by_patch(scanned.id, "Rye")

    assert _name_and_pick(events_db, scanned.id)[3] == "5000112637922"


async def test_a_rename_that_gives_a_food_a_brand_matches_nothing(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")

    await _renamed_by_patch(eggs.id, "Oats", brand="Quaker")

    assert _name_and_pick(events_db, eggs.id)[1:] == (None, None, None)
    # The same name without a brand does match.
    quinoa = await _plain_food("Quinoa")
    await _renamed_by_patch(quinoa.id, "Oats")
    assert _name_and_pick(events_db, quinoa.id) == ("Oats", "en:oat", "name", "0002")


async def test_an_edit_that_leaves_what_the_match_reads_alone_leaves_the_ingredient_alone(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    # An automatic ingredient the name does not give now (a taxonomy that has changed):
    # an edit of what the match does not read does not work it out again.
    events_db.execute(
        "update public.foods set concept = 'en:oat' where id = %s", (eggs.id,)
    )

    await _foods(
        lambda s: service.update_food(
            s, HH, eggs.id, service.FoodPatch(default_unit="ml", name="Eggs")
        )
    )

    assert _name_and_pick(events_db, eggs.id)[1:3] == ("en:oat", "name")


async def test_a_persons_ingredient_the_taxonomy_no_longer_has_counts_as_none_for_the_search(
    events_db: RealDb,
) -> None:
    """The copy still holds rows of an ingredient a newer taxonomy dropped, and a food a
    person gave it keeps it (shown by its slug): the search reads none of those rows,
    but reads them while no taxonomy is loaded at all."""
    _person_world(events_db)
    porridge = await _plain_food("Porridge")
    await _set_concept(porridge.id, "en:egg")
    assert _name_and_pick(events_db, porridge.id)[3] == "0001"
    events_db.execute(
        "update public.foods set fallback_off_code = null, fallback_off = null "
        "where id = %s",
        (porridge.id,),
    )
    events_db.execute("delete from public.off_concepts where id = 'en:egg'")

    await _foods(lambda s: service.refresh_fallback(s, HH, [porridge.id]))

    assert _name_and_pick(events_db, porridge.id)[1:] == ("en:egg", "person", None)
    events_db.execute("delete from public.off_concepts")
    await _foods(lambda s: service.refresh_fallback(s, HH, [porridge.id]))
    assert _name_and_pick(events_db, porridge.id)[3] == "0001"


async def test_with_strict_macros_a_rename_that_leaves_a_food_no_numbers_is_refused(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    set_strict_macros(events_db, True)
    before = _name_and_pick(events_db, eggs.id)

    with pytest.raises(ApiError) as refused:
        await _renamed_by_patch(eggs.id, "Quinoa")

    assert refused.value.code == Code.last_numbers
    assert _name_and_pick(events_db, eggs.id) == before
    # A name whose ingredient has a row to read in its place is no loss.
    await _renamed_by_patch(eggs.id, "Oats")
    assert _name_and_pick(events_db, eggs.id) == ("Oats", "en:oat", "name", "0002")


async def test_with_strict_macros_a_rename_of_a_food_with_numbers_of_its_own_is_no_loss(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs", **EVENT_MACROS)
    set_strict_macros(events_db, True)

    await _renamed_by_patch(eggs.id, "Quinoa")

    assert _name_and_pick(events_db, eggs.id)[:3] == ("Quinoa", None, None)


async def test_a_rename_takes_the_plain_food_s_locks_in_the_one_order(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _person_world(events_db)
    plain, product = await _event_pair(True, events_db)
    locks = _Locks(monkeypatch)

    await _renamed_by_patch(plain.id, "Oats")

    assert locks.problems() == []
    assert locks.calls[0][plain.id] == "no key update"
    assert locks.calls[0][product.id] == "key share"


async def test_a_rename_of_a_product_gives_the_product_no_ingredient(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    plain = await _plain_food("Oat drink")
    product = await _event_product(plain, "Brand oat drink")

    await _renamed_by_patch(product.id, "Oats")

    assert _name_and_pick(events_db, product.id)[1:] == (None, None, None)
    # A plain food renamed to another ingredient's name does match.
    quinoa = await _plain_food("Quinoa")
    await _renamed_by_patch(quinoa.id, "Eggs")
    assert _name_and_pick(events_db, quinoa.id) == ("Eggs", "en:egg", "name", "0001")


async def test_an_automatic_choice_never_overwrites_a_persons_even_when_it_is_late(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    food = await _plain_food("Porridge")
    await _set_concept(food.id, "en:flour")

    async with run(ME) as tx:
        changed = await FoodsStore(tx).set_concept_by_name(HH, food.id, "en:oat")

    assert changed is False
    assert _name_and_pick(events_db, food.id)[1:3] == ("en:flour", "person")


async def test_the_rest_edit_of_a_name_matches_it_again_and_tells_the_recipes(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    told: list[tuple[str, ...]] = []

    async def follow(_actor: Any, _household: str, ids: Any) -> None:
        told.append(tuple(ids))

    monkeypatch.setattr(recipe_follow, "_follow", follow)

    res = await call(
        events_db, OWNER_ID, "PATCH", f"/api/v1/foods/foods/{eggs.id}", {"name": "Oats"}
    )

    assert res.status_code == 200, res.text
    assert _name_and_pick(events_db, eggs.id) == ("Oats", "en:oat", "name", "0002")
    assert res.json()["calories"] == 370
    assert any(eggs.id in ids for ids in told)


async def test_the_upsert_food_tool_renames_a_food_and_matches_the_new_name(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    told: list[tuple[str, ...]] = []

    async def follow(_actor: Any, _household: str, ids: Any) -> None:
        told.append(tuple(ids))

    monkeypatch.setattr(recipe_follow, "_follow", follow)

    made = await call_tool(ME, "upsert_food", {"food_id": eggs.id, "name": "Oats"})

    assert made.get("isError") is not True, text(made)
    assert made["structuredContent"]["calories"] == 370
    assert _name_and_pick(events_db, eggs.id) == ("Oats", "en:oat", "name", "0002")
    assert any(eggs.id in ids for ids in told)


async def test_a_rename_that_lets_go_of_the_pick_answers_with_the_food_as_it_stands(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    assert eggs.fallback_off_code == "0001"

    saved = await _renamed_by_patch(eggs.id, "Quinoa")

    assert (saved.concept, saved.concept_source) == (None, None)
    assert (saved.fallback_off_code, saved.fallback_off) == (None, None)
    assert _name_and_pick(events_db, eggs.id) == ("Quinoa", None, None, None)


async def test_the_upsert_food_tool_answers_a_rename_to_no_ingredient_without_the_old_numbers(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    held = await call_tool(ME, "get_food", {"food_id": eggs.id})
    assert held["structuredContent"]["calories"] == 410

    made = await call_tool(ME, "upsert_food", {"food_id": eggs.id, "name": "Quinoa"})

    assert made.get("isError") is not True, text(made)
    assert made["structuredContent"]["calories"] is None
    assert made["structuredContent"]["nutrition_source"] is None
    assert _name_and_pick(events_db, eggs.id) == ("Quinoa", None, None, None)


async def test_a_merge_and_a_bulk_archive_leave_every_name_and_ingredient_as_they_are(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    keep = await _plain_food("Eggs")
    drop = await _plain_food("Hen eggs")
    other = await _plain_food("Oats")
    before = {f.id: _name_and_pick(events_db, f.id) for f in (keep, drop, other)}

    await _foods(lambda s: service.merge_foods(s, HH, keep.id, drop.id))
    await _foods(lambda s: service.archive_saved_foods(s, HH, [other.id]))

    after = {f.id: _name_and_pick(events_db, f.id) for f in (keep, drop, other)}
    assert after == before


# ---- a product taken out of its food is no match for any name


def _product_concept(real: RealDb, food_id: str) -> tuple[Any, ...]:
    return real.rows(
        "select concept, concept_source, generic_food_id::text "
        "from public.foods where id = %s",
        (food_id,),
    )[0]


async def _take_out_by_link(plain: service.Food, product: service.Food) -> Any:
    return await _foods(lambda s: service.link_product(s, HH, product.id, None))


async def _take_out_by_remove_usual(plain: service.Food, product: service.Food) -> Any:
    return await _foods(lambda s: service.remove_usual(s, HH, plain.id))


async def _take_out_by_archiving_the_plain_food(
    plain: service.Food, product: service.Food
) -> Any:
    return await _foods(
        lambda s: service.update_food(s, HH, plain.id, service.FoodPatch(archived=True))
    )


async def _take_out_by_the_bulk_archive(
    plain: service.Food, product: service.Food
) -> Any:
    return await _foods(lambda s: service.archive_saved_foods(s, HH, [plain.id]))


_TAKINGS_OUT = {
    "link_product": _take_out_by_link,
    "remove_usual": _take_out_by_remove_usual,
    "archiving the plain food": _take_out_by_archiving_the_plain_food,
    "the bulk archive": _take_out_by_the_bulk_archive,
}


@pytest.mark.parametrize("way", list(_TAKINGS_OUT))
async def test_a_product_taken_out_of_its_food_has_no_ingredient_and_it_is_a_persons_none(
    events_db: RealDb, way: str
) -> None:
    _person_world(events_db)
    plain = await _plain_food("Oat drink")
    product = await _event_product(plain, "Eggs bar")
    assert _product_concept(events_db, product.id) == (None, None, plain.id)

    await _TAKINGS_OUT[way](plain, product)

    assert _product_concept(events_db, product.id) == (None, "person", None)
    # So a rename to a name the taxonomy knows does not match it again.
    await _renamed_by_patch(product.id, "Eggs")
    assert _product_concept(events_db, product.id) == (None, "person", None)


async def test_a_plain_food_filed_under_another_loses_its_ingredient_and_its_source(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    other = await _plain_food("Oat drink")
    assert _product_concept(events_db, eggs.id)[:2] == ("en:egg", "name")

    await _foods(lambda s: service.link_product(s, HH, eggs.id, other.id))

    assert _product_concept(events_db, eggs.id) == (None, None, other.id)


# ---- an edit of what the match by name reads works the automatic ingredient out again


async def _rebranded_by_service(real: RealDb, food_id: str, brand: str | None) -> None:
    await _foods(
        lambda s: service.update_food(s, HH, food_id, service.FoodPatch(brand=brand))
    )


async def _rebranded_by_rest(real: RealDb, food_id: str, brand: str | None) -> None:
    res = await call(
        real, OWNER_ID, "PATCH", f"/api/v1/foods/foods/{food_id}", {"brand": brand}
    )
    assert res.status_code == 200, res.text


async def _rebranded_by_the_tool(real: RealDb, food_id: str, brand: str | None) -> None:
    made = await call_tool(
        ME, "upsert_food", {"food_id": food_id, "brand": brand or ""}
    )
    assert made.get("isError") is not True, text(made)


_REBRANDERS = {
    "service": _rebranded_by_service,
    "rest": _rebranded_by_rest,
    "tool": _rebranded_by_the_tool,
}


def _told_foods(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    told: list[tuple[str, ...]] = []

    async def follow(_actor: Any, _household: str, ids: Any) -> None:
        told.append(tuple(ids))

    monkeypatch.setattr(recipe_follow, "_follow", follow)
    return told


@pytest.mark.parametrize("way", list(_REBRANDERS))
async def test_a_brand_given_to_a_food_takes_the_ingredient_its_name_gave_it_and_the_pick(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    assert _name_and_pick(events_db, eggs.id) == ("Eggs", "en:egg", "name", "0001")
    told = _told_foods(monkeypatch)

    await _REBRANDERS[way](events_db, eggs.id, "Kirkland")

    assert _name_and_pick(events_db, eggs.id) == ("Eggs", None, None, None)
    # One particular product is no plain food: a plain "Eggs" made next to it is the
    # one that has the ingredient, so nothing joins the two.
    plain = await _plain_food("Eggs")
    assert _name_and_pick(events_db, plain.id)[1:3] == ("en:egg", "name")
    # What the recipes read of it moved, and they are told (the service tells none).
    assert (way == "service") or any(eggs.id in ids for ids in told)


@pytest.mark.parametrize("way", list(_REBRANDERS))
async def test_a_brand_taken_away_gives_the_food_the_ingredient_its_name_matches(
    events_db: RealDb, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs", brand="Kirkland")
    assert _name_and_pick(events_db, eggs.id) == ("Eggs", None, None, None)
    told = _told_foods(monkeypatch)

    await _REBRANDERS[way](events_db, eggs.id, None)

    assert _name_and_pick(events_db, eggs.id) == ("Eggs", "en:egg", "name", "0001")
    effective = await _foods(lambda s: service.effective_foods_by_ids(s, HH, [eggs.id]))
    assert effective[eggs.id].food.calories == 410
    assert (way == "service") or any(eggs.id in ids for ids in told)


@pytest.mark.parametrize("way", list(_REBRANDERS))
async def test_a_brand_edit_never_touches_an_ingredient_a_person_chose(
    events_db: RealDb, way: str
) -> None:
    _person_world(events_db)
    porridge = await _plain_food("Porridge")
    await _set_concept(porridge.id, "en:oat")
    # The food holds the second row of its ingredient by name: an edit that lets go of
    # its pick and chooses again would swap it for the first.
    events_db.execute(
        "insert into public.off_products (code, product, last_modified_t, concept) "
        "values ('0003', %s::jsonb, 1, 'en:oat')",
        (json.dumps(_oat_doc()),),
    )
    events_db.execute(
        "update public.foods set fallback_off_code = '0003', fallback_off = %s::jsonb "
        "where id = %s",
        (json.dumps(_oat_doc()), porridge.id),
    )
    chosen = _name_and_pick(events_db, porridge.id)
    assert chosen[1:] == ("en:oat", "person", "0003")

    await _REBRANDERS[way](events_db, porridge.id, "Quaker")
    assert _name_and_pick(events_db, porridge.id)[1:] == chosen[1:]
    await _REBRANDERS[way](events_db, porridge.id, None)
    assert _name_and_pick(events_db, porridge.id)[1:] == chosen[1:]


async def test_a_brand_that_leaves_a_food_no_numbers_is_refused_with_strict_macros(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    set_strict_macros(events_db, True)
    before = _name_and_pick(events_db, eggs.id)

    with pytest.raises(ApiError) as refused:
        await _rebranded_by_service(events_db, eggs.id, "Kirkland")

    assert refused.value.code == Code.last_numbers
    assert _name_and_pick(events_db, eggs.id) == before
    assert (
        events_db.scalar("select brand from public.foods where id = %s", (eggs.id,))
        is None
    )


async def _typed_by_update(real: RealDb, food_id: str) -> None:
    await _foods(
        lambda s: service.update_food(s, HH, food_id, service.FoodPatch(**EVENT_MACROS))
    )


async def _typed_by_hand(real: RealDb, food_id: str) -> None:
    entry = service.ByHand(
        name="Eggs",
        basis="per_100g",
        serving_amount=None,
        serving_unit=None,
        calories=EVENT_MACROS["calories"],
        protein_g=EVENT_MACROS["protein_g"],
        carbs_g=EVENT_MACROS["carbs_g"],
        fat_g=EVENT_MACROS["fat_g"],
        barcode=None,
        purchase=None,
        created_by=None,
    )
    await _foods(lambda s: service.add_usual_by_hand(s, HH, entry, None))


async def _typed_with_the_log(real: RealDb, food_id: str) -> None:
    async with run(ME) as tx:
        store = FoodsStore(tx)
        food = await service.find_food_by_id(store, HH, food_id)
        await service.require_numbers(
            store,
            HH,
            food,
            service.MacroInput(
                basis="per_100g",
                calories=EVENT_MACROS["calories"],
                protein_g=EVENT_MACROS["protein_g"],
                carbs_g=EVENT_MACROS["carbs_g"],
                fat_g=EVENT_MACROS["fat_g"],
            ),
        )


_TYPERS = {
    "update": _typed_by_update,
    "by hand": _typed_by_hand,
    "log macros": _typed_with_the_log,
}


@pytest.mark.parametrize("way", list(_TYPERS))
async def test_numbers_typed_on_a_quick_log_end_its_mark_and_match_its_name(
    events_db: RealDb, way: str
) -> None:
    _person_world(events_db)
    # A quick log keeps one number per serving: typing the four fills in what is missing.
    quick = await _plain_food("Eggs", quick_logged=True, calories=400)
    assert _name_and_pick(events_db, quick.id) == ("Eggs", None, None, None)

    await _TYPERS[way](events_db, quick.id)

    assert (
        events_db.scalar(
            "select quick_logged from public.foods where id = %s", (quick.id,)
        )
        is False
    )
    # A food of its own numbers reads none from its ingredient: no pick.
    assert _name_and_pick(events_db, quick.id) == ("Eggs", "en:egg", "name", None)


async def _merged_whole(store: FoodsStore, keep_id: str, drop_id: str) -> service.Food:
    return await service.merge_foods(store, HH, keep_id, drop_id)


async def _merged_as_a_pair(
    store: FoodsStore, keep_id: str, drop_id: str
) -> service.Food:
    return await service.merge_food_pair(
        store, HH, keep_id, drop_id, {"calories": drop_id}
    )


_MERGES = {"merge": _merged_whole, "pair merge": _merged_as_a_pair}


@pytest.mark.parametrize("way", list(_MERGES))
async def test_a_merge_that_ends_the_kept_quick_logs_mark_matches_its_name(
    events_db: RealDb, way: str
) -> None:
    _person_world(events_db)
    quick = await _plain_food("Eggs", quick_logged=True, calories=250)
    typed = await _plain_food("Hen eggs", **EVENT_MACROS)
    assert _name_and_pick(events_db, quick.id)[1:] == (None, None, None)

    await _foods(lambda s: _MERGES[way](s, quick.id, typed.id))

    assert (
        events_db.scalar(
            "select quick_logged from public.foods where id = %s", (quick.id,)
        )
        is False
    )
    assert _name_and_pick(events_db, quick.id)[1:3] == ("en:egg", "name")


# ---- an event that takes away what a food read gives it the row of its ingredient

_NO_MACROS = {k: None for k in EVENT_MACROS}


async def _food_with_an_ingredient_and_a_product() -> tuple[service.Food, service.Food]:
    """The plain food Eggs, which reads the row of its ingredient, and a product of it
    with all four macros, which it reads once it is filed."""
    eggs = await _plain_food("Eggs")
    product = await _event_product(eggs, "Brand eggs")
    await _foods(lambda s: service.refresh_for_event(s, HH, [eggs.id]))
    return eggs, product


async def _loss_by_clearing_typed_numbers(real: RealDb) -> service.Food:
    eggs = await _plain_food("Eggs")
    await _foods(
        lambda s: service.update_food(s, HH, eggs.id, FoodPatch(**EVENT_MACROS))
    )
    assert _name_and_pick(real, eggs.id)[3] is None
    await _foods(lambda s: service.update_food(s, HH, eggs.id, FoodPatch(**_NO_MACROS)))
    return eggs


async def _loss_by_unfiling_the_product(real: RealDb) -> service.Food:
    eggs, product = await _food_with_an_ingredient_and_a_product()
    assert _pick(real, eggs) == product.id
    await _foods(lambda s: service.link_product(s, HH, product.id, None))
    return eggs


async def _loss_by_removing_the_product(real: RealDb) -> service.Food:
    eggs, product = await _food_with_an_ingredient_and_a_product()
    await _foods(lambda s: service.remove_product(s, HH, eggs.id, product.id))
    return eggs


async def _loss_by_archiving_the_product(real: RealDb) -> service.Food:
    eggs, product = await _food_with_an_ingredient_and_a_product()
    await _foods(
        lambda s: service.update_food(s, HH, product.id, FoodPatch(archived=True))
    )
    return eggs


async def _loss_by_a_product_short_of_a_macro(real: RealDb) -> service.Food:
    eggs, product = await _food_with_an_ingredient_and_a_product()
    await _foods(
        lambda s: service.update_food(s, HH, product.id, FoodPatch(fat_g=None))
    )
    return eggs


async def _loss_by_the_remove_usual_tool(real: RealDb) -> service.Food:
    eggs, product = await _food_with_an_ingredient_and_a_product()
    await _foods(lambda s: service.set_usual_product(s, HH, eggs.id, product.id))
    await _remove_the_usual(real, eggs)
    return eggs


_LOSSES = {
    "typed numbers cleared": _loss_by_clearing_typed_numbers,
    "product unfiled": _loss_by_unfiling_the_product,
    "product removed": _loss_by_removing_the_product,
    "product archived": _loss_by_archiving_the_product,
    "product short of a macro": _loss_by_a_product_short_of_a_macro,
    "usual removed by the tool": _loss_by_the_remove_usual_tool,
}


@pytest.mark.parametrize("loss", list(_LOSSES))
async def test_a_food_with_an_ingredient_that_loses_what_it_read_reads_the_ingredients_row(
    events_db: RealDb, loss: str
) -> None:
    _person_world(events_db)

    eggs = await _LOSSES[loss](events_db)

    assert _name_and_pick(events_db, eggs.id)[1:] == ("en:egg", "name", "0001")
    assert _event_stored(events_db, eggs)[0] is None
    read = (await _foods(lambda s: service.effective_foods_by_ids(s, HH, [eggs.id])))[
        eggs.id
    ]
    assert (read.source, read.food.calories) == ("fallback", 410)


@pytest.mark.parametrize("loss", list(_LOSSES))
async def test_before_the_first_match_has_finished_no_event_searches_the_copy(
    events_db: RealDb, loss: str
) -> None:
    """The copy may be half filled until then, and a pick stored is kept: the sync's
    first match chooses it."""
    _person_world(events_db)
    _assigned(events_db, False)

    eggs = await _LOSSES[loss](events_db)

    assert _name_and_pick(events_db, eggs.id)[3] is None


@pytest.mark.parametrize("why", [None, *_COPY_NOT_WHOLE])
async def test_an_event_searches_the_copy_only_while_it_is_whole_now(
    events_db: RealDb, why: str | None
) -> None:
    """A first match that finished once is not enough: a rewrite or a change of region
    fills the copy again, and a search of a half-filled copy keeps the only row there."""
    _person_world(events_db)
    if why is not None:
        events_db.execute(_COPY_NOT_WHOLE[why])

    eggs = await _plain_food("Eggs")

    assert await service.off_concepts_assigned() is (why is None)
    assert _name_and_pick(events_db, eggs.id)[1:] == (
        "en:egg",
        "name",
        "0001" if why is None else None,
    )


@pytest.mark.parametrize(
    "loss",
    [
        # Clearing typed numbers is the route test below; a product short of a macro
        # is refused by the product's own rule, whatever its plain food reads.
        loss
        for loss in _LOSSES
        if loss not in ("typed numbers cleared", "product short of a macro")
    ],
)
async def test_with_strict_macros_an_event_that_leaves_the_ingredients_numbers_is_no_loss(
    events_db: RealDb, loss: str
) -> None:
    _person_world(events_db)
    set_strict_macros(events_db, True)

    eggs = await _LOSSES[loss](events_db)

    assert _name_and_pick(events_db, eggs.id)[3] == "0001"


async def test_with_strict_macros_clearing_the_typed_numbers_of_a_food_with_an_ingredient_is_allowed(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    eggs = await _plain_food("Eggs", **EVENT_MACROS)
    set_strict_macros(events_db, True)

    cleared = await call(
        events_db,
        OWNER_ID,
        "PATCH",
        f"/api/v1/foods/foods/{eggs.id}",
        _NO_MACROS,
    )

    assert cleared.status_code == 200, cleared.text
    assert _name_and_pick(events_db, eggs.id)[1:] == ("en:egg", "name", "0001")
    assert cleared.json()["calories"] == 410


async def test_with_strict_macros_clearing_numbers_the_ingredient_cannot_replace_is_refused(
    events_db: RealDb,
) -> None:
    _person_world(events_db)
    # An ingredient of the taxonomy with no row in the copy to read.
    quinoa = await _plain_food("Quinoa", **EVENT_MACROS)
    await _set_concept(quinoa.id, "en:flour")
    set_strict_macros(events_db, True)

    refused = await call(
        events_db,
        OWNER_ID,
        "PATCH",
        f"/api/v1/foods/foods/{quinoa.id}",
        _NO_MACROS,
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "last_numbers"


async def test_clearing_a_usual_answers_with_the_pick_its_own_refresh_chose(
    events_db: RealDb,
) -> None:
    """The refresh the write makes may move the pick the food reads once its usual is
    gone: the answer shows it, not the pick the row held before."""
    _person_world(events_db)
    eggs = await _plain_food("Eggs")
    product = await _event_product(eggs, "Brand eggs")
    await _foods(lambda s: service.set_usual_product(s, HH, eggs.id, product.id, None))
    events_db.execute(
        "update public.foods set fallback_product_id = null where id = %s", (eggs.id,)
    )

    cleared = await call(
        events_db,
        OWNER_ID,
        "PUT",
        f"/api/v1/foods/foods/{eggs.id}/usual-product",
        {"product_id": None},
    )

    assert cleared.status_code == 200, cleared.text
    assert _pick(events_db, eggs) == product.id
    assert cleared.json()["calories"] == 400


# ---- a random walk over the events: each leaves every food reading what a fresh refresh
#      would choose

_WALK_ENTRIES: dict[str, tuple[str | None, Any]] = {
    "en:egg": ("Egg", ()),
    "en:oat": ("Oat", ()),
    "en:flour": ("Flour", ()),
    "en:quinoa": ("Quinoa", ()),
}
_WALK_NAMES = ["Eggs", "Egg", "Oats", "Oat", "Flour", "Quinoa", "Mystery", "Porridge"]
_WALK_EVENTS = [
    "add",
    "add",
    "rename",
    "set",
    "clear",
    "type",
    "untype",
    "usual",
    "unusual",
    "file",
    "unfile",
    "archive",
    "unarchive",
    "merge",
    "pass",
    "reload",
]
_WALK_TYPED = FoodPatch(calories=200.0, protein_g=10.0, carbs_g=20.0, fat_g=5.0)
_WALK_UNTYPED = FoodPatch(calories=None, protein_g=None, carbs_g=None, fat_g=None)


@dataclass
class _WalkRow:
    id: str
    name: str
    kind: str
    generic: str | None
    archived: bool
    concept: str | None
    concept_source: str | None
    pick_product: str | None
    pick_off: str | None
    usual: str | None

    @property
    def live(self) -> bool:
        return not self.archived

    @property
    def plain(self) -> bool:
        return self.kind == "food" and self.generic is None and self.live


def _walk_rows(real: RealDb) -> list[_WalkRow]:
    return [
        _WalkRow(r[0], r[1], r[2], r[3], r[4] is not None, r[5], r[6], r[7], r[8], r[9])
        for r in real.rows(
            "select id::text, name, kind, generic_food_id::text, archived_at::text, "
            "concept, concept_source, fallback_product_id::text, fallback_off_code, "
            "usual_product_id::text from public.foods where household_id = %s "
            "order by id",
            (HH,),
        )
    ]


async def _walk_reading(ids: list[str]) -> dict[str, tuple[Any, ...]]:
    async with run(SystemActor()) as tx:
        found = await service.effective_foods_by_ids(service.store_of(tx), HH, ids)
    return {
        i: (e.source, e.food.calories, e.food.protein_g, e.food.carbs_g, e.food.fat_g)
        for i, e in found.items()
    }


async def _walk_event(
    real: RealDb,
    rng: random.Random,
    step: int,
    entries: dict[str, tuple[str | None, Any]],
    person: dict[str, str | None],
) -> str:
    """One random event, made the way its adapter makes it: a merge is followed, once
    committed, by the fallbacks chosen again of the foods it touched. Returns what it
    did."""
    rows = _walk_rows(real)
    live = [r for r in rows if r.live]
    plains = [r for r in rows if r.plain]
    taken = {r.name.lower() for r in live}
    event = rng.choice(_WALK_EVENTS)
    if event == "add":
        name = rng.choice(_WALK_NAMES)
        if name.lower() in taken:
            return "add skipped"
        await _plain_food(name)
        return f"add {name}"
    if event == "rename" and live:
        r = rng.choice(live)
        name = rng.choice(_WALK_NAMES)
        if name.lower() in taken:
            return "rename skipped"
        await _foods(lambda s: service.update_food(s, HH, r.id, FoodPatch(name=name)))
        return f"rename {r.name} -> {name}"
    if event in ("set", "clear") and plains:
        r = rng.choice(plains)
        concept = rng.choice([*entries, None]) if event == "set" else None
        await _set_concept(r.id, concept)
        person[r.id] = concept
        return f"{event} {r.name} {concept}"
    if event in ("type", "untype") and plains:
        r = rng.choice(plains)
        patch = _WALK_TYPED if event == "type" else _WALK_UNTYPED
        await _foods(lambda s: service.update_food(s, HH, r.id, patch))
        return f"{event} {r.name}"
    if event == "usual" and plains:
        r = rng.choice(plains)
        plain = await _foods(lambda s: service.get_food(s, HH, r.id))
        assert plain is not None
        product = await _event_product(plain, f"Brand {r.name} {step}")
        await _foods(lambda s: service.set_usual_product(s, HH, r.id, product.id, None))
        return f"usual {r.name}"
    if event == "unusual":
        usuals = [r for r in plains if r.usual]
        if usuals:
            r = rng.choice(usuals)
            await _foods(lambda s: service.set_usual_product(s, HH, r.id, None, None))
            return f"unusual {r.name}"
    if event == "file" and len(plains) >= 2:
        a, b = rng.sample(plains, 2)
        await _foods(lambda s: service.link_product(s, HH, a.id, b.id))
        person.pop(a.id, None)
        return f"file {a.name} under {b.name}"
    if event == "unfile":
        products = [r for r in live if r.generic]
        if products:
            r = rng.choice(products)
            await _foods(lambda s: service.link_product(s, HH, r.id, None))
            person[r.id] = None
            return f"unfile {r.name}"
    if event == "archive" and live:
        r = rng.choice(live)
        await _foods(
            lambda s: service.update_food(s, HH, r.id, FoodPatch(archived=True))
        )
        return f"archive {r.name}"
    if event == "unarchive":
        gone = [r for r in rows if r.archived and r.name.lower() not in taken]
        if gone:
            r = rng.choice(gone)
            await _foods(
                lambda s: service.update_food(s, HH, r.id, FoodPatch(archived=False))
            )
            return f"unarchive {r.name}"
    if event == "merge" and len(plains) >= 2:
        a, b = rng.sample(plains, 2)
        await _foods(lambda s: service.merge_foods(s, HH, a.id, b.id))
        await recipe_follow.after_food_write(
            SystemActor(), HH, [a.id, b.id], refresh_fallbacks=True
        )
        person.pop(b.id, None)
        return f"merge {b.name} into {a.name}"
    if event == "pass":
        await off_sync.assign_concepts_and_fallbacks_all()
        return "sync pass"
    if event == "reload":
        if "en:quinoa" in entries and rng.random() < 0.5:
            entries.pop("en:quinoa")
        else:
            entries["en:quinoa"] = ("Quinoa", ())
            entries["en:rice"] = ("Rice", ())
        _seed_ingredients(real, entries)
        await off_sync.assign_concepts_and_fallbacks_all()
        return f"reload {sorted(entries)}"
    return f"{event} skipped"


@pytest.mark.parametrize("seed", [0, 1, 2, 3, 4, 5])
async def test_after_any_run_of_events_every_food_reads_what_a_fresh_refresh_chooses(
    events_db: RealDb, seed: int
) -> None:
    rng = random.Random(seed)  # noqa: S311 - a repeatable walk, not a secret
    entries = dict(_WALK_ENTRIES)
    _seed_ingredients(events_db, entries)
    _copy(
        events_db,
        [("0001", _off_doc("Large eggs"), "en:egg"), ("0002", _oat_doc(), "en:oat")],
    )
    _assigned(events_db)
    events_db.execute(
        "update public.off_sync_state set kept_version = %s", (off_sync.KEPT_VERSION,)
    )
    person: dict[str, str | None] = {}
    done: list[str] = []

    for step in range(40):
        try:
            done.append(await _walk_event(events_db, rng, step, entries, person))
        except (ApiError, service.FoodsInputError) as refused:
            done.append(f"refused: {refused}")
        except db.DatabaseError as failed:
            if not service.is_name_taken(failed):
                raise
            done.append("name taken")
        plains = [r for r in _walk_rows(events_db) if r.plain]
        for r in plains:
            if r.id in person:
                assert (r.concept, r.concept_source) == (person[r.id], "person"), done
        ids = [r.id for r in plains]
        if not ids:
            continue
        stored = {r.id: (r.pick_product, r.pick_off) for r in plains}
        reading = await _walk_reading(ids)
        await service.refresh_after_commit(SystemActor(), HH, ids, search_off=True)
        after = {r.id: (r.pick_product, r.pick_off) for r in _walk_rows(events_db)}
        assert await _walk_reading(ids) == reading, done[-6:]
        assert {i: after[i] for i in ids} == stored, done[-6:]


# ---- what a quick log reads under a usual product, and when the usual goes


def _burrito_with_a_usual(**usual: Any) -> tuple[Food, Food]:
    """A quick-logged burrito (850 kcal, one serving; a weight of 340 g typed on it) and a
    product filed under it, which is its usual, with the numbers ``usual`` gives."""
    burrito = new_food(
        HH,
        "food",
        "Burrito",
        calories=850,
        protein_g=30,
        carbs_g=90,
        fat_g=35,
        nutrition_source="manual",
        quick_logged=True,
        grams_per_each=340,
    )
    product = new_food(
        HH, "food", "Corner shop burrito", generic_food_id=burrito.id, **usual
    )
    burrito.usual_product_id = product.id
    return burrito, product


@pytest.mark.parametrize(
    ("usual", "numbers_from", "per_serving", "weight_read"),
    [
        pytest.param(
            {
                "calories": 200,
                "protein_g": 9,
                "carbs_g": 30,
                "fat_g": 5,
                "grams_per_each": 50,
            },
            "usual",
            False,
            50,
            id="a usual with all four macros: its weights apply",
        ),
        pytest.param(
            {"calories": 200, "grams_per_each": 50},
            "usual",
            False,
            50,
            id="a usual with only some nutrients: its numbers are the ones in use",
        ),
        pytest.param(
            {"grams_per_each": 50},
            "custom",
            True,
            50,
            id="a usual with no nutrients: the burrito's own numbers stay in use",
        ),
        pytest.param(
            {},
            "custom",
            True,
            340,
            id="a usual with nothing at all: the burrito's own numbers",
        ),
    ],
)
def test_a_quick_log_under_a_usual_is_per_serving_only_while_its_own_numbers_are_in_use(
    usual: dict[str, Any], numbers_from: str, per_serving: bool, weight_read: float
) -> None:
    burrito, product = _burrito_with_a_usual(**usual)
    read = service.effective_food(burrito, {burrito.id: burrito, product.id: product})
    assert read.source == numbers_from
    assert read.food.quick_logged is per_serving
    assert read.food.grams_per_each == weight_read
    # The row itself keeps its mark, whatever it is read by.
    assert burrito.quick_logged is True


def test_when_the_usual_goes_a_quick_log_is_per_serving_again() -> None:
    burrito, product = _burrito_with_a_usual(
        calories=200, protein_g=9, carbs_g=30, fat_g=5, grams_per_each=50
    )
    catalog = {burrito.id: burrito, product.id: product}
    assert service.effective_food(burrito, catalog).food.quick_logged is False
    for gone in (
        {burrito.id: burrito},
        {
            burrito.id: burrito,
            product.id: replace(product, archived_at="2026-12-01T00:00:00Z"),
        },
    ):
        again = service.effective_food(burrito, gone)
        assert (again.source, again.food.quick_logged) == ("custom", True)
        assert again.food.calories == 850


async def test_foods_read_with_the_mark_in_use_keep_their_own_weights(
    bare: RealDb,
) -> None:
    eggs = await _plain_food("Eggs", calories=143)
    burrito = await _plain_food(
        "Burrito",
        calories=850,
        protein_g=30,
        carbs_g=90,
        fat_g=35,
        nutrition_source="manual",
        quick_logged=True,
        grams_per_each=340,
    )

    async def read(*ids: str) -> tuple[dict[str, tuple[bool, float | None]], int]:
        async def ask(store: FoodsStore) -> tuple[dict[str, service.Food], int]:
            with recorded_statements() as seen:
                found = await service.foods_by_ids_in_use(store, HH, ids)
            return found, len(seen)

        found, statements = await _foods(ask)
        return (
            {k: (f.quick_logged, f.grams_per_each) for k, f in found.items()},
            statements,
        )

    # An unmarked food costs the one read it always did.
    assert await read(eggs.id) == ({eggs.id: (False, None)}, 1)
    marks, _ = await read(eggs.id, burrito.id)
    assert marks == {eggs.id: (False, None), burrito.id: (True, 340)}
    usual = "00000000-0000-4000-8000-0f0000000e02"
    bare.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "generic_food_id, calories, protein_g, carbs_g, fat_g, nutrition_source, "
        "grams_per_each) values (%s, %s, 'food', 'Deli burrito', 'deli burrito', %s, "
        "200, 8, 20, 9, 'manual', 50)",
        (usual, HH, burrito.id),
    )
    bare.execute(
        "update public.foods set usual_product_id = %s where id = %s",
        (usual, burrito.id),
    )
    marks, statements = await read(burrito.id)
    assert (marks, statements) == ({burrito.id: (False, 340)}, 2)


async def test_the_mark_in_use_is_read_from_the_catalog_only_for_a_marked_food(
    bare: RealDb,
) -> None:
    eggs = await _plain_food("Eggs", calories=143)
    burrito = await _plain_food(
        "Burrito",
        calories=850,
        protein_g=30,
        carbs_g=90,
        fat_g=35,
        nutrition_source="manual",
        quick_logged=True,
    )

    async def asked(food: service.Food) -> tuple[bool, int]:
        async def ask(store: FoodsStore) -> tuple[bool, int]:
            with recorded_statements() as seen:
                answer = await service.per_serving_in_use(store, HH, food)
            return answer, len(seen)

        return await _foods(ask)

    # An unmarked food is never per serving and costs no read to say so.
    assert await asked(eggs) == (False, 0)
    answer, reads = await asked(burrito)
    assert (answer, reads > 0) == (True, True)
    bare.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "generic_food_id, calories, protein_g, carbs_g, fat_g, nutrition_source) "
        "values ('00000000-0000-4000-8000-0f0000000e01', %s, 'food', 'Deli burrito', "
        "'deli burrito', %s, 200, 8, 20, 9, 'manual')",
        (HH, burrito.id),
    )
    bare.execute(
        "update public.foods set usual_product_id = "
        "'00000000-0000-4000-8000-0f0000000e01' where id = %s",
        (burrito.id,),
    )
    # The row's mark stands under a usual with numbers; they are not its own in use.
    marked = await _get(burrito.id)
    assert marked.quick_logged is True
    assert (await asked(marked))[0] is False
    bare.execute(
        "update public.foods set archived_at = now() "
        "where id = '00000000-0000-4000-8000-0f0000000e01'"
    )
    assert (await asked(marked))[0] is True


# ============================================================================
# What a recipe import's line stands on (``resolve_import_foods``)
#
# The food a recipe import's line stands on (``resolve_import_foods``).
#
# A line with no food named by the caller has three outcomes, decided before any food
# is written:
#
# - a household food its name stands for is used, whatever numbers it has;
# - else, when the name has an ingredient and the copy of Open Food Facts gives a
#   product for it, a new plain food that reads that product, measured line or not;
# - else a measured line makes no food (the caller keeps it as an unresolved line), and
#   a line with no amount makes a plain food as it always did.
#
# The copy is read only while it is whole; every test runs the rules against Postgres.
# ============================================================================


PERSON = UserActor(OWNER_ID, HOUSEHOLD_ID)

BASIL_ROWS = [
    ("0000000000101", "Basil"),
    ("0000000000102", "Basil, fresh herbs"),
    ("0000000000103", "Dried basil flakes"),
]
EGG_ROWS = [
    ("0000000000201", "Eggs"),
    ("0000000000202", "Large eggs"),
    ("0000000000203", "Free range eggs"),
]
# The row a food named "Basil" reads: the one named for it (energy 400 is the row first
# in the list, the others' are a little above).
BASIL_CODE = "0000000000101"
BASIL_NUMBERS = (400, 10, 20, 5)


@pytest.fixture
def import_world(real_db: RealDb) -> RealDb:
    """A household, and a whole copy that has rows for basil and eggs only."""
    seed_household(real_db)
    seed_import_copy(real_db, {"en:basil": BASIL_ROWS, "en:egg": EGG_ROWS})
    return real_db


async def _imp_resolve(
    wanted: list[service.ImportWant], made: service.ImportMade | None = None
) -> list[Food | None]:
    async with run(PERSON) as tx:
        return await service.resolve_import_foods(
            FoodsStore(tx), HOUSEHOLD_ID, wanted, made or service.ImportMade()
        )


async def _imp_household_food(name: str, **fields: Any) -> Food:
    async with run(PERSON) as tx:
        return await service.insert_food(
            FoodsStore(tx), new_food(HOUSEHOLD_ID, "food", name, **fields)
        )


def _imp_foods(real: RealDb) -> list[tuple[str, str | None]]:
    """Every live food as ``(name, fallback_off_code)``, by name."""
    return [
        (str(name), None if code is None else str(code))
        for name, code in real.rows(
            "select name, fallback_off_code from public.foods order by name"
        )
    ]


# ---- the three outcomes


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({}, id="no numbers"),
        pytest.param({"calories": 90}, id="one macro"),
        pytest.param(
            {
                "calories": 90,
                "protein_g": 1,
                "carbs_g": 2,
                "fat_g": 3,
                "nutrition_source": "manual",
            },
            id="all four",
        ),
    ],
)
async def test_a_line_a_household_food_answers_uses_that_food_whatever_numbers_it_has(
    import_world: RealDb, monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    mine = await _imp_household_food("Basil", **fields)
    searched: list[object] = []
    original = service.load_off_rows

    async def counting(*args: Any, **kwargs: Any) -> Any:
        searched.append(args)
        return await original(*args, **kwargs)

    monkeypatch.setattr(service, "load_off_rows", counting)

    for needs_numbers in (True, False):
        [found] = await _imp_resolve([service.ImportWant("basil", needs_numbers)])
        assert found is not None
        assert found.id == mine.id
    assert searched == []
    assert [name for name, _ in _imp_foods(import_world)] == ["Basil"]


async def test_a_household_food_found_by_a_narrowed_name_or_an_alias_is_used(
    import_world: RealDb,
) -> None:
    fresh = await _imp_household_food("Fresh basil")
    [by_narrowing] = await _imp_resolve(
        [service.ImportWant("fresh basil, chopped", True)]
    )
    assert by_narrowing is not None
    assert by_narrowing.id == fresh.id
    assert [name for name, _ in _imp_foods(import_world)] == ["Fresh basil"]


@pytest.mark.parametrize(
    ("kind", "message"),
    [("food", "Enter a food name."), ("supply", "Enter a supply name.")],
)
async def test_a_blank_name_stands_for_no_household_food_and_is_refused_by_kind(
    import_world: RealDb, kind: service.FoodKind, message: str
) -> None:
    async with run(PERSON) as tx:
        with pytest.raises(service.FoodsInputError) as refused:
            await service.household_food_for_import(
                FoodsStore(tx), HOUSEHOLD_ID, kind, "   "
            )
    assert refused.value.detail == message


async def test_a_name_with_an_ingredient_and_a_pick_makes_a_plain_food_that_reads_the_pick(
    import_world: RealDb,
) -> None:
    [measured, to_taste] = await _imp_resolve(
        [service.ImportWant("Basil", True), service.ImportWant("Eggs", False)]
    )
    assert measured is not None
    assert to_taste is not None
    assert _imp_foods(import_world) == [
        ("Basil", BASIL_CODE),
        ("Eggs", "0000000000201"),
    ]
    assert measured.kind == "food"
    assert measured.generic_food_id is None
    assert (measured.calories, measured.protein_g) == (None, None)
    effective = await _imp_effective(measured.id)
    assert effective.source == "fallback"
    assert (
        effective.food.calories,
        effective.food.protein_g,
        effective.food.carbs_g,
        effective.food.fat_g,
    ) == BASIL_NUMBERS


async def _imp_effective(food_id: str) -> service.EffectiveFood:
    async with run(PERSON) as tx:
        got = await service.effective_foods_by_ids(
            FoodsStore(tx), HOUSEHOLD_ID, [food_id]
        )
    return got[food_id]


async def test_a_measured_line_with_no_pick_makes_no_food_and_one_with_no_amount_makes_a_plain_one(
    import_world: RealDb,
) -> None:
    # "Quinoa" has no ingredient in the copy, "Oats" none either; neither has a row.
    found = await _imp_resolve(
        [
            service.ImportWant("Quinoa", True),
            service.ImportWant("Salt", False),
            service.ImportWant("Oats", True),
        ]
    )
    assert [f is None for f in found] == [True, False, True]
    assert _imp_foods(import_world) == [("Salt", None)]


async def test_an_ingredient_with_no_readable_row_gives_a_measured_line_no_food(
    import_world: RealDb,
) -> None:
    """The ingredient is in the taxonomy but the copy has too few rows of it to pick."""
    seed_import_copy(import_world, {"en:basil": BASIL_ROWS[:2]})
    [found] = await _imp_resolve([service.ImportWant("Basil", True)])
    assert found is None
    assert _imp_foods(import_world) == []


@pytest.mark.parametrize("break_it", COPY_NOT_WHOLE.values(), ids=COPY_NOT_WHOLE.keys())
async def test_no_unknown_measured_line_finds_a_food_while_the_copy_is_not_whole(
    import_world: RealDb, break_it: str
) -> None:
    import_world.execute(break_it)
    mine = await _imp_household_food("Eggs")
    found = await _imp_resolve(
        [
            service.ImportWant("Basil", True),
            service.ImportWant("Basil", False),
            service.ImportWant("Eggs", True),
        ]
    )
    # The household's food is still used; the unknown measured line is "not found";
    # the line with no amount makes the plain food it always made, with no pick.
    assert found[0] is None
    assert found[2] is not None
    assert found[2].id == mine.id
    assert found[1] is not None
    assert found[1].name == "Basil"
    assert _imp_foods(import_world) == [("Basil", None), ("Eggs", None)]


# ---- nothing half made


async def test_two_lines_of_one_new_name_make_one_food(import_world: RealDb) -> None:
    found = await _imp_resolve(
        [
            service.ImportWant("Basil", True),
            service.ImportWant("basil", False),
            service.ImportWant("BASIL", True),
        ]
    )
    assert all(f is not None for f in found)
    assert len({f.id for f in found if f is not None}) == 1
    assert _imp_foods(import_world) == [("Basil", BASIL_CODE)]


@pytest.mark.parametrize("measured_first", [True, False])
async def test_a_measured_line_does_not_stand_on_a_food_the_import_made_for_a_line_with_no_amount(
    import_world: RealDb, measured_first: bool
) -> None:
    """ "Quinoa" and "quinoa, to taste": no product to read, so the line with no amount
    makes the plain food and the measured line stays unresolved, in either order, and
    the import's second look at the same lines answers the same."""
    wanted = [service.ImportWant("Quinoa", True), service.ImportWant("quinoa", False)]
    if not measured_first:
        wanted.reverse()
    made = service.ImportMade()
    first = await _imp_resolve(wanted, made)
    second = await _imp_resolve(wanted, made)
    for found in (first, second):
        assert [(f is None) for f in found] == [w.needs_numbers for w in wanted]
    assert _imp_foods(import_world) == [("quinoa", None)] or _imp_foods(
        import_world
    ) == [("Quinoa", None)]


async def test_a_food_another_write_made_first_is_a_household_food_a_measured_line_may_use(
    import_world: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "Quinoa, to taste" would make a plain food, but another write takes the name
    between the look and the write: that food is the household's, whatever numbers it
    has, so the measured "quinoa" after it stands on it (a food this import made with
    no product to read is not one a measured line stands on)."""
    insert = service.insert_food
    taken = {"by_another": False}

    async def lose_the_name(store: FoodsStore, food: Food, **fields: Any) -> Food:
        if food.name == "Quinoa" and not taken["by_another"]:
            taken["by_another"] = True
            import_world.execute(
                "insert into public.foods (id, household_id, kind, name, "
                "normalized_name) values (%s, %s, 'food', 'Quinoa', 'quinoa')",
                ("00000000-0000-4000-8000-0f0000000b01", HOUSEHOLD_ID),
            )
        return await insert(store, food, **fields)

    monkeypatch.setattr(service, "insert_food", lose_the_name)
    made = service.ImportMade()
    found = await _imp_resolve(
        [service.ImportWant("Quinoa", False), service.ImportWant("quinoa", True)], made
    )
    assert taken["by_another"]
    assert [f is not None for f in found] == [True, True]
    assert found[0] is not None
    assert found[1] is not None
    assert found[0].id == found[1].id
    assert made.bare == set()
    assert _imp_foods(import_world) == [("Quinoa", None)]


async def test_the_second_look_at_the_same_lines_searches_nothing_and_answers_the_same(
    import_world: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    searched: list[int] = []
    original = service.load_off_rows

    async def counting(*args: Any, **kwargs: Any) -> Any:
        searched.append(len(args[2]))
        return await original(*args, **kwargs)

    monkeypatch.setattr(service, "load_off_rows", counting)
    wanted = [
        service.ImportWant("Basil", True),
        service.ImportWant("Quinoa", True),
        service.ImportWant("Eggs", False),
    ]
    made = service.ImportMade()
    first = await _imp_resolve(wanted, made)
    second = await _imp_resolve(wanted, made)
    assert [f and f.id for f in first] == [f and f.id for f in second]
    # The first look searched the names that have an ingredient (basil and eggs) in one
    # statement; the second searched nothing.
    assert searched == [2]


async def test_every_search_comes_before_the_first_food_is_written(
    import_world: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    searched = service.load_off_rows
    inserted = service.insert_food

    async def searching(*args: Any, **kwargs: Any) -> Any:
        order.append("search")
        return await searched(*args, **kwargs)

    async def writing(*args: Any, **kwargs: Any) -> Any:
        order.append("write")
        return await inserted(*args, **kwargs)

    monkeypatch.setattr(service, "load_off_rows", searching)
    monkeypatch.setattr(service, "insert_food", writing)
    await _imp_resolve(
        [
            service.ImportWant("Basil", True),
            service.ImportWant("Eggs", True),
            service.ImportWant("Salt", False),
        ]
    )
    assert order == ["search", "write", "write", "write"]


async def test_an_import_that_fails_after_the_choice_leaves_no_food_and_no_fallback(
    import_world: RealDb,
) -> None:
    class LaterError(Exception): ...

    async def choose_then_fail() -> None:
        async with run(PERSON) as tx:
            found = await service.resolve_import_foods(
                FoodsStore(tx),
                HOUSEHOLD_ID,
                [service.ImportWant("Basil", True), service.ImportWant("Salt", False)],
                service.ImportMade(),
            )
            assert all(f is not None for f in found)
            raise LaterError

    with pytest.raises(LaterError):
        await choose_then_fail()
    assert _imp_foods(import_world) == []


async def test_a_food_made_with_its_pick_is_not_searched_for_again(
    import_world: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a food made with its pick searched the copy")

    monkeypatch.setattr(service, "load_off_rows", never)
    async with run(PERSON) as tx:
        store = FoodsStore(tx)
        picked = await service.insert_food(
            store,
            new_food(HOUSEHOLD_ID, "food", "Basil"),
            pick=service.Fallback(off_code=BASIL_CODE, off={"product_name": "Basil"}),
        )
        none = await service.insert_food(
            store, new_food(HOUSEHOLD_ID, "food", "Eggs"), pick=service.Fallback()
        )
    assert picked.concept == "en:basil"
    assert none.concept == "en:egg"
    # What the write answers is the food as it was stored, pick included.
    assert picked.fallback_off_code == BASIL_CODE
    assert none.fallback_off_code is None
    assert _imp_foods(import_world) == [("Basil", BASIL_CODE), ("Eggs", None)]


# ---- the order of the lines changes nothing
#
# Which food a line stands on, and whether it is "not found", is decided from the set
# of the import's lines, never from the order they came in: every food that holds a
# pick is made first, then every other line looks in the household again (its
# narrowed names find those foods), and only then are the plain foods made for lines
# with no amount. The import's second look (``hold_resolved_foods`` reads its lines
# twice) answers what the first did.


class _LookedError(Exception):
    """What a look at some lines found, carried out of a transaction that is rolled
    back, so that every order of the same lines starts from the same household."""


async def _imp_look(
    lines: Sequence[tuple[str, bool]],
) -> tuple[
    tuple[tuple[str, bool, str | None], ...],
    tuple[tuple[str, bool, str | None], ...],
    list[tuple[str, str | None]],
]:
    """An import's two looks at these ``(name, measured)`` lines, in this order, in one
    transaction that is rolled back: what each look answered, as the sorted
    ``(name, measured, the food's identity key or None)`` of every line, and the foods
    the household holds after them, as ``(identity key, fallback code)``."""
    wanted = [service.ImportWant(name, measured) for name, measured in lines]

    def answers(
        found: Sequence[Food | None],
    ) -> tuple[tuple[str, bool, str | None], ...]:
        return tuple(
            sorted(
                (
                    (name, measured, None if food is None else food.normalized_name)
                    for (name, measured), food in zip(lines, found, strict=True)
                ),
                key=repr,
            )
        )

    try:
        async with run(PERSON) as tx:
            store = FoodsStore(tx)
            made = service.ImportMade()
            first = await service.resolve_import_foods(
                store, HOUSEHOLD_ID, wanted, made
            )
            second = await service.resolve_import_foods(
                store, HOUSEHOLD_ID, wanted, made
            )
            held = await tx.fetch(
                "select normalized_name, fallback_off_code from public.foods "
                "order by normalized_name"
            )
            raise _LookedError(
                answers(first),
                answers(second),
                [(r["normalized_name"], r["fallback_off_code"]) for r in held],
            )
    except _LookedError as looked:
        return looked.args[0], looked.args[1], looked.args[2]


# What the model imports: a name with a pick (Basil) and its prepared form, a name
# nothing knows (Zzyzx) and its prepared form, and a food of the household (Salt) and
# its prepared form, each measured and to taste.
_ORDER_FAMILIES: dict[str, tuple[str, str]] = {
    "a pick and its prepared form": ("Basil", "chopped basil"),
    "a name nothing knows and its prepared form": ("Zzyzx", "chopped zzyzx"),
    "a household food and its prepared form": ("Salt", "chopped salt"),
}


@pytest.mark.parametrize("family", _ORDER_FAMILIES.values(), ids=_ORDER_FAMILIES.keys())
async def test_every_order_of_the_lines_of_a_name_and_its_prepared_form_finds_the_same_foods(
    import_world: RealDb, family: tuple[str, str]
) -> None:
    await _imp_household_food("Salt")
    kinds = [(name, measured) for name in family for measured in (True, False)]
    orders = 0
    for size in range(1, len(kinds) + 1):
        for chosen in itertools.combinations(kinds, size):
            first = await _imp_look(chosen)
            assert first[1] == first[0], (chosen, "the second look differs")
            for order in itertools.permutations(chosen):
                orders += 1
                assert await _imp_look(order) == first, order
    assert orders == 64


async def test_every_order_of_lines_of_all_three_families_finds_the_same_foods(
    import_world: RealDb,
) -> None:
    await _imp_household_food("Salt")
    lines = [
        ("chopped basil", True),
        ("Basil", False),
        ("chopped zzyzx", False),
        ("Zzyzx", True),
        ("Salt", True),
    ]
    first = await _imp_look(lines)
    assert first[1] == first[0]
    for order in itertools.permutations(lines):
        assert await _imp_look(order) == first, order


_CHOPPED_BASIL = ("chopped basil", True)
_CHOPPED_BASIL_TO_TASTE = ("chopped basil", False)


@pytest.mark.parametrize(
    ("lines", "stands_on", "foods"),
    [
        pytest.param(
            [("chopped basil", True), ("chopped basil", False), ("Basil", True)],
            {
                ("chopped basil", True): "basil",
                ("chopped basil", False): "basil",
                ("Basil", True): "basil",
            },
            [("basil", BASIL_CODE), ("salt", None)],
            id="the prepared form of a name with a pick stands on the food that holds it",
        ),
        pytest.param(
            [("chopped basil", True)],
            {("chopped basil", True): None},
            [("salt", None)],
            id="a prepared form alone is not found: no product is searched by it",
        ),
        pytest.param(
            [("chopped basil", True), ("Basil", False)],
            {("chopped basil", True): "basil", ("Basil", False): "basil"},
            [("basil", BASIL_CODE), ("salt", None)],
            id="a line with no amount makes the food that holds the pick",
        ),
        pytest.param(
            [("chopped zzyzx", False), ("Zzyzx", False)],
            {("chopped zzyzx", False): "zzyzx", ("Zzyzx", False): "zzyzx"},
            [("salt", None), ("zzyzx", None)],
            id="two lines with no amount, one narrowing to the other, make the one food",
        ),
        pytest.param(
            [("chopped zzyzx", True), ("Zzyzx", False)],
            {("chopped zzyzx", True): None, ("Zzyzx", False): "zzyzx"},
            [("salt", None), ("zzyzx", None)],
            id="a measured line does not stand on the food a narrower name made",
        ),
        pytest.param(
            [("Zzyzx", True), ("chopped zzyzx", False)],
            {("Zzyzx", True): None, ("chopped zzyzx", False): "chopped zzyzx"},
            [("chopped zzyzx", None), ("salt", None)],
            id="a name does not stand on the food a prepared form made",
        ),
        pytest.param(
            [("chopped zzyzx", True), ("chopped zzyzx", False)],
            {("chopped zzyzx", True): None, ("chopped zzyzx", False): "chopped zzyzx"},
            [("chopped zzyzx", None), ("salt", None)],
            id="a measured line does not stand on the food its own name made",
        ),
        pytest.param(
            [("chopped salt", True), ("chopped salt", False)],
            {("chopped salt", True): "salt", ("chopped salt", False): "salt"},
            [("salt", None)],
            id="a household food answers its prepared form measured or not",
        ),
    ],
)
async def test_the_lines_of_a_name_and_its_prepared_forms_end_as_the_household_and_the_copy_say(
    import_world: RealDb,
    lines: list[tuple[str, bool]],
    stands_on: dict[tuple[str, bool], str | None],
    foods: list[tuple[str, str | None]],
) -> None:
    await _imp_household_food("Salt")
    expected = tuple(sorted(((n, m, stands_on[(n, m)]) for n, m in lines), key=repr))
    for order in itertools.permutations(lines):
        first, second, held = await _imp_look(order)
        assert first == expected, order
        assert second == expected, order
        assert held == foods, order


# ---- the pick, before the write


@pytest.mark.parametrize(
    ("preset", "code"),
    [
        pytest.param(None, "0000000000102", id="no choice made"),
        pytest.param("balanced", "0000000000102", id="balanced"),
        pytest.param("health_first", "0000000000101", id="health first"),
        pytest.param("less_processed", "0000000000102", id="less processed"),
    ],
)
async def test_the_household_s_score_default_decides_between_close_rows_for_a_new_food(
    real_db: RealDb, preset: str | None, code: str
) -> None:
    # Both rows are named for the food and sit near one another in energy, so the score
    # decides: grade a with nova 4 scores 62 under Balanced, 80 under Health first and
    # 29 under Less processed; grade c with nova 1 scores 69, 60 and 86.
    seed_household(real_db)
    seed_import_copy(
        real_db,
        {
            "en:basil": [
                ("0000000000101", "Basil"),
                ("0000000000102", "Basil"),
                ("0000000000103", "Basil"),
            ]
        },
    )
    for row, grade, nova in (("0000000000101", "a", 4), ("0000000000102", "c", 1)):
        real_db.execute(
            "update public.off_products set product = product || %s::jsonb "
            "where code = %s",
            (json.dumps({"nutriscore_grade": grade, "nova_group": nova}), row),
        )
    if preset is not None:
        real_db.execute(
            "update public.households set household_preferences = "
            "jsonb_build_object('score.default', jsonb_build_object('preset', "
            "%s::text)) where id = %s",
            (preset, HOUSEHOLD_ID),
        )
    await _imp_resolve([service.ImportWant("Basil", True)])
    assert _imp_foods(real_db) == [("Basil", code)]


async def test_the_pick_is_chosen_for_foods_with_an_ingredient_and_no_numbers_of_their_own(
    import_world: RealDb,
) -> None:
    typed = new_food(
        HOUSEHOLD_ID,
        "food",
        "Eggs",
        calories=70,
        protein_g=6,
        carbs_g=1,
        fat_g=5,
        nutrition_source="manual",
    )
    basil = new_food(HOUSEHOLD_ID, "food", "Basil")
    quinoa = new_food(HOUSEHOLD_ID, "food", "Quinoa")
    supply = new_food(HOUSEHOLD_ID, "supply", "Basil")
    async with run(PERSON) as tx:
        picks = await service.pick_for_new_foods(
            FoodsStore(tx), HOUSEHOLD_ID, [typed, basil, quinoa, supply]
        )
    assert list(picks) == [basil.id]
    assert picks[basil.id].off_code == BASIL_CODE
    assert _imp_foods(import_world) == []


async def test_a_copy_that_is_not_whole_is_not_searched_for_a_pick(
    import_world: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    import_world.execute("update public.off_sync_state set concepts_assigned_at = null")

    async def never(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("searched a copy that is not whole")

    monkeypatch.setattr(service, "load_off_rows", never)
    async with run(PERSON) as tx:
        picks = await service.pick_for_new_foods(
            FoodsStore(tx), HOUSEHOLD_ID, [new_food(HOUSEHOLD_ID, "food", "Basil")]
        )
    assert picks == {}


# ---- numbers somebody else typed
#
# Four numbers marked Open Food Facts with no code of the food's own to read them from
# (an agent's upsert, a shared recipe's food, the kept food of a merge) are the food's
# own columns, and a refresh never gives such a food a pick. The one match is the
# shared recipe's, made once when its food is made (``pick_for_new_foods``); a pick
# the food holds from it is kept by every later refresh.

_BORROWED: dict[str, Any] = {
    "calories": 111,
    "protein_g": 1,
    "carbs_g": 2,
    "fat_g": 3,
    "nutrition_source": "openfoodfacts",
    "nutrition_basis": "100g",
}


async def _imp_refresh(food_id: str) -> list[str]:
    async with run(PERSON) as tx:
        return await service.refresh_for_event(FoodsStore(tx), HOUSEHOLD_ID, [food_id])


async def _after_a_sync_file(_food_id: str) -> None:
    async with run(SystemActor()) as tx:
        followed = await off_sync.follow_off_changes(tx)
        await off_sync.refresh_off_fallbacks(tx, followed)


async def _after_a_taxonomy_reload(_food_id: str) -> None:
    assert await off_sync.assign_concepts_and_fallbacks_all()


_REFRESHES = {
    "a refresh": _imp_refresh,
    "a sync file": _after_a_sync_file,
    "a taxonomy reload": _after_a_taxonomy_reload,
}


async def _imp_arrive(name: str, **fields: Any) -> Food:
    """A food as a shared recipe makes it: matched to the copy once, before it is
    written, and written holding that pick."""
    async with run(PERSON) as tx:
        store = FoodsStore(tx)
        candidate = new_food(HOUSEHOLD_ID, "food", name, **fields)
        picks = await service.pick_for_new_foods(store, HOUSEHOLD_ID, [candidate])
        return await service.insert_food(
            store, candidate, pick=picks.get(candidate.id, service.Fallback())
        )


async def _imp_reads(food_id: str) -> tuple[str, Any]:
    effective = await _imp_effective(food_id)
    return effective.source, effective.food.calories


@pytest.mark.parametrize("event", _REFRESHES.values(), ids=_REFRESHES.keys())
async def test_four_numbers_marked_open_food_facts_with_no_code_of_their_own_are_given_no_pick_by_a_refresh_a_sync_file_or_a_taxonomy_reload(
    import_world: RealDb, event: Callable[[str], Awaitable[None]]
) -> None:
    food = await _imp_household_food("Basil", **_BORROWED)
    await event(food.id)
    assert _imp_foods(import_world) == [("Basil", None)]
    assert await _imp_reads(food.id) == ("own", 111)


@pytest.mark.parametrize("event", _REFRESHES.values(), ids=_REFRESHES.keys())
async def test_a_shared_recipe_s_food_that_arrived_while_the_copy_was_not_whole_is_given_no_pick_once_it_is(
    import_world: RealDb, event: Callable[[str], Awaitable[None]]
) -> None:
    import_world.execute(COPY_NOT_WHOLE["the first match has not finished"])
    food = await _imp_arrive("Basil", **_BORROWED)
    assert _imp_foods(import_world) == [("Basil", None)]
    seed_import_copy(import_world, {"en:basil": BASIL_ROWS, "en:egg": EGG_ROWS})
    await event(food.id)
    assert _imp_foods(import_world) == [("Basil", None)]
    assert await _imp_reads(food.id) == ("own", 111)


@pytest.mark.parametrize("event", _REFRESHES.values(), ids=_REFRESHES.keys())
async def test_the_pick_a_shared_recipe_s_food_arrived_with_over_borrowed_numbers_is_kept_by_a_refresh_a_sync_file_and_a_taxonomy_reload(
    import_world: RealDb, event: Callable[[str], Awaitable[None]]
) -> None:
    food = await _imp_arrive("Basil", **_BORROWED)
    assert _imp_foods(import_world) == [("Basil", BASIL_CODE)]
    assert await _imp_reads(food.id) == ("fallback", 400)
    await event(food.id)
    await event(food.id)
    assert _imp_foods(import_world) == [("Basil", BASIL_CODE)]
    assert await _imp_reads(food.id) == ("fallback", 400)


async def test_four_typed_macros_are_never_read_over(import_world: RealDb) -> None:
    typed = {
        "calories": 111,
        "protein_g": 1,
        "carbs_g": 2,
        "fat_g": 3,
        "nutrition_source": "manual",
    }
    food = await _imp_household_food("Quinoa", **typed)
    import_world.execute(
        "update public.foods set concept = 'en:basil', concept_source = 'name' "
        "where id = %s",
        (food.id,),
    )
    await _imp_refresh(food.id)
    assert _imp_foods(import_world) == [("Quinoa", None)]
    assert (await _imp_effective(food.id)).food.calories == 111
    # The refresh does not even search for such a food; the choice itself, given the
    # copy's rows for its ingredient, is none as well.
    async with run(PERSON) as tx:
        store = FoodsStore(tx)
        rows = (
            await service.load_off_rows(store, [], [(food.id, "en:basil", "Quinoa")])
        ).found[food.id]
    assert rows
    score = ps.ScoreChoice(ps.DEFAULT_SCORE_PRESET, None)
    chosen = service.pick_fallback(replace(food, concept="en:basil"), [], rows, score)
    assert chosen == service.Fallback()


async def _buy_a_usual(food: Food) -> Food:
    async with run(PERSON) as tx:
        store = FoodsStore(tx)
        brand = await service.insert_food(
            store,
            new_food(
                HOUSEHOLD_ID,
                "food",
                "Brand basil",
                brand="Brand",
                generic_food_id=food.id,
                calories=350,
                protein_g=14,
                carbs_g=60,
                fat_g=6,
                nutrition_source="manual",
            ),
        )
        await service.set_usual_product(
            store, HOUSEHOLD_ID, food.id, brand.id, None, None
        )
    return brand


async def test_a_product_bought_later_comes_before_the_pick_a_shared_recipe_s_food_arrived_with_and_when_it_goes_the_food_reads_its_own_numbers(
    import_world: RealDb,
) -> None:
    food = await _imp_arrive("Basil", **_BORROWED)
    assert await _imp_reads(food.id) == ("fallback", 400)
    brand = await _buy_a_usual(food)
    assert (await _imp_reads(food.id))[1] == 350
    async with run(PERSON) as tx:
        await service.update_food(
            FoodsStore(tx), HOUSEHOLD_ID, brand.id, service.FoodPatch(archived=True)
        )
    # The product is gone and the pick the product replaced is not made again: the
    # numbers the food holds are the ones it reads.
    assert _imp_foods(import_world) == [("Basil", None), ("Brand basil", None)]
    assert await _imp_reads(food.id) == ("own", 111)
    await _imp_refresh(food.id)
    await _after_a_sync_file(food.id)
    assert await _imp_reads(food.id) == ("own", 111)


_FOUR_OF_ITS_OWN: dict[str, Any] = {
    "calories": 23,
    "protein_g": 3.2,
    "carbs_g": 2.7,
    "fat_g": 0.6,
}


@pytest.mark.parametrize("event", _REFRESHES.values(), ids=_REFRESHES.keys())
async def test_an_agent_s_upsert_marked_open_food_facts_keeps_the_numbers_it_was_given(
    import_world: RealDb, event: Callable[[str], Awaitable[None]]
) -> None:
    made = await call_tool(
        PERSON,
        "upsert_food",
        {
            "name": "Basil",
            **_FOUR_OF_ITS_OWN,
            "nutrition_source": "openfoodfacts",
            "on_similar": "create",
        },
    )
    food_id = str(made["structuredContent"]["id"])
    assert await _imp_reads(food_id) == ("own", 23)
    await event(food_id)
    assert _imp_foods(import_world) == [("Basil", None)]
    assert await _imp_reads(food_id) == ("own", 23)


@pytest.mark.parametrize("event", _REFRESHES.values(), ids=_REFRESHES.keys())
async def test_an_agent_s_upsert_of_four_numbers_on_a_food_that_holds_a_pick_ends_reading_them(
    import_world: RealDb, event: Callable[[str], Awaitable[None]]
) -> None:
    food = await _imp_household_food("Basil")
    await _imp_refresh(food.id)
    assert _imp_foods(import_world) == [("Basil", BASIL_CODE)]
    await call_tool(
        PERSON,
        "upsert_food",
        {
            "food_id": food.id,
            **_FOUR_OF_ITS_OWN,
            "nutrition_source": "openfoodfacts",
        },
    )
    await event(food.id)
    assert _imp_foods(import_world) == [("Basil", None)]
    assert (await _imp_reads(food.id))[1] == 23


@pytest.mark.parametrize("event", _REFRESHES.values(), ids=_REFRESHES.keys())
async def test_an_upsert_that_marks_a_food_open_food_facts_over_four_typed_numbers_that_a_late_pick_was_written_for_ends_reading_them(
    import_world: RealDb, event: Callable[[str], Awaitable[None]]
) -> None:
    """A refresh that read a food before its numbers were typed can commit its pick
    after them. An upsert then that says the numbers are Open Food Facts' own leaves a
    food with four numbers, no code and a pick: the numbers are the ones it reads, as
    they were."""
    food = await _imp_household_food("Basil")
    await _imp_refresh(food.id)
    document = import_world.scalar("select fallback_off from public.foods")
    assert _imp_foods(import_world) == [("Basil", BASIL_CODE)]
    async with run(PERSON) as tx:
        store = FoodsStore(tx)
        await service.update_food(
            store, HOUSEHOLD_ID, food.id, service.FoodPatch(**_FOUR_OF_ITS_OWN)
        )
        await store.write_fallbacks(
            HOUSEHOLD_ID, [(food.id, None, BASIL_CODE, dict(document))]
        )
    assert _imp_foods(import_world) == [("Basil", BASIL_CODE)]
    await call_tool(
        PERSON,
        "upsert_food",
        {
            "food_id": food.id,
            **_FOUR_OF_ITS_OWN,
            "nutrition_source": "openfoodfacts",
        },
    )
    await event(food.id)
    assert _imp_foods(import_world) == [("Basil", None)]
    assert (await _imp_reads(food.id))[1] == 23


async def _merge_in_a_scanned_food(keep: Food) -> None:
    """A food from a scan, numbers and code of its own, merged into ``keep``; then the
    follow-up the merge route runs once it has committed."""
    async with run(PERSON) as tx:
        store = FoodsStore(tx)
        drop = await service.insert_food(
            store,
            new_food(
                HOUSEHOLD_ID,
                "food",
                "Fresh basil leaves",
                **_FOUR_OF_ITS_OWN,
                nutrition_source="openfoodfacts",
                nutrition_basis="100g",
                off_source_id="0099999999999",
            ),
        )
        await service.merge_foods(store, HOUSEHOLD_ID, keep.id, drop.id)
    await service.refresh_after_commit(PERSON, HOUSEHOLD_ID, [keep.id])


@pytest.mark.parametrize("event", _REFRESHES.values(), ids=_REFRESHES.keys())
async def test_a_merge_that_gives_a_food_that_holds_a_pick_the_numbers_of_a_scanned_one_ends_reading_them(
    import_world: RealDb, event: Callable[[str], Awaitable[None]]
) -> None:
    keep = await _imp_household_food("Basil")
    await _imp_refresh(keep.id)
    assert _imp_foods(import_world)[0] == ("Basil", BASIL_CODE)
    await _merge_in_a_scanned_food(keep)
    assert await _imp_reads(keep.id) == ("own", 23)
    await event(keep.id)
    assert (
        import_world.scalar(
            "select fallback_off_code from public.foods where id = %s", (keep.id,)
        )
        is None
    )
    assert await _imp_reads(keep.id) == ("own", 23)


async def test_a_merge_that_leaves_a_shared_recipe_s_food_its_numbers_leaves_it_its_pick(
    import_world: RealDb,
) -> None:
    keep = await _imp_arrive("Basil", **_BORROWED)
    async with run(PERSON) as tx:
        store = FoodsStore(tx)
        drop = await service.insert_food(
            store, new_food(HOUSEHOLD_ID, "food", "Fresh basil leaves")
        )
        await service.merge_foods(store, HOUSEHOLD_ID, keep.id, drop.id)
    await service.refresh_after_commit(PERSON, HOUSEHOLD_ID, [keep.id])
    assert await _imp_reads(keep.id) == ("fallback", 400)


@pytest.mark.parametrize(
    ("code", "holds", "reads"),
    [
        pytest.param(None, BASIL_CODE, ("fallback", 400), id="no code of its own"),
        pytest.param("0099999999999", None, ("own", 111), id="a code of its own"),
    ],
)
async def test_a_merge_of_a_shared_recipe_s_food_into_a_plain_one_takes_its_pick_with_its_numbers(
    import_world: RealDb,
    code: str | None,
    holds: str | None,
    reads: tuple[str, float],
) -> None:
    """The dropped food read its pick over the four numbers it was shared with. The kept
    food, which has none, takes both and reads the same; with a code of its own the
    numbers are its own to read."""
    drop = await _imp_arrive("Basil", **_BORROWED)
    assert await _imp_reads(drop.id) == ("fallback", 400)
    async with run(PERSON) as tx:
        store = FoodsStore(tx)
        keep = await service.insert_food(
            store,
            new_food(HOUSEHOLD_ID, "food", "Fresh basil leaves", off_source_id=code),
        )
        await service.merge_foods(store, HOUSEHOLD_ID, keep.id, drop.id)
    assert await _imp_reads(keep.id) == reads
    for _ in range(2):
        await service.refresh_after_commit(PERSON, HOUSEHOLD_ID, [keep.id])
        assert await _imp_reads(keep.id) == reads
    assert (
        import_world.scalar(
            "select fallback_off_code from public.foods where id = %s", (keep.id,)
        )
        == holds
    )


async def test_a_scan_that_gives_a_food_that_holds_a_pick_its_last_macro_ends_reading_the_numbers_it_has(
    import_world: RealDb,
) -> None:
    food = await _imp_household_food(
        "Basil",
        calories=23,
        protein_g=3.2,
        fat_g=0.6,
        nutrition_source="openfoodfacts",
        nutrition_basis="100g",
    )
    await _imp_refresh(food.id)
    assert _imp_foods(import_world) == [("Basil", BASIL_CODE)]
    hit = {
        "nutrition_basis": "100g",
        "per_100": {**_FOUR_OF_ITS_OWN, "fiber_g": None, "sugar_g": None},
        **_FOUR_OF_ITS_OWN,
    }
    async with run(PERSON) as tx:
        store = FoodsStore(tx)
        current = await service.find_food_by_id(store, HOUSEHOLD_ID, food.id)
        filled: list[str] = []
        await service.apply_hit_quality(store, current, hit, filled)
    assert filled == [food.id]
    await service.refresh_after_commit(PERSON, HOUSEHOLD_ID, [food.id])
    assert _imp_foods(import_world) == [("Basil", None)]
    assert await _imp_reads(food.id) == ("own", 23)


# ---- numbers given to a food that holds a pick, whatever the food is then
#
# A write that gives a food that holds a pick four numbers marked Open Food Facts, with
# no code of its own to read them from, ends the pick, whether the food is plain or
# filed under another food when it is written (no write gives numbers to an archived
# food). Only the pick a shared recipe's food arrived with stays.

_THREE_OF_ITS_OWN: dict[str, Any] = {
    "calories": 23,
    "protein_g": 3.2,
    "fat_g": 0.6,
    "nutrition_source": "openfoodfacts",
    "nutrition_basis": "100g",
}


async def _gets_four_numbers_marked_open_food_facts(how: str, food: Food) -> None:
    if how == "a merge":
        await _merge_in_a_scanned_food(food)
    elif how == "a scan":
        hit = {
            "nutrition_basis": "100g",
            "per_100": {**_FOUR_OF_ITS_OWN, "fiber_g": None, "sugar_g": None},
            **_FOUR_OF_ITS_OWN,
        }
        async with run(PERSON) as tx:
            store = FoodsStore(tx)
            current = await service.find_food_by_id(store, HOUSEHOLD_ID, food.id)
            await service.apply_hit_quality(store, current, hit, [])
    else:
        async with run(PERSON) as tx:
            store = FoodsStore(tx)
            for patch in (
                service.FoodPatch(**_FOUR_OF_ITS_OWN),
                service.FoodPatch(nutrition_source="openfoodfacts"),
            ):
                await service.update_food(store, HOUSEHOLD_ID, food.id, patch)


async def _a_food_that_holds_a_pick(how: str) -> Food:
    """Basil, holding the pick of its ingredient; a scan finds it short of one macro."""
    numbers = _THREE_OF_ITS_OWN if how == "a scan" else {}
    food = await _imp_household_food("Basil", **numbers)
    await _imp_refresh(food.id)
    return food


async def _the_food_reads_what_it_was_given(real: RealDb, food_id: str) -> None:
    for after in (_imp_refresh, _after_a_sync_file):
        await after(food_id)
        assert (
            real.scalar(
                "select fallback_off_code from public.foods where id = %s", (food_id,)
            )
            is None
        )
        assert await _imp_reads(food_id) == ("own", 23)


_FOUR_NUMBERS_GIVEN = ["typed, then marked", "a merge", "a scan"]


@pytest.mark.parametrize("how", _FOUR_NUMBERS_GIVEN)
@pytest.mark.parametrize("taken_out", ["taken out of its food", "its food archived"])
async def test_a_food_filed_under_another_food_that_is_given_four_numbers_marked_open_food_facts_reads_them_once_taken_out(
    import_world: RealDb, how: str, taken_out: str
) -> None:
    food = await _a_food_that_holds_a_pick(how)
    parent = await _imp_household_food("Herbs")
    async with run(PERSON) as tx:
        await service.link_product(FoodsStore(tx), HOUSEHOLD_ID, food.id, parent.id)
    # Filed, it keeps the last numbers the copy gave it for the day it is taken out.
    assert dict(_imp_foods(import_world))["Basil"] == BASIL_CODE
    await _gets_four_numbers_marked_open_food_facts(how, food)
    async with run(PERSON) as tx:
        store = FoodsStore(tx)
        if taken_out == "taken out of its food":
            await service.link_product(store, HOUSEHOLD_ID, food.id, None)
        else:
            await service.update_food(
                store, HOUSEHOLD_ID, parent.id, service.FoodPatch(archived=True)
            )
    await service.refresh_after_commit(PERSON, HOUSEHOLD_ID, [food.id])
    await _the_food_reads_what_it_was_given(import_world, food.id)


async def test_a_food_the_pick_of_a_shared_recipe_arrived_with_stays_with_it_filed_under_another_food_and_taken_out_again(
    import_world: RealDb,
) -> None:
    food = await _imp_arrive("Basil", **_BORROWED)
    parent = await _imp_household_food("Herbs")
    async with run(PERSON) as tx:
        store = FoodsStore(tx)
        await service.link_product(store, HOUSEHOLD_ID, food.id, parent.id)
        await service.link_product(store, HOUSEHOLD_ID, food.id, None)
    await service.refresh_after_commit(PERSON, HOUSEHOLD_ID, [food.id])
    assert await _imp_reads(food.id) == ("fallback", 400)


async def test_a_write_that_lets_go_of_a_pick_answers_the_food_as_it_is_stored(
    import_world: RealDb,
) -> None:
    """Four typed numbers a refresh's late pick was written for, marked Open Food
    Facts by an edit: what the edit answers is what it stored, the pick gone from
    every field of the food, not only from the columns."""
    food = await _imp_household_food("Basil")
    await _imp_refresh(food.id)
    document = import_world.scalar("select fallback_off from public.foods")
    async with run(PERSON) as tx:
        store = FoodsStore(tx)
        await service.update_food(
            store, HOUSEHOLD_ID, food.id, service.FoodPatch(**_FOUR_OF_ITS_OWN)
        )
        await store.write_fallbacks(
            HOUSEHOLD_ID, [(food.id, None, BASIL_CODE, dict(document))]
        )
    async with run(PERSON) as tx:
        store = FoodsStore(tx)
        answered = await service.update_food(
            store,
            HOUSEHOLD_ID,
            food.id,
            service.FoodPatch(nutrition_source="openfoodfacts"),
        )
        stored = await service.get_food(store, HOUSEHOLD_ID, food.id)
    assert stored is not None
    assert stored.fallback_off_code is None
    assert answered == stored


async def test_an_upsert_that_lets_go_of_a_pick_answers_the_numbers_get_food_reads(
    import_world: RealDb,
) -> None:
    food = await _imp_household_food("Basil")
    await _imp_refresh(food.id)
    document = import_world.scalar("select fallback_off from public.foods")
    async with run(PERSON) as tx:
        store = FoodsStore(tx)
        await service.update_food(
            store, HOUSEHOLD_ID, food.id, service.FoodPatch(**_FOUR_OF_ITS_OWN)
        )
        await store.write_fallbacks(
            HOUSEHOLD_ID, [(food.id, None, BASIL_CODE, dict(document))]
        )
    answer = await call_tool(
        PERSON,
        "upsert_food",
        {
            "food_id": food.id,
            **_FOUR_OF_ITS_OWN,
            "nutrition_source": "openfoodfacts",
        },
    )
    read = await call_tool(PERSON, "get_food", {"food_id": food.id})
    assert answer["structuredContent"]["calories"] == 23
    assert read["structuredContent"]["calories"] == 23


async def test_a_scan_that_lets_go_of_a_pick_answers_the_food_as_it_is_stored(
    import_world: RealDb,
) -> None:
    food = await _a_food_that_holds_a_pick("a scan")
    hit = {
        "nutrition_basis": "100g",
        "per_100": {**_FOUR_OF_ITS_OWN, "fiber_g": None, "sugar_g": None},
        **_FOUR_OF_ITS_OWN,
    }
    async with run(PERSON) as tx:
        store = FoodsStore(tx)
        current = await service.find_food_by_id(store, HOUSEHOLD_ID, food.id)
        answered = await service.apply_hit_quality(store, current, hit, [])
        stored = await service.get_food(store, HOUSEHOLD_ID, food.id)
    assert stored is not None
    assert stored.fallback_off_code is None
    assert answered == stored


# ============================================================================
# The plan of automatic merges: plain foods that share a concept
# ============================================================================

RICE = "en:rice"
LENTILS = "en:lentil"
_PARENT_LOCATION = "00000000-0000-4000-8000-0d0000000001"
_PARENT_STORE = "00000000-0000-4000-8000-0d0000000002"
_PARENT_SECTION = "00000000-0000-4000-8000-0d0000000003"
_PARENT_RECIPE = "00000000-0000-4000-8000-0d0000000004"
_PARENT_MEAL = "00000000-0000-4000-8000-0d0000000005"


async def _of_concept(
    real: RealDb,
    name: str,
    day: int,
    kind: str = "none",
    concept: str | None = RICE,
    **over: Any,
) -> service.Food:
    """A plain food of the given numbers (``_fields``) holding a concept, made on a day
    of January 2026 (a smaller day is older)."""
    food = await _make_of_kind(name, kind, **over)
    real.execute(
        "update public.foods set concept = %s, concept_source = 'name', "
        "created_at = %s where id = %s",
        (concept, f"2026-01-{day:02d}T00:00:00Z", food.id),
    )
    return await _reread(food.id)


def _referred(
    real: RealDb,
    food_id: str,
    *,
    meals: int = 0,
    fridge: int = 0,
    lines: int = 0,
    recipes: int = 0,
    movements: int = 0,
) -> None:
    """Rows naming the food: meal items, fridge items, grocery lines, recipe lines and
    (the stock movements of its first fridge item) stock movements."""
    parents: list[tuple[str, tuple[str, ...]]] = [
        (
            "insert into public.fridge_locations (id, household_id, name) "
            "values (%s, %s, 'Fridge') on conflict do nothing",
            (_PARENT_LOCATION, HH),
        ),
        (
            "insert into public.grocery_stores (id, household_id, name) "
            "values (%s, %s, 'Main') on conflict do nothing",
            (_PARENT_STORE, HH),
        ),
        (
            "insert into public.grocery_sections (id, household_id, store_id, name) "
            "values (%s, %s, %s, 'Dry') on conflict do nothing",
            (_PARENT_SECTION, HH, _PARENT_STORE),
        ),
        (
            "insert into public.recipes (id, household_id, creator_id, name, "
            "yield_portions, verification) values (%s, %s, %s, 'Pilaf', 2, "
            "'verified') on conflict do nothing",
            (_PARENT_RECIPE, HH, OWNER_ID),
        ),
        (
            "insert into public.meals (id, user_id, description) "
            "values (%s, %s, 'Pilaf') on conflict do nothing",
            (_PARENT_MEAL, OWNER_ID),
        ),
    ]
    for statement, params in parents:
        real.execute(statement, params)
    item: str | None = None
    for _ in range(fridge):
        item = str(uuid.uuid4())
        real.execute(
            "insert into public.fridge_items (id, household_id, location_id, kind, "
            "display_name, amount, unit, food_id) values (%s, %s, %s, 'food', 'Rice', "
            "1, 'each', %s)",
            (item, HH, _PARENT_LOCATION, food_id),
        )
    for _ in range(movements):
        assert item is not None, "a movement needs a fridge item"
        real.execute(
            "insert into public.stock_movements (household_id, food_id, "
            "fridge_item_id, delta, unit, reason) values (%s, %s, %s, 1, 'each', "
            "'purchase')",
            (HH, food_id, item),
        )
    for _ in range(lines):
        real.execute(
            "insert into public.grocery_lines (household_id, store_id, section_id, "
            "kind, display_name, amount, unit, food_id) values (%s, %s, %s, 'food', "
            "'Rice', 1, 'each', %s)",
            (HH, _PARENT_STORE, _PARENT_SECTION, food_id),
        )
    for _ in range(recipes):
        real.execute(
            "insert into public.recipe_ingredients (id, household_id, recipe_id, "
            "kind, display_name, amount, unit, food_id) values (%s, %s, %s, 'food', "
            "'Rice', 1, 'each', %s)",
            (str(uuid.uuid4()), HH, _PARENT_RECIPE, food_id),
        )
    for _ in range(meals):
        real.execute(
            "insert into public.meal_items (meal_id, user_id, household_id, food_id, "
            "label) values (%s, %s, %s, %s, 'Rice')",
            (_PARENT_MEAL, OWNER_ID, HH, food_id),
        )


def _keep_separate(real: RealDb, one: str, other: str) -> None:
    """A "possible duplicate" pair a person kept separate, stored as the notice does."""
    subject, related = (one, other) if one < other else (other, one)
    real.execute(
        "insert into public.notice_dismissals (household_id, code, subject_kind, "
        "subject_id, related_key) values (%s, 'food.possible_duplicate', 'food', "
        "%s, %s)",
        (HH, subject, related),
    )


async def _plan(concept: str | None = None) -> list[service.ConceptMerge]:
    return await _in(lambda s: service.plan_concept_merges(s, HH, concept))


def _pairs(plan: Sequence[service.ConceptMerge]) -> list[tuple[str, str]]:
    return [(m.keep.id, m.drop.id) for m in plan]


async def _give_usual_product(
    real: RealDb, food: service.Food, *, archived: bool = False, chosen: bool = True
) -> service.Food:
    """A product filed under the food, chosen as its usual unless ``chosen`` is off,
    archived when asked."""
    product = await _plain_food(
        f"{food.name} brand", generic_food_id=food.id, calories=130
    )
    if chosen:
        real.execute(
            "update public.foods set usual_product_id = %s where id = %s",
            (product.id, food.id),
        )
    if archived:
        real.execute(
            "update public.foods set archived_at = now() where id = %s", (product.id,)
        )
    return product


async def test_a_food_with_a_usual_product_is_kept_over_one_with_more_references_and_age(
    bare: RealDb,
) -> None:
    busy = await _of_concept(bare, "Rice A", 1)
    chosen = await _of_concept(bare, "Rice B", 9)
    await _give_usual_product(bare, chosen)
    _referred(bare, busy.id, meals=5)
    assert _pairs(await _plan()) == [(chosen.id, busy.id)]


async def test_a_product_that_is_filed_but_not_chosen_is_no_usual_for_the_plan(
    bare: RealDb,
) -> None:
    busy = await _of_concept(bare, "Rice A", 1)
    stocked = await _of_concept(bare, "Rice B", 9)
    await _give_usual_product(bare, stocked, chosen=False)
    _referred(bare, busy.id, meals=5)
    assert _pairs(await _plan()) == [(busy.id, stocked.id)]


async def test_a_food_only_put_on_usuals_is_no_usual_for_the_plan(
    bare: RealDb,
) -> None:
    busy = await _of_concept(bare, "Rice A", 1)
    listed = await _of_concept(bare, "Rice B", 9, usual_added_at="2026-01-02T00:00:00Z")
    _referred(bare, busy.id, meals=5)
    assert _pairs(await _plan()) == [(busy.id, listed.id)]


async def test_an_archived_usual_product_makes_no_usual_for_the_plan(
    bare: RealDb,
) -> None:
    busy = await _of_concept(bare, "Rice A", 1)
    other = await _of_concept(bare, "Rice B", 9)
    await _give_usual_product(bare, other, archived=True)
    _referred(bare, busy.id, meals=5)
    assert _pairs(await _plan()) == [(busy.id, other.id)]


async def test_a_usual_product_filed_under_another_food_is_no_usual_for_the_plan(
    bare: RealDb,
) -> None:
    busy = await _of_concept(bare, "Rice A", 1)
    other = await _of_concept(bare, "Rice B", 9)
    elsewhere = await _plain_food("Pasta")
    product = await _give_usual_product(bare, elsewhere, chosen=False)
    bare.execute(
        "update public.foods set usual_product_id = %s where id = %s",
        (product.id, other.id),
    )
    _referred(bare, busy.id, meals=5)
    assert _pairs(await _plan()) == [(busy.id, other.id)]


async def test_several_foods_with_a_usual_product_are_told_apart_by_references_then_age(
    bare: RealDb,
) -> None:
    old = await _of_concept(bare, "Rice A", 1)
    busy = await _of_concept(bare, "Rice B", 5)
    new = await _of_concept(bare, "Rice C", 9)
    for food in (old, busy, new):
        await _give_usual_product(bare, food)
    _referred(bare, busy.id, meals=2)
    assert _pairs(await _plan()) == [(busy.id, old.id), (busy.id, new.id)]
    # With the same references the older of them is kept.
    _referred(bare, old.id, meals=2)
    _referred(bare, new.id, meals=2)
    assert _pairs(await _plan()) == [(old.id, busy.id), (old.id, new.id)]


async def test_more_references_beat_age_and_the_older_is_kept_on_equal_references(
    bare: RealDb,
) -> None:
    old = await _of_concept(bare, "Rice A", 1)
    new = await _of_concept(bare, "Rice B", 9)
    assert _pairs(await _plan()) == [(old.id, new.id)]
    _referred(bare, new.id, meals=1)
    assert _pairs(await _plan()) == [(new.id, old.id)]


async def test_a_tie_in_age_and_references_ends_by_id(bare: RealDb) -> None:
    one = await _of_concept(bare, "Rice A", 3)
    other = await _of_concept(bare, "Rice B", 3)
    first, second = sorted((one.id, other.id))
    assert _pairs(await _plan()) == [(first, second)]
    assert _pairs(await _plan()) == _pairs(await _plan())


async def test_a_reference_is_a_recipe_line_a_fridge_item_a_grocery_line_or_a_meal_item(
    bare: RealDb,
) -> None:
    """Four references, one of each kind, beat three meal items that come with four stock
    movements: a movement is no reference."""
    spread = await _of_concept(bare, "Rice A", 9)
    narrow = await _of_concept(bare, "Rice B", 1)
    _referred(bare, spread.id, meals=1, fridge=1, lines=1, recipes=1)
    _referred(bare, narrow.id, meals=2, fridge=1, movements=4)
    assert _pairs(await _plan()) == [(spread.id, narrow.id)]


@pytest.mark.parametrize("kind", ["meals", "fridge", "lines", "recipes"])
async def test_one_reference_of_any_kind_beats_age(bare: RealDb, kind: str) -> None:
    named = await _of_concept(bare, "Rice A", 9)
    older = await _of_concept(bare, "Rice B", 1)
    _referred(bare, named.id, **{kind: 1})
    assert _pairs(await _plan()) == [(named.id, older.id)]


@pytest.mark.parametrize(
    ("keep_kind", "drop_kind", "numbers_from"),
    [
        ("custom", "custom", "keep"),
        ("none", "custom", "drop"),
        ("stray", "custom", "drop"),
        ("custom", "none", "keep"),
        ("custom", "stray", "keep"),
        ("none", "stray", "drop"),
        ("stray", "stray", "keep"),
        ("none", "none", "keep"),
    ],
)
async def test_the_plan_says_whose_numbers_the_kept_food_ends_with(
    bare: RealDb, keep_kind: str, drop_kind: str, numbers_from: str
) -> None:
    keep = await _of_concept(bare, "Rice A", 1, keep_kind)
    typed: dict[str, Any] = {"calories": 300} if drop_kind == "custom" else {}
    drop = await _of_concept(bare, "Rice B", 2, drop_kind, **typed)
    (merge,) = await _plan()
    assert (merge.keep.id, merge.drop.id) == (keep.id, drop.id)
    assert (merge.numbers_from, merge.reason) == (numbers_from, None)


async def test_numbers_typed_on_the_dropped_food_alone_beat_the_kept_foods_off_numbers(
    bare: RealDb,
) -> None:
    keep = await _of_concept(
        bare,
        "Rice A",
        1,
        calories=150,
        protein_g=5,
        carbs_g=10,
        fat_g=6,
        nutrition_source="openfoodfacts",
        nutrition_basis="100g",
    )
    await _of_concept(bare, "Rice B", 2, "custom")
    (merge,) = await _plan()
    assert merge.keep.id == keep.id
    assert merge.numbers_from == "drop"


async def test_each_pair_of_a_group_is_judged_on_the_survivor_the_merges_before_leave(
    bare: RealDb,
) -> None:
    keep = await _of_concept(bare, "Rice A", 1, "none")
    first = await _of_concept(bare, "Rice B", 2, "custom", calories=200)
    second = await _of_concept(bare, "Rice C", 3, "custom", calories=300)
    plan = await _plan()
    assert _pairs(plan) == [(keep.id, first.id), (keep.id, second.id)]
    # The second food's numbers are typed, but the survivor has the first's by then.
    assert [m.numbers_from for m in plan] == ["drop", "keep"]
    assert plan[1].keep.calories == 200


async def test_the_rest_of_a_group_goes_into_the_survivor_oldest_first(
    bare: RealDb,
) -> None:
    newest = await _of_concept(bare, "Rice A", 9)
    survivor = await _of_concept(bare, "Rice B", 5)
    oldest = await _of_concept(bare, "Rice C", 1)
    middle = await _of_concept(bare, "Rice D", 3)
    _referred(bare, survivor.id, meals=1)
    assert _pairs(await _plan()) == [
        (survivor.id, oldest.id),
        (survivor.id, middle.id),
        (survivor.id, newest.id),
    ]


@pytest.mark.parametrize("ordinary_first", [True, False])
async def test_an_ordinary_food_is_kept_over_a_quick_logged_one_whatever_the_counts(
    bare: RealDb, ordinary_first: bool
) -> None:
    quick = await _of_concept(bare, "Rice A", 1 if not ordinary_first else 9, "quick")
    await _give_usual_product(bare, quick)
    ordinary = await _of_concept(
        bare, "Rice B", 9 if not ordinary_first else 1, "stray"
    )
    _referred(bare, quick.id, meals=7)
    (merge,) = await _plan()
    assert (merge.keep.id, merge.drop.id) == (ordinary.id, quick.id)
    # A quick log's numbers are per serving: they never pass to the kept food.
    assert (merge.numbers_from, merge.reason) == ("keep", None)


async def test_a_kept_ordinary_food_without_numbers_takes_none_from_a_quick_log(
    bare: RealDb,
) -> None:
    await _of_concept(bare, "Rice A", 9, "none")
    quick = await _of_concept(bare, "Rice B", 1, "quick")
    (merge,) = await _plan()
    assert (merge.drop.id, merge.numbers_from) == (quick.id, "keep")


async def test_among_quick_logged_foods_the_usual_rules_pick_the_survivor(
    bare: RealDb,
) -> None:
    old = await _of_concept(bare, "Rice A", 1, "quick")
    new = await _of_concept(bare, "Rice B", 9, "quick")
    assert _pairs(await _plan()) == [(old.id, new.id)]
    _referred(bare, new.id, meals=1)
    assert _pairs(await _plan()) == [(new.id, old.id)]


async def test_both_foods_of_a_kept_separate_pair_sit_out_a_group_of_four(
    bare: RealDb,
) -> None:
    one = await _of_concept(bare, "Rice A", 1)
    other = await _of_concept(bare, "Rice B", 2)
    third = await _of_concept(bare, "Rice C", 3)
    fourth = await _of_concept(bare, "Rice D", 4)
    _keep_separate(bare, other.id, one.id)
    plan = await _plan()
    # The pair sits out; it is said once, after the merge, as a skipped entry.
    assert _pairs(plan) == [(third.id, fourth.id), (one.id, other.id)]
    assert [m.reason for m in plan] == [None, "Someone kept Rice A separate."]


async def test_a_group_of_three_with_one_kept_separate_pair_is_left_whole(
    bare: RealDb,
) -> None:
    """They cannot meet through the third food either: it is left alone."""
    one = await _of_concept(bare, "Rice A", 1)
    other = await _of_concept(bare, "Rice B", 2)
    await _of_concept(bare, "Rice C", 3)
    _keep_separate(bare, one.id, other.id)
    plan = await _plan()
    assert _pairs(plan) == [(one.id, other.id)]
    assert plan[0].reason is not None


async def test_a_kept_separate_pair_sits_out_the_groups_of_both_foods(
    bare: RealDb,
) -> None:
    rice = await _of_concept(bare, "Rice A", 1)
    await _of_concept(bare, "Rice B", 2)
    lentils = await _of_concept(bare, "Lentils A", 1, concept=LENTILS)
    await _of_concept(bare, "Lentils B", 2, concept=LENTILS)
    other_pair = await _of_concept(bare, "Beans A", 1, concept="en:bean")
    other_pair_too = await _of_concept(bare, "Beans B", 2, concept="en:bean")
    _keep_separate(bare, rice.id, lentils.id)
    plan = await _plan()
    merging = [m for m in plan if m.reason is None]
    assert _pairs(merging) == [(other_pair.id, other_pair_too.id)]
    # Each group says it sits out, and nothing of either is merged.
    assert {(m.concept, m.keep.id) for m in plan if m.reason is not None} == {
        (RICE, rice.id),
        (LENTILS, lentils.id),
    }


async def test_a_food_kept_separate_is_said_to_sit_out_beside_the_survivor(
    bare: RealDb,
) -> None:
    old = await _of_concept(bare, "Rice A", 1)
    kept = await _of_concept(bare, "Rice B", 2)
    newer = await _of_concept(bare, "Rice C", 3)
    outsider = await _of_concept(bare, "Lentils A", 1, concept=LENTILS)
    _keep_separate(bare, kept.id, outsider.id)
    plan = await _plan()
    # The merge is what it was without the dismissal; the food sitting out follows it.
    assert _pairs(plan) == [(old.id, newer.id), (old.id, kept.id)]
    assert [m.reason for m in plan] == [None, "Someone kept Rice B separate."]
    assert [m.numbers_from for m in plan] == ["keep", "keep"]


async def test_a_survivor_kept_separate_is_paired_with_the_next_in_order(
    bare: RealDb,
) -> None:
    first = await _of_concept(bare, "Rice A", 1)
    second = await _of_concept(bare, "Rice B", 2)
    third = await _of_concept(bare, "Rice C", 3)
    outsider = await _of_concept(bare, "Lentils A", 1, concept=LENTILS)
    _keep_separate(bare, first.id, outsider.id)
    plan = await _plan()
    assert _pairs(plan) == [(second.id, third.id), (first.id, second.id)]
    assert [m.reason for m in plan] == [None, "Someone kept Rice A separate."]


async def test_a_food_kept_separate_alone_in_its_concept_is_not_listed(
    bare: RealDb,
) -> None:
    lone = await _of_concept(bare, "Rice A", 1)
    outsider = await _of_concept(bare, "Lentils A", 1, concept=LENTILS)
    _keep_separate(bare, lone.id, outsider.id)
    assert await _plan() == []
    # An archived food of its concept is no other food to share it with.
    gone = await _of_concept(bare, "Rice B", 2)
    bare.execute(
        "update public.foods set archived_at = now() where id = %s", (gone.id,)
    )
    assert await _plan() == []


async def test_listing_the_foods_kept_separate_sends_no_further_statement(
    bare: RealDb,
) -> None:
    one = await _of_concept(bare, "Rice A", 1)
    await _of_concept(bare, "Rice B", 2)
    await _of_concept(bare, "Rice C", 3)

    async def sent() -> int:
        async with run(SystemActor()) as tx:
            with _Counted(tx) as counted:
                await service.plan_concept_merges(FoodsStore(tx), HH)
        return len(counted.statements)

    before = await sent()
    _keep_separate(bare, one.id, (await _of_concept(bare, "Rice D", 4)).id)
    assert await sent() == before


async def test_another_kind_of_dismissal_keeps_a_food_in_its_group(
    bare: RealDb,
) -> None:
    one = await _of_concept(bare, "Rice A", 1)
    other = await _of_concept(bare, "Rice B", 2)
    bare.execute(
        "insert into public.notice_dismissals (household_id, code, subject_kind, "
        "subject_id, related_key) values (%s, 'food.running_low', 'food', %s, '')",
        (HH, one.id),
    )
    assert _pairs(await _plan()) == [(one.id, other.id)]


async def test_a_pair_merge_foods_would_refuse_is_skipped_with_its_reason(
    bare: RealDb,
) -> None:
    survivor = await _of_concept(bare, "Rice A", 1, "quick")
    drop = await _of_concept(bare, "Rice B", 2, "quick")
    # Another food names the survivor as its usual product: merging would file a
    # quick log, which is refused.
    holder = await _plain_food("Rice jar")
    bare.execute(
        "update public.foods set usual_product_id = %s where id = %s",
        (survivor.id, holder.id),
    )
    (merge,) = await _plan()
    assert (merge.keep.id, merge.drop.id) == (survivor.id, drop.id)
    assert merge.reason == "Rice A came from a quick log. Edit its numbers first."
    with pytest.raises(ApiError) as refused:
        await _in(lambda s: service.merge_foods(s, HH, survivor.id, drop.id))
    assert refused.value.detail == merge.reason
    assert (await _reread(drop.id)).archived_at is None


async def test_a_skipped_pair_leaves_the_survivor_as_it_was_for_the_next_pair(
    bare: RealDb,
) -> None:
    survivor = await _of_concept(bare, "Rice A", 1, "quick")
    refused = await _of_concept(bare, "Rice B", 2, "quick")
    third = await _of_concept(bare, "Rice C", 3, "quick")
    holder = await _plain_food("Rice jar")
    bare.execute(
        "update public.foods set usual_product_id = %s where id = %s",
        (refused.id, holder.id),
    )
    plan = await _plan()
    assert _pairs(plan) == [(survivor.id, refused.id), (survivor.id, third.id)]
    assert plan[0].reason is not None
    assert plan[1].reason is None
    assert plan[1].keep == plan[0].keep


async def test_archived_foods_supplies_products_and_foods_without_a_concept_are_left_out(
    bare: RealDb,
) -> None:
    one = await _of_concept(bare, "Rice A", 1)
    two = await _of_concept(bare, "Rice B", 2)
    gone = await _of_concept(bare, "Rice C", 3)
    bare.execute(
        "update public.foods set archived_at = now() where id = %s", (gone.id,)
    )
    supply = await _foods(
        lambda s: service.insert_food(s, new_food(HH, "supply", "Rice cooker"))
    )
    branded = await _plain_food("Rice D", brand="Uncle")
    product = await _plain_food("Rice E", generic_food_id=one.id, calories=130)
    scanned = await _plain_food("Rice F", off_source_id="1000000000009")
    await _plain_food("Rice G")
    for food in (supply, branded, product, scanned):
        bare.execute(
            "update public.foods set concept = %s where id = %s", (RICE, food.id)
        )
    assert _pairs(await _plan()) == [(one.id, two.id)]


async def test_a_food_alone_with_its_concept_has_nothing_to_merge(
    bare: RealDb,
) -> None:
    await _of_concept(bare, "Rice A", 1)
    assert await _plan() == []


async def test_another_households_foods_are_left_out(bare: RealDb) -> None:
    """Read with the owner's connection, which row level security does not narrow, so
    only the statement's own household filter keeps the foods apart."""
    mine = await _of_concept(bare, "Rice A", 1)
    for n, name in enumerate(("Rice B", "Rice C"), start=1):
        bare.execute(
            "insert into public.foods (id, household_id, kind, name, normalized_name, "
            "concept) values (%s, %s, 'food', %s, %s, %s)",
            (
                f"00000000-0000-4000-8000-0c000000000{n}",
                OTHER_HOUSEHOLD_ID,
                name,
                name.lower(),
                RICE,
            ),
        )

    async def planned(household_id: str) -> list[service.ConceptMerge]:
        async with run(SystemActor()) as tx:
            return await service.plan_concept_merges(FoodsStore(tx), household_id)

    assert await planned(HH) == []
    other = await planned(OTHER_HOUSEHOLD_ID)
    assert [(m.keep.name, m.drop.name) for m in other] == [("Rice B", "Rice C")]
    assert mine.id not in {f.id for m in other for f in (m.keep, m.drop)}


async def test_a_concept_given_plans_that_group_alone(bare: RealDb) -> None:
    rice = [await _of_concept(bare, f"Rice {n}", n) for n in (1, 2)]
    lentils = [
        await _of_concept(bare, f"Lentils {n}", n, concept=LENTILS) for n in (1, 2)
    ]
    assert _pairs(await _plan(LENTILS)) == [(lentils[0].id, lentils[1].id)]
    assert _pairs(await _plan(RICE)) == [(rice[0].id, rice[1].id)]
    assert _pairs(await _plan("en:nothing")) == []
    # Without one every group is planned, by concept.
    assert _pairs(await _plan()) == [
        (lentils[0].id, lentils[1].id),
        (rice[0].id, rice[1].id),
    ]


async def test_the_plan_is_read_in_the_same_statements_whatever_the_catalog(
    bare: RealDb,
) -> None:
    async def statements() -> int:
        with recorded_statements() as seen:
            await _plan()
        return len(seen)

    await _of_concept(bare, "Rice A", 1)
    await _of_concept(bare, "Rice B", 2)
    small = await statements()
    for group in range(6):
        for n in range(4):
            food = await _of_concept(
                bare, f"Grain {group} {n}", n + 1, concept=f"en:grain{group}"
            )
            _referred(bare, food.id, meals=n)
    assert await statements() == small


async def test_the_plan_is_the_same_every_time(bare: RealDb) -> None:
    for n in range(5):
        await _of_concept(bare, f"Rice {n}", 3)
    first = await _plan()
    assert [m.drop.id for m in first] == sorted(m.drop.id for m in first)
    assert [(m.keep.id, m.drop.id) for m in await _plan()] == _pairs(first)


async def test_the_plan_reads_and_writes_nothing(bare: RealDb) -> None:
    await _of_concept(bare, "Rice A", 1, "custom")
    await _of_concept(bare, "Rice B", 2, "none")
    before = bare.rows("select * from public.foods order by id")
    with recorded_statements() as seen:
        await _plan()
    assert not [
        q
        for q in seen
        if q.lstrip().lower().startswith(("insert", "update", "delete"))
        or "for update" in q.lower()
        or "for share" in q.lower()
        or "advisory" in q.lower()
    ]
    assert bare.rows("select * from public.foods order by id") == before


async def test_every_planned_merge_ends_as_the_plan_said_and_every_skipped_one_is_refused(
    bare: RealDb,
) -> None:
    # Rice: three foods with numbers of three kinds, the survivor chosen by references.
    rice_none = await _of_concept(bare, "Rice A", 1, "none")
    await _of_concept(bare, "Rice B", 2, "stray")
    await _of_concept(bare, "Rice C", 3, "custom", calories=300)
    _referred(bare, rice_none.id, meals=2, recipes=1)
    # Lentils: two typed sets, the older kept.
    await _of_concept(bare, "Lentils A", 1, "custom", concept=LENTILS)
    await _of_concept(bare, "Lentils B", 2, "custom", concept=LENTILS, calories=350)
    # Beans: a quick log never gives its numbers, though it is older and busier.
    quick_beans = await _of_concept(bare, "Beans A", 1, "quick", concept="en:bean")
    await _of_concept(bare, "Beans B", 2, "stray", concept="en:bean")
    _referred(bare, quick_beans.id, meals=4)
    # Oats: two quick logs, the survivor named as another food's usual product.
    oats = await _of_concept(bare, "Oats A", 1, "quick", concept="en:oat")
    await _of_concept(bare, "Oats B", 2, "quick", concept="en:oat")
    await _of_concept(bare, "Oats C", 3, "quick", concept="en:oat")
    holder = await _plain_food("Oat jar")
    bare.execute(
        "update public.foods set usual_product_id = %s where id = %s",
        (oats.id, holder.id),
    )
    # Corn: kept separate, so left alone.
    corn = await _of_concept(bare, "Corn A", 1, concept="en:corn")
    corn_too = await _of_concept(bare, "Corn B", 2, concept="en:corn")
    _keep_separate(bare, corn.id, corn_too.id)

    plan = await _plan()
    assert {m.concept for m in plan} == {RICE, LENTILS, "en:bean", "en:oat", "en:corn"}
    # The pair kept separate is listed last; ``merge_foods`` knows nothing of it.
    kept_apart = [m for m in plan if m.concept == "en:corn"]
    assert _pairs(kept_apart) == [(corn.id, corn_too.id)]
    plan = [m for m in plan if m.concept != "en:corn"]
    skipped = [m for m in plan if m.reason is not None]
    assert [m.concept for m in skipped] == ["en:oat", "en:oat"]
    for step in plan:
        before = await _reread(step.keep.id)
        # The survivor the plan judged the pair on is the one that is stored.
        assert _cell(step.keep) == _cell(before), step
        if step.reason is not None:
            with pytest.raises(ApiError) as refused:
                await _in(
                    lambda s, st=step: service.merge_foods(
                        s, HH, st.keep.id, st.drop.id
                    )
                )
            assert refused.value.detail == step.reason
            assert (await _reread(step.drop.id)).archived_at is None
            continue
        before_drop = await _reread(step.drop.id)
        merged = await _in(
            lambda s, st=step: service.merge_foods(s, HH, st.keep.id, st.drop.id)
        )
        owner = before_drop if step.numbers_from == "drop" else before
        assert _cell(merged)[:5] == _cell(owner)[:5], step
        assert merged.quick_logged == owner.quick_logged
        assert (await _reread(step.drop.id)).archived_at is not None
    # What is left to plan is what was skipped, and nothing else.
    assert _pairs(await _plan()) == _pairs(skipped) + _pairs(kept_apart)
