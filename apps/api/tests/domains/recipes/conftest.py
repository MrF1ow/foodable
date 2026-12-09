"""The recipes domain's fixtures: the kitchen's seeded household (foods, a fridge, a
store) and its twin databases, and one step language both servers run, so a
sequence split between them can be held to TypeScript's own rows."""

from datetime import timedelta
from pathlib import Path
from typing import Any

import psycopg

from foodable_api.core import clock
from foodable_api.core.actor import UserActor
from foodable_api.domains.recipes import service
from tests.core.conftest import HOUSEHOLD_ID, OWNER_ID, RealDb
from tests.domains.kitchen.conftest import (
    DAIRY,
    FRIDGE,
    STORE,
    Twins,
    fresh_flag_cache,
    kitchen,
    migrated_core_template,
    real_db,
    real_db_name,
    twins,
)
from tests.support.ts_server import run_ts, user_actor

__all__ = [
    "Twins",
    "fresh_flag_cache",
    "kitchen",
    "migrated_core_template",
    "real_db",
    "real_db_name",
    "twins",
]

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)


def plan_day(days_ahead: int = 2) -> str:
    """A day ``days_ahead`` after today on the test's clock (pinned by
    ``tests/conftest.py`` to the day TypeScript's answers were recorded)."""
    return (clock.now().date() + timedelta(days=days_ahead)).isoformat()


def today() -> str:
    return clock.now().date().isoformat()


# ---- one step language, run by either server

TS_STEPS = """
const R = await import(src + "/domain/recipes.ts");
const V = await import(src + "/domain/recipe-variants.ts");
const P = await import(src + "/domain/plan.ts");
const { liveRecipesStore, liveRecipeVariantsStore } = await import(src + "/db/recipes.ts");
const { liveRecipePlansStore, planTransaction } = await import(src + "/db/plans.ts");
const { liveFoodsStore } = await import(src + "/db/foods.ts");
const recipes = liveRecipesStore();
const variants = liveRecipeVariantsStore();
const plans = liveRecipePlansStore();
const foods = liveFoodsStore();
const h = input.householdId;
const recipeNamed = async (name) =>
    (await recipes.listRecipes(h)).find((r) => r.name === name);
const out = [];
for (const s of input.steps) {
    try {
        if (s.op === "create") {
            await R.createRecipe(recipes, {
                householdId: h, creatorId: input.userId, name: s.name,
                yieldPortions: s.yield, tags: s.tags ?? [],
            });
        } else if (s.op === "add") {
            const r = await recipeNamed(s.recipe);
            await R.addRecipeIngredientById(recipes, foods, {
                householdId: h, recipeId: r.id, foodId: s.food,
                amount: s.amount, unit: s.unit,
            });
        } else if (s.op === "portion") {
            const r = await recipeNamed(s.recipe);
            await R.setPersonPortion(recipes, {
                householdId: h, recipeId: r.id, userId: input.userId,
                portionCount: s.portions,
            });
        } else if (s.op === "variant") {
            const r = await recipeNamed(s.recipe);
            const line = (await recipes.listIngredients(h, r.id))
                .find((i) => i.foodId === s.food);
            await V.setRecipeVariant(recipes, foods, variants, {
                householdId: h, recipeId: r.id, userId: input.userId,
                action: s.action, ingredientId: line.id,
                amount: s.amount, unit: s.unit,
            });
        } else if (s.op === "plan") {
            const r = await recipeNamed(s.recipe);
            await P.planRecipe(plans, {
                householdId: h, recipeId: r.id, recipeName: r.name,
                recipeIsDraft: false, recipeYield: r.yieldPortions,
                date: s.date, slot: s.slot, servings: s.servings ?? null,
                repeat: s.repeat ?? null, memberIds: [], today: s.today,
                createdBy: input.userId,
            }, { transaction: planTransaction("plan-recipe", h) });
        } else if (s.op === "import") {
            await R.importRecipeFromText(recipes, foods, {
                householdId: h, creatorId: input.userId, text: s.text,
                name: s.name, yieldPortions: s.yield,
                ingredients: s.lines.map((l) => ({
                    name: l.name, amount: l.amount, unit: l.unit, foodId: l.food,
                })),
            }, { lookup: async () => null });
        }
        out.push("ok");
    } catch (err) {
        out.push(err instanceof Error ? err.message : String(err));
    }
}
return out;
"""


def ts_steps(
    urls: tuple[str, str], tmp_path: Path, steps: list[dict[str, Any]]
) -> list[str]:
    return run_ts(
        urls[0],
        urls[1],
        tmp_path,
        TS_STEPS,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        userId=OWNER_ID,
        fridge=FRIDGE,
        store=STORE,
        section=DAIRY,
        steps=steps,
    )


async def _named(db: service.Db, name: str, verification: str = "verified") -> Any:
    found = [
        r for r in await db.list_recipes(HOUSEHOLD_ID, verification) if r.name == name
    ]
    return found[0]


async def api_step(step: dict[str, Any]) -> str:
    """One step through the api's service, as the household's owner."""
    db = service.Db(OWNER)
    h = HOUSEHOLD_ID
    try:
        match step["op"]:
            case "create":
                await service.create_recipe(
                    db,
                    household_id=h,
                    creator_id=OWNER_ID,
                    name=step["name"],
                    yield_portions=step["yield"],
                    tags=step.get("tags", []),
                )
            case "add":
                r = await _named(db, step["recipe"])
                await service.add_ingredient_by_id(
                    db, h, r.id, step["food"], amount=step["amount"], unit=step["unit"]
                )
            case "portion":
                r = await _named(db, step["recipe"])
                await service.set_person_portion(
                    db, h, r.id, OWNER_ID, step["portions"]
                )
            case "variant":
                r = await _named(db, step["recipe"])
                line = next(
                    i
                    for i in await db.list_ingredients(h, r.id)
                    if i.food_id == step["food"]
                )
                await service.set_recipe_variant(
                    db,
                    household_id=h,
                    recipe_id=r.id,
                    user_id=OWNER_ID,
                    action=step["action"],
                    ingredient_id=line.id,
                    amount=step["amount"],
                    unit=step["unit"],
                )
            case "plan":
                r = await _named(db, step["recipe"])
                await service.plan_recipe(
                    service.PlanStore(db),
                    household_id=h,
                    recipe_id=r.id,
                    recipe_name=r.name,
                    recipe_is_draft=False,
                    recipe_yield=r.yield_portions,
                    day=step["date"],
                    slot=step["slot"],
                    servings=step.get("servings"),
                    repeat=step.get("repeat"),
                    days=None,
                    member_ids=[],
                    member_portions=None,
                    today=step["today"],
                    created_by=OWNER_ID,
                    transaction=service.plan_transaction(db, "plan-recipe", h),
                )
            case "import":
                await service.import_recipe_from_text(
                    OWNER,
                    household_id=h,
                    creator_id=OWNER_ID,
                    text=step["text"],
                    name=step["name"],
                    yield_portions=step["yield"],
                    lines=[
                        service.ImportLine(
                            name=line["name"],
                            amount=line["amount"],
                            unit=line["unit"],
                            food_id=line["food"],
                        )
                        for line in step["lines"]
                    ],
                )
            case other:
                raise AssertionError(f"unknown step {other}")
    except service.ApiError as err:
        return str(err.detail)
    return "ok"


def recipe_rows(url: str) -> dict[str, list[tuple[Any, ...]]]:
    """The household's recipes and everything hung on them, as both servers must
    leave them: no ids or times, every reference by name; a draft's expiry as the
    whole days after it was made. A food is named, as an import makes new ones."""
    q = {
        "recipes": "select name, yield_portions::float8, verification, tags, "
        "creator_id::text, "
        "case when draft_expires_at is null then null else "
        "round(extract(epoch from draft_expires_at - created_at) / 86400) end "
        "from public.recipes where household_id = %(h)s order by 1",
        "ingredients": "select r.name, i.display_name, i.amount::float8, i.unit, "
        "(select f.name from public.foods f where f.id = i.food_id), i.sort_order, i.note from public.recipe_ingredients i "
        "join public.recipes r on r.id = i.recipe_id "
        "where i.household_id = %(h)s order by 1, 6",
        "portions": "select r.name, p.user_id::text, p.portion_count::float8 "
        "from public.recipe_portions p join public.recipes r on r.id = p.recipe_id "
        "where p.household_id = %(h)s order by 1, 2",
        "versions": "select r.name, o.user_id::text, i.display_name, o.action, "
        "o.amount::float8, o.unit, (select f.name from public.foods f where f.id = o.food_id), "
        "o.display_name "
        "from public.recipe_variant_overrides o "
        "join public.recipes r on r.id = o.recipe_id "
        "left join public.recipe_ingredients i on i.id = o.ingredient_id "
        "where o.household_id = %(h)s order by 1, 2, 3",
        "plans": "select r.name, p.date::text, p.slot, p.servings::float8, "
        "p.member_ids::text[], p.created_by::text from public.recipe_plans p "
        "join public.recipes r on r.id = p.recipe_id "
        "where p.household_id = %(h)s order by 2, 3, 1",
        "imports": "select r.name, m.source_kind, m.source_url, m.source_text "
        "from public.recipe_imports m join public.recipes r on r.id = m.recipe_id "
        "where m.household_id = %(h)s order by 1",
    }
    with psycopg.connect(url, autocommit=True) as conn:
        return {
            k: [tuple(r) for r in conn.execute(sql, {"h": HOUSEHOLD_ID}).fetchall()]  # pyright: ignore[reportArgumentType]
            for k, sql in q.items()
        }


def real_rows(real: RealDb) -> dict[str, list[tuple[Any, ...]]]:
    return recipe_rows(real.owner_url)
