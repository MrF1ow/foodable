"""A catalog row one server writes reads back the same through the other's adapter:
the api's food (nutrition with an unknown, a usual amount, OFF quality with an empty
list, a barcode and an alias) through TS's ``liveFoodsStore``, and TS's own row
through the api's."""

import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import foodable_api.domains.foods as foods_pkg
from foodable_api.core.actor import UserActor
from foodable_api.core.db import run
from foodable_api.core.quantity import ServingLine
from foodable_api.domains.foods import service
from foodable_api.domains.foods.repository import FoodsStore
from foodable_api.domains.foods.service import Additive, FoodQuality, UsualAmount
from tests.core.conftest import HOUSEHOLD_ID, OWNER_ID, RealDb, seed_household
from tests.domains.foods.conftest import (
    EGG_CODE,
    HELD_EGGS,
    HELD_OATS,
    HELD_QUAKER,
    held,
)
from tests.support.ts_server import run_ts, user_actor

__all__ = ["held"]

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)

_TS_READ = """
const { liveFoodsStore } = await import(src + "/db/foods.ts");
const store = liveFoodsStore();
const f = await store.getFood(input.householdId, input.foodId);
return {
    name: f.name, normalized: f.normalizedName, brand: f.brand, unit: f.defaultUnit,
    each: f.gramsPerEach, calories: f.calories, protein: f.proteinG,
    sat: f.saturatedFatG, source: f.nutritionSource, allergens: f.allergens,
    usual: f.usualAmount, levels: f.offNutrientLevels,
    nutriscore: f.offQuality?.nutriscoreGrade ?? null,
    nova: f.offQuality?.novaGroup ?? null,
    additives: f.offQuality?.additives ?? null,
    allergenTags: f.offQuality?.allergensTags ?? null,
    traces: f.offQuality?.tracesTags ?? null,
    barcodes: await store.listBarcodes(input.householdId, input.foodId),
    aliases: await store.listAliases(input.householdId, input.foodId),
};
"""

_TS_WRITE = """
const { liveFoodsStore } = await import(src + "/db/foods.ts");
const { newFood } = await import(src + "/domain/foods.ts");
const store = liveFoodsStore();
const food = await store.insertFood(newFood({
    householdId: input.householdId, kind: "food", name: "  Greek   Yogurt ",
    brand: "Fage", gramsPerEach: 170, calories: 97, proteinG: 9, fatG: null,
    nutritionSource: "manual", allergens: ["milk"],
    usualAmount: { amount: 2, unit: "each" },
    offNutrientLevels: { sugars: "low" },
}));
await store.setBarcode(input.householdId, "40000000", food.id);
await store.setAlias(input.householdId, "yoghurt", food.id);
await store.setFoodQuality(input.householdId, food.id, {
    nutriscoreGrade: "a", novaGroup: 1, ecoscoreGrade: null,
    additives: [], allergensTags: ["en:milk"], tracesTags: null,
    ingredientsAnalysisTags: null, labelsTags: [],
    fetchedAt: "2026-11-30T09:00:00.000Z",
});
return food.id;
"""


def _ts(real: RealDb, tmp_path: Path, body: str, **input_: Any) -> Any:
    return run_ts(
        real.owner_url,
        real.app_url,
        tmp_path,
        body,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        **input_,
    )


async def test_a_food_the_api_writes_reads_back_the_same_in_typescript(
    real_db: RealDb, tmp_path: Path
) -> None:
    seed_household(real_db)
    food = service.new_food(
        HOUSEHOLD_ID,
        "food",
        " Large  Eggs ",
        brand="Kirkland",
        grams_per_each=50.5,
        calories=143,
        protein_g=None,
        saturated_fat_g=3.1,
        nutrition_source="openfoodfacts",
        allergens=["egg"],
        usual_amount=UsualAmount(12, "each"),
        off_nutrient_levels={"fat": "moderate"},
    )
    async with run(OWNER) as tx:
        store = FoodsStore(tx)
        await service.insert_food(store, food)
        await store.set_barcode(HOUSEHOLD_ID, "0012345678905", food.id)
        await store.set_alias(HOUSEHOLD_ID, "jumbo eggs", food.id)
        await service.set_food_quality(
            store,
            HOUSEHOLD_ID,
            food.id,
            FoodQuality(
                nutriscore_grade="b",
                nova_group=1,
                additives=[Additive("en:e330", None)],
                allergens_tags=[],
                fetched_at="2026-11-30T09:00:00.000Z",
            ),
        )
    read = _ts(real_db, tmp_path, _TS_READ, foodId=food.id)
    assert read == {
        "name": "Large  Eggs",
        "normalized": "large eggs",
        "brand": "Kirkland",
        "unit": "g",
        "each": 50.5,
        "calories": 143,
        "protein": None,
        "sat": 3.1,
        "source": "openfoodfacts",
        "allergens": ["egg"],
        "usual": {"amount": 12, "unit": "each"},
        "levels": {"fat": "moderate"},
        "nutriscore": "b",
        "nova": 1,
        # Only the tags are stored; each server reads the risk off its own table.
        "additives": [{"tag": "en:e330", "risk": service.additive_risk("en:e330")}],
        "allergenTags": [],
        "traces": None,
        "barcodes": ["0012345678905"],
        "aliases": ["jumbo eggs"],
    }


async def test_a_food_typescript_writes_reads_back_the_same_in_the_api(
    real_db: RealDb, tmp_path: Path
) -> None:
    seed_household(real_db)
    food_id = _ts(real_db, tmp_path, _TS_WRITE)
    async with run(OWNER) as tx:
        store = FoodsStore(tx)
        food = await service.get_food(store, HOUSEHOLD_ID, food_id)
        barcodes = await store.list_barcodes(HOUSEHOLD_ID, food_id)
        aliases = await store.list_aliases(HOUSEHOLD_ID, food_id)
    assert food is not None
    assert (food.name, food.normalized_name, food.brand) == (
        "Greek   Yogurt",
        "greek yogurt",
        "Fage",
    )
    assert (food.grams_per_each, food.calories, food.protein_g, food.fat_g) == (
        170,
        97,
        9,
        None,
    )
    assert food.allergens == ["milk"]
    assert food.usual_amount == UsualAmount(2, "each")
    assert food.off_nutrient_levels == {"sugars": "low"}
    assert food.off_quality is not None
    assert food.off_quality.additives == []
    assert food.off_quality.labels_tags == []
    assert food.off_quality.traces_tags is None
    assert food.off_quality.allergens_tags == ["en:milk"]
    assert (barcodes, aliases) == (["40000000"], ["yoghurt"])


# Numbers that read differently once they are a numeric: 16 and 17 digits, the
# tiniest and largest doubles, a JSON integer beyond 2^53, 1e21 and -0.
ODD_NUMBERS: dict[str, Any] = {
    "grams_per_each": 5e-324,
    "grams_per_ml": 1 / 3,
    "calories": 0.1 + 0.2,
    "protein_g": 1e21,
    "carbs_g": 1e-7,
    "fat_g": -0.0,
    "fiber_g": 123.456789012345678,
    "sugar_g": 340 / 6,
    "saturated_fat_g": 1.7976931348623157e308,
    "alcohol_g": 9007199254740993,
    "caffeine_mg": 1e-300,
    "restock_low_level": 0.1 + 0.7,
}
USUAL = 2 / 3
SERVING = 2**0.5
NUMERIC_COLUMNS = (*ODD_NUMBERS, "usual_amount", "serving_amount")
OFF_KEYS = (
    "calories", "protein_g", "carbs_g", "fat_g", "fiber_g", "sugar_g",
    "saturated_fat_g", "alcohol_g",
)  # fmt: skip

_TS_NUMBERS = """
const { liveFoodsStore } = await import(src + "/db/foods.ts");
const { newFood } = await import(src + "/domain/foods.ts");
const store = liveFoodsStore();
const n = { ...input.n, fat_g: -0 };
const camel = (k) => k.replace(/_([a-z])/g, (_, c) => c.toUpperCase()).replace(/G$/, "G");
const fields = {};
for (const [k, v] of Object.entries(n)) fields[camel(k)] = v;
const serving = { label: "1 cup", amount: input.serving, unit: "g" };
const usualAmount = { amount: input.usual, unit: "g" };
const inserted = await store.insertFood(newFood({
    householdId: input.householdId, kind: "food", name: "TS inserted",
    ...fields, serving, usualAmount,
}));
const blank = await store.insertFood(newFood({
    householdId: input.householdId, kind: "food", name: "TS updated",
}));
await store.updateFoodRow({ ...blank, ...fields, serving, usualAmount });
const off = await store.insertFood(newFood({
    householdId: input.householdId, kind: "food", name: "TS from OFF",
    nutritionSource: "openfoodfacts",
}));
const patch = { serving };
for (const k of input.offKeys) patch[camel(k)] = n[k];
await store.setFoodOffNutrition(input.householdId, off.id, patch);
return [inserted.id, blank.id, off.id];
"""


async def test_a_number_either_server_writes_is_stored_the_same(
    real_db: RealDb, tmp_path: Path
) -> None:
    seed_household(real_db)
    serving = ServingLine("1 cup", SERVING, "g")
    usual = UsualAmount(USUAL, "g")
    inserted = service.new_food(
        HOUSEHOLD_ID,
        "food",
        "API inserted",
        serving=serving,
        usual_amount=usual,
        **ODD_NUMBERS,
    )
    blank = service.new_food(HOUSEHOLD_ID, "food", "API updated")
    off = service.new_food(
        HOUSEHOLD_ID, "food", "API from OFF", nutrition_source="openfoodfacts"
    )
    async with run(OWNER) as tx:
        store = FoodsStore(tx)
        await service.insert_food(store, inserted)
        await service.insert_food(store, blank)
        await service.save_food(
            store,
            replace(blank, serving=serving, usual_amount=usual, **ODD_NUMBERS),
        )
        await service.insert_food(store, off)
        await store.set_food_off_nutrition(
            HOUSEHOLD_ID,
            off.id,
            {"serving": serving, **{k: ODD_NUMBERS[k] for k in OFF_KEYS}},
        )
    ts_ids = _ts(
        real_db,
        tmp_path,
        _TS_NUMBERS,
        n={k: v for k, v in ODD_NUMBERS.items() if k != "fat_g"},
        usual=USUAL,
        serving=SERVING,
        offKeys=list(OFF_KEYS),
    )
    stored = ", ".join(f"{c}::text" for c in NUMERIC_COLUMNS)

    def row(food_id: str) -> dict[str, Any]:
        values = real_db.rows(
            f"select {stored} from public.foods where id = %s",  # noqa: S608 - fixed text
            (food_id,),
        )[0]
        return dict(zip(NUMERIC_COLUMNS, values, strict=True))

    for api_id, ts_id in zip((inserted.id, blank.id, off.id), ts_ids, strict=True):
        assert row(api_id) == row(ts_id)
    # What Postgres makes of TS's float8, written out: 15 significant digits.
    assert row(inserted.id)["calories"] == "0.3"
    assert row(inserted.id)["alcohol_g"] == "9007199254740990"


# ---- the kitchen boundary

KITCHEN_TABLES = (
    "fridge_items",
    "fridge_locations",
    "stock_movements",
    "grocery_lines",
    "grocery_stores",
    "grocery_sections",
)


def test_foods_runs_no_sql_on_the_kitchen_tables() -> None:
    """The foods domain reads and writes the fridge, the ledger and the grocery list
    only through kitchen: no statement in its repository or service names a kitchen
    table (a merge repoints them through ``kitchen.service.repoint_food``)."""
    root = Path(next(iter(foods_pkg.__path__)))
    hits = [
        f"{path.name}: {table}"
        for path in (root / "repository.py", root / "service.py")
        for table in KITCHEN_TABLES
        if re.search(rf"\bpublic\.{table}\b", path.read_text())
    ]
    assert hits == []


# ---- a stored fallback: read with the food, left alone by an edit, never a row


async def test_a_food_reads_the_fallback_columns_its_row_holds(held: RealDb) -> None:
    async with run(OWNER) as tx:
        store = FoodsStore(tx)
        oats = await service.find_food_by_id(store, HOUSEHOLD_ID, HELD_OATS)
        eggs = await service.find_food_by_id(store, HOUSEHOLD_ID, HELD_EGGS)
    assert (oats.fallback_product_id, oats.fallback_off_code) == (HELD_QUAKER, None)
    assert oats.fallback_off is None
    assert (eggs.fallback_product_id, eggs.fallback_off_code) == (None, EGG_CODE)
    assert eggs.fallback_off is not None
    assert eggs.fallback_off["per_100"]["calories"] == 143


async def test_a_new_food_has_no_fallback_and_the_new_flags_off(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    food = service.new_food(HOUSEHOLD_ID, "food", "Rice")
    async with run(OWNER) as tx:
        await service.insert_food(FoodsStore(tx), food)
    assert real_db.rows(
        "select fallback_product_id, fallback_off_code, fallback_off, concept, "
        "concept_source, ai_made, quick_logged from public.foods where id = %s",
        (food.id,),
    ) == [(None, None, None, None, None, False, False)]


async def test_an_edit_that_writes_the_whole_row_keeps_the_stored_fallback(
    held: RealDb,
) -> None:
    before = held.rows(
        "select fallback_product_id::text, fallback_off_code, fallback_off::text "
        "from public.foods where id in (%s, %s) order by id",
        (HELD_OATS, HELD_EGGS),
    )
    async with run(OWNER) as tx:
        store = FoodsStore(tx)
        for food_id in (HELD_OATS, HELD_EGGS):
            food = await service.find_food_by_id(store, HOUSEHOLD_ID, food_id)
            await service.write_food(store, replace(food, brand="Edited", calories=1))
    assert held.rows(
        "select brand, calories from public.foods where id in (%s, %s) order by id",
        (HELD_OATS, HELD_EGGS),
    ) == [("Edited", 1), ("Edited", 1)]
    assert (
        held.rows(
            "select fallback_product_id::text, fallback_off_code, fallback_off::text "
            "from public.foods where id in (%s, %s) order by id",
            (HELD_OATS, HELD_EGGS),
        )
        == before
    )
    assert any(row != (None, None, None) for row in before)
    async with run(OWNER) as tx:
        store = FoodsStore(tx)
        oats = await service.find_food_by_id(store, HOUSEHOLD_ID, HELD_OATS)
        eggs = await service.find_food_by_id(store, HOUSEHOLD_ID, HELD_EGGS)
    assert (oats.fallback_product_id, oats.fallback_off_code) == (HELD_QUAKER, None)
    assert (eggs.fallback_product_id, eggs.fallback_off_code) == (None, EGG_CODE)


async def test_foods_by_id_read_the_fallback_product_they_were_not_asked_for(
    held: RealDb,
) -> None:
    async with run(OWNER) as tx:
        found = await service.effective_foods_by_ids(
            FoodsStore(tx), HOUSEHOLD_ID, [HELD_OATS, HELD_EGGS]
        )
    assert set(found) == {HELD_OATS, HELD_EGGS}
    assert (found[HELD_OATS].source, found[HELD_OATS].food.calories) == (
        "fallback",
        379,
    )
    assert found[HELD_OATS].product is None
    assert (found[HELD_EGGS].source, found[HELD_EGGS].food.calories) == (
        "fallback",
        143,
    )


async def test_a_fallback_product_archived_since_leaves_the_food_its_own_columns(
    held: RealDb,
) -> None:
    held.execute(
        "update public.foods set archived_at = now() where id = %s", (HELD_QUAKER,)
    )
    async with run(OWNER) as tx:
        found = await service.effective_foods_by_ids(
            FoodsStore(tx), HOUSEHOLD_ID, [HELD_OATS]
        )
    assert (found[HELD_OATS].source, found[HELD_OATS].food.calories) == ("own", None)
    held.execute("delete from public.foods where id = %s", (HELD_QUAKER,))
    assert (
        held.scalar(
            "select fallback_product_id from public.foods where id = %s", (HELD_OATS,)
        )
        is None
    )
    async with run(OWNER) as tx:
        gone = await service.effective_foods_by_ids(
            FoodsStore(tx), HOUSEHOLD_ID, [HELD_OATS]
        )
    assert gone[HELD_OATS].food.calories is None


async def test_an_open_food_facts_fallback_makes_no_household_row(
    held: RealDb,
) -> None:
    # A food made from a scan of another code is found by it, as it always was.
    held.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "off_source_id) values (%s, %s, 'food', 'Scanned', 'scanned', %s)",
        (service.new_id(), HOUSEHOLD_ID, "5000000000017"),
    )
    foods = held.scalar("select count(*) from public.foods")
    async with run(OWNER) as tx:
        store = FoodsStore(tx)
        found = await store.get_by_off_source_id(HOUSEHOLD_ID, "5000000000017")
        assert found is not None
        assert await store.get_by_off_source_id(HOUSEHOLD_ID, EGG_CODE) is None
        names = {food.name for food in await service.list_foods(store, HOUSEHOLD_ID)}
    assert "Free Range Eggs" not in names
    assert held.scalar("select count(*) from public.foods") == foods
    assert (
        held.scalar(
            "select count(*) from public.food_barcodes where barcode = %s", (EGG_CODE,)
        )
        == 0
    )
