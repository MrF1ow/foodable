"""SQL for ``meals`` and ``meal_items`` (``db/nutrition.ts``), run as the caller
(row level security applies).

Rows come back in ``json_agg``'s shape (``Tx.rows``): timestamps as ISO text,
numerics as JSON numbers, as the Bun adapter reads them.
"""

from collections.abc import Sequence
from typing import Any

from psycopg import sql

from foodable_api.core.db import Tx, failing_as

MEAL_ITEM_COLS = (
    "id",
    "meal_id",
    "user_id",
    "household_id",
    "food_id",
    "recipe_id",
    "label",
    "amount",
    "unit",
    "grams",
    "portions",
    "recipe_version",
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
    "caffeine_mg",
    "sort_order",
    "created_at",
)
_ITEM_SELECT = sql.SQL(", ").join(sql.Identifier(c) for c in MEAL_ITEM_COLS)
_ITEM_WRITE = MEAL_ITEM_COLS[:-1]

MEAL_TOTAL_FIELDS = (
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
    "caffeine_mg",
)

_MEAL_INSERT = (
    "id",
    "user_id",
    "description",
    "meal_type",
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
    "caffeine_mg",
    "servings",
    "logged_at",
    "notes",
    "idempotency_key",
    "log_batch_id",
)


async def by_key(
    tx: Tx, user_id: str, key: str, context: str = "look up meal"
) -> dict[str, Any] | None:
    """The meal an idempotency key already wrote; ``context`` names the lookup in
    an error (``look up meal``, or ``resolve idempotent meal`` after a race)."""
    with failing_as(context):
        return await tx.maybe_one(
            "select * from public.meals where user_id = %s and idempotency_key = %s",
            (user_id, key),
            context,
        )


async def insert(tx: Tx, row: dict[str, Any]) -> dict[str, Any]:
    with failing_as("insert meal"):
        return await tx.one(
            sql.SQL(
                "insert into public.meals ({cols}) values ({vals}) returning *"
            ).format(
                cols=sql.SQL(", ").join(sql.Identifier(c) for c in _MEAL_INSERT),
                vals=sql.SQL(", ").join(sql.Placeholder() for _ in _MEAL_INSERT),
            ),
            tuple(row[c] for c in _MEAL_INSERT),
            "insert meal",
        )


async def items_of(
    tx: Tx, user_id: str, meal_ids: Sequence[str]
) -> list[dict[str, Any]]:
    """The items of the meals, by ``sort_order`` (``listMealItemsInTx``)."""
    if not meal_ids:
        return []
    with failing_as("list meal items"):
        return await tx.rows(
            sql.SQL(
                "select {cols} from public.meal_items where user_id = %s "
                "and meal_id = any(%s::uuid[]) order by sort_order asc"
            ).format(cols=_ITEM_SELECT),
            (user_id, list(meal_ids)),
        )


async def attach_items(
    tx: Tx, user_id: str, meals: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Each meal with its ``items`` (``attachMealItems``)."""
    items = await items_of(tx, user_id, [m["id"] for m in meals])
    by_meal: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        by_meal.setdefault(item["meal_id"], []).append(item)
    for meal in meals:
        meal["items"] = by_meal.get(meal["id"], [])
    return meals


async def replace_items(
    tx: Tx, user_id: str, meal_id: str, items: Sequence[dict[str, Any]], new_id: Any
) -> list[dict[str, Any]]:
    """Delete the meal's items, then insert ``items`` one by one, each with a new
    id (``replaceMealItemsInTx``).

    Before any item is written, the recipes the items name and then their foods
    are key-share locked, each by id (what the foreign keys take, in the api's lock
    order: a recipe before a food), so a recipe delete or a food merge is waited
    for up front instead of crossed item by item. A recipe or food deleted while
    this waited is left off its item, as the delete's ``on delete set null`` would
    have left it had the meal been logged just before."""
    recipe_ids = sorted({str(i["recipe_id"]) for i in items if i.get("recipe_id")})
    food_ids = sorted({str(i["food_id"]) for i in items if i.get("food_id")})
    live: set[str] = set()
    with failing_as("replace meal items"):
        if recipe_ids:
            got = await tx.rows(
                "select id::text as id from public.recipes "
                "where id = any(%s::uuid[]) order by id for key share",
                (recipe_ids,),
            )
            live.update(str(r["id"]).lower() for r in got)
        if food_ids:
            got = await tx.rows(
                "select id::text as id from public.foods "
                "where id = any(%s::uuid[]) order by id for key share",
                (food_ids,),
            )
            live.update(str(r["id"]).lower() for r in got)
        await tx.execute(
            "delete from public.meal_items where user_id = %s and meal_id = %s",
            (user_id, meal_id),
        )
    inserted: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        row = {
            **item,
            **{
                ref: None
                for ref in ("recipe_id", "food_id")
                if item.get(ref) and str(item[ref]).lower() not in live
            },
            "id": new_id(),
            "meal_id": meal_id,
            "user_id": user_id,
            "sort_order": item.get("sort_order")
            if item.get("sort_order") is not None
            else index,
        }
        with failing_as("insert meal items"):
            inserted.append(
                await tx.one(
                    sql.SQL(
                        "insert into public.meal_items ({cols}) values ({vals}) "
                        "returning {ret}"
                    ).format(
                        cols=sql.SQL(", ").join(sql.Identifier(c) for c in _ITEM_WRITE),
                        vals=sql.SQL(", ").join(sql.Placeholder() for _ in _ITEM_WRITE),
                        ret=_ITEM_SELECT,
                    ),
                    tuple(row.get(c) for c in _ITEM_WRITE),
                    "insert meal items",
                )
            )
    inserted.sort(key=lambda r: r["sort_order"])
    return inserted


async def by_id(
    tx: Tx, user_id: str, meal_id: str, context: str = "get meal"
) -> dict[str, Any] | None:
    with failing_as(context):
        return await tx.maybe_one(
            "select * from public.meals where id = %s and user_id = %s",
            (meal_id, user_id),
            context,
        )


async def in_window(
    tx: Tx, user_id: str, start_iso: str, end_iso: str
) -> list[dict[str, Any]]:
    """A person's meals with ``start <= logged_at < end``, oldest first."""
    with failing_as("get meals"):
        return await tx.rows(
            "select * from public.meals where user_id = %s "
            "and logged_at >= %s and logged_at < %s order by logged_at asc",
            (user_id, start_iso, end_iso),
        )


async def totals_in_window(
    tx: Tx, user_id: str, start_iso: str, end_iso: str
) -> list[dict[str, Any]]:
    """The nutrient columns of the meals in ``[start, end)``, oldest first, as
    ``sumMeals`` adds them."""
    with failing_as("get meals"):
        return await tx.rows(
            "select calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g, alcohol_g, "
            "caffeine_mg from public.meals where user_id = %s and logged_at >= %s "
            "and logged_at < %s order by logged_at asc",
            (user_id, start_iso, end_iso),
        )


async def count(tx: Tx, user_id: str) -> int:
    with failing_as("count meals"):
        found = await tx.rows(
            "select count(*)::int as count from public.meals where user_id = %s",
            (user_id,),
        )
    return int(found[0]["count"]) if found else 0


async def existing_keys(tx: Tx, user_id: str, keys: Sequence[str]) -> set[str]:
    if not keys:
        return set()
    with failing_as("check existing meals"):
        found = await tx.rows(
            "select idempotency_key from public.meals where user_id = %s "
            "and idempotency_key = any(%s::text[])",
            (user_id, list(keys)),
        )
    return {r["idempotency_key"] for r in found if r["idempotency_key"] is not None}


async def existing_ids(tx: Tx, user_id: str, ids: Sequence[str]) -> set[str]:
    """The ids among ``ids`` (uuids already) of meals this person has."""
    if not ids:
        return set()
    with failing_as("check existing meals"):
        found = await tx.rows(
            "select id from public.meals where user_id = %s and id = any(%s::uuid[])",
            (user_id, list(ids)),
        )
    return {str(r["id"]).lower() for r in found}


def escape_like(text: str) -> str:
    """``escapeLikePattern``: ``\\``, ``%`` and ``_`` taken literally."""
    return "".join("\\" + c if c in "\\%_" else c for c in text)


async def search(
    tx: Tx,
    user_id: str,
    tokens: Sequence[str],
    column: str,
    limit: int,
    since_iso: str | None,
    before_iso: str | None = None,
) -> list[dict[str, Any]]:
    """Meals whose ``column`` (``description`` or ``notes``) contains every token,
    newest first (``searchMealsQuery``), logged at or after ``since_iso`` and
    before ``before_iso`` when given."""
    conditions: list[sql.Composable] = [sql.SQL("user_id = %s")]
    params: list[Any] = [user_id]
    if since_iso:
        conditions.append(sql.SQL("logged_at >= %s"))
        params.append(since_iso)
    if before_iso:
        conditions.append(sql.SQL("logged_at < %s"))
        params.append(before_iso)
    for token in tokens:
        conditions.append(sql.SQL("{} ilike %s").format(sql.Identifier(column)))
        params.append(f"%{escape_like(token)}%")
    params.append(limit)
    with failing_as("search meals"):
        return await tx.rows(
            sql.SQL(
                "select * from public.meals where {where} "
                "order by logged_at desc limit %s"
            ).format(where=sql.SQL(" and ").join(conditions)),
            tuple(params),
        )


async def lock_one(tx: Tx, user_id: str, meal_id: str) -> dict[str, Any] | None:
    """The person's meal, locked ``for update`` until the transaction ends."""
    with failing_as("lock meal"):
        return await tx.maybe_one(
            "select * from public.meals where id = %s and user_id = %s for update",
            (meal_id, user_id),
            "lock meal",
        )


async def lock_batch(tx: Tx, user_id: str, batch_id: str) -> list[dict[str, Any]]:
    """Every meal of the person's ``log_batch_id``, locked ``for update`` by one
    statement in id order: an order no edit can change, so concurrent deletes of
    one batch take its rows in the same order, wait on each other and never
    deadlock. The caller sorts them by time."""
    with failing_as("lock meals"):
        return await tx.rows(
            "select * from public.meals where user_id = %s and log_batch_id = %s "
            "order by id asc for update",
            (user_id, batch_id),
        )


async def delete_ids(tx: Tx, user_id: str, ids: Sequence[str]) -> int:
    """Delete exactly these meals of the person; how many went."""
    if not ids:
        return 0
    with failing_as("delete meals"):
        gone = await tx.rows(
            "delete from public.meals where user_id = %s and id = any(%s::uuid[]) "
            "returning id",
            (user_id, list(ids)),
        )
    return len(gone)


async def batch_meals(tx: Tx, user_id: str, batch_id: str) -> list[dict[str, Any]]:
    """Every meal of the person with this ``log_batch_id``, oldest first."""
    with failing_as("get batch meals"):
        return await tx.rows(
            "select * from public.meals where user_id = %s and log_batch_id = %s "
            "order by logged_at asc, id asc",
            (user_id, batch_id),
        )


async def batch_times(
    tx: Tx, user_id: str, batch_ids: Sequence[str]
) -> list[dict[str, Any]]:
    """``(log_batch_id, logged_at)`` of the person's meals in these batches."""
    if not batch_ids:
        return []
    with failing_as("get batch times"):
        return await tx.rows(
            "select log_batch_id, logged_at from public.meals where user_id = %s "
            "and log_batch_id = any(%s::uuid[])",
            (user_id, list(batch_ids)),
        )


async def update(
    tx: Tx, user_id: str, meal_id: str, patch: dict[str, Any]
) -> dict[str, Any]:
    with failing_as("update meal"):
        query = sql.SQL(
            "update public.meals set {sets} where id = %s and user_id = %s returning *"
        ).format(
            sets=sql.SQL(", ").join(
                sql.SQL("{} = %s").format(sql.Identifier(c)) for c in patch
            )
        )
        return await tx.one(query, (*patch.values(), meal_id, user_id), "update meal")


async def delete_person_meals(tx: Tx, user_id: str) -> None:
    """Every meal of a person; their items go with them (``on delete cascade``)."""
    with failing_as("delete meals"):
        await tx.execute("delete from public.meals where user_id = %s", (user_id,))


async def all_meals(tx: Tx, user_id: str) -> list[dict[str, Any]]:
    """Every meal, oldest first (``getAllMeals``)."""
    with failing_as("get meals"):
        return await tx.rows(
            "select * from public.meals where user_id = %s "
            "order by logged_at asc, id asc",
            (user_id,),
        )


async def all_meal_items(tx: Tx, user_id: str) -> list[dict[str, Any]]:
    """Every meal item (``getAllMealItems``)."""
    with failing_as("get meal items"):
        return await tx.rows(
            sql.SQL(
                "select {cols} from public.meal_items where user_id = %s "
                "order by meal_id asc, sort_order asc, id asc"
            ).format(cols=_ITEM_SELECT),
            (user_id,),
        )


# ---- export archives (``db/exports.ts``)

_PUT_ARCHIVE = (
    "insert into public.export_archives (user_id, archive, expires_at) "
    "values (%s, %s, %s::timestamptz) on conflict (user_id) do update "
    "set archive = excluded.archive, created_at = now(), "
    "expires_at = excluded.expires_at"
)


async def put_archive(tx: Tx, user_id: str, archive: bytes, expires_at: str) -> None:
    """One row per person: this export overwrites the last."""
    await tx.execute(_PUT_ARCHIVE, (user_id, archive, expires_at))


async def is_member(tx: Tx, household_id: str, user_id: str) -> bool:
    found = await tx.maybe_one(
        "select 1 as ok from public.household_members "
        "where household_id = %s and user_id = %s",
        (household_id, user_id),
        "load household member",
    )
    return found is not None


async def read_archive(tx: Tx, user_id: str) -> bytes | None:
    """The person's archive while it is live, as raw bytes."""
    found = await tx.fetch(
        "select archive from public.export_archives "
        "where user_id = %s and expires_at > now()",
        (user_id,),
    )
    return bytes(found[0]["archive"]) if found else None


async def sweep_archives(tx: Tx) -> None:
    await tx.execute("delete from public.export_archives where expires_at < now()")


async def logged_at_between(
    tx: Tx, user_id: str, start_iso: str, end_iso: str
) -> list[str]:
    """When each of a person's meals in ``[start, end)`` was logged (the streak's
    dates, ``getMealLoggedLocalDatesInRange``)."""
    with failing_as("list meal log dates"):
        found = await tx.rows(
            "select logged_at from public.meals where user_id = %s "
            "and logged_at >= %s and logged_at < %s",
            (user_id, start_iso, end_iso),
        )
    return [str(r["logged_at"]) for r in found]
