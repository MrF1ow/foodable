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
    "typed_totals",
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


async def item_counts(tx: Tx, user_id: str, meal_ids: Sequence[str]) -> dict[str, int]:
    """How many items each of the person's meals holds, by meal id. A meal with none
    is left out."""
    if not meal_ids:
        return {}
    with failing_as("count meal items"):
        rows = await tx.rows(
            "select meal_id::text as meal_id, count(*)::int as items "
            "from public.meal_items where user_id = %s "
            "and meal_id = any(%s::uuid[]) group by meal_id",
            (user_id, list(meal_ids)),
        )
    return {str(r["meal_id"]): int(r["items"]) for r in rows}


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
            "typed_totals": bool(item.get("typed_totals")),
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
    tx: Tx, user_id: str, meal_id: str, context: str = "get meal", *, lock: bool = False
) -> dict[str, Any] | None:
    """The person's meal; with ``lock``, ``for update`` until the transaction ends (a
    meal is then read as the write before it left it)."""
    with failing_as(context):
        return await tx.maybe_one(
            "select * from public.meals where id = %s and user_id = %s for update"
            if lock
            else "select * from public.meals where id = %s and user_id = %s",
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


async def meals_by_keys(
    tx: Tx, user_id: str, keys: Sequence[str]
) -> list[dict[str, Any]]:
    """The person's meals these idempotency keys wrote, oldest first."""
    if not keys:
        return []
    with failing_as("get meals by key"):
        return await tx.rows(
            "select * from public.meals where user_id = %s "
            "and idempotency_key = any(%s::text[]) order by logged_at asc, id asc",
            (user_id, list(keys)),
        )


async def member_timezones(tx: Tx, household_id: str) -> list[tuple[str, str | None]]:
    """Each current member's stored zone (``None`` when they set none). Postgres
    never parses it: a person's days are read in the zone the api resolves
    (``validate_tz``), which Postgres reads differently (``+12:00``) or not at all
    (an ICU alias such as ``US/Pacific-New``)."""
    with failing_as("list member zones"):
        found = await tx.rows(
            "select hm.user_id::text as user_id, p.timezone "
            "from public.household_members hm "
            "left join public.profiles p on p.user_id = hm.user_id "
            "where hm.household_id = %s::uuid order by hm.user_id",
            (household_id,),
        )
    return [
        (str(r["user_id"]), None if r["timezone"] is None else str(r["timezone"]))
        for r in found
    ]


async def recipe_meals_between(
    tx: Tx, household_id: str, windows: Sequence[tuple[str, str, str]]
) -> list[dict[str, Any]]:
    """One row per recipe item of a member's meal logged inside that member's own
    window ``(user_id, from, to)`` (UTC instants, ``from`` included, ``to`` not;
    the start of their first local day to the start of the one after the last):
    only the recipe item's own columns and the meal's ``logged_at``, never another
    member's other foods. A recipe that is gone (the item's ``recipe_id`` is null)
    or is now a draft is skipped."""
    if not windows:
        return []
    with failing_as("get upcoming recipe meals"):
        return await tx.rows(
            "select m.id::text as meal_id, m.user_id::text as owner_id, "
            "mi.recipe_id::text as recipe_id, mi.recipe_version, "
            "m.logged_at, m.meal_type, mi.portions "
            "from unnest(%s::uuid[], %s::timestamptz[], %s::timestamptz[]) "
            "as w(user_id, lo, hi) "
            "join public.meals m on m.user_id = w.user_id "
            "and m.logged_at >= w.lo and m.logged_at < w.hi "
            "join public.meal_items mi on mi.meal_id = m.id and mi.user_id = m.user_id "
            "join public.recipes r on r.id = mi.recipe_id "
            "and r.household_id = %s::uuid and r.verification <> 'unverified' "
            "where mi.recipe_id is not null and mi.portions is not null "
            "order by m.id asc, mi.sort_order asc",
            (
                [w[0] for w in windows],
                [w[1] for w in windows],
                [w[2] for w in windows],
                household_id,
            ),
        )


async def meal_holds_recipe(
    tx: Tx, household_id: str, meal_id: str, recipe_id: str
) -> bool:
    """Whether the meal has a recipe item of this recipe, written in this household."""
    with failing_as("check a meal holds a recipe"):
        found = await tx.rows(
            "select 1 as found from public.meal_items "
            "where household_id = %s::uuid and meal_id = %s::uuid "
            "and recipe_id = %s::uuid limit 1",
            (household_id, meal_id, recipe_id),
        )
    return bool(found)


async def lock_future_recipe_meals(
    tx: Tx, recipe_ids: Sequence[str], since: Sequence[tuple[str, str]]
) -> list[str]:
    """The ids of meals that hold an item of one of these recipes (one whose totals
    nobody typed) and were logged at or after their owner's ``since``
    (``(user_id, instant)``: the start of that member's today, in their own zone),
    locked ``for update`` in id order."""
    if not recipe_ids or not since:
        return []
    with failing_as("lock recipe meals"):
        found = await tx.rows(
            "select m.id::text as id "
            "from unnest(%s::uuid[], %s::timestamptz[]) as w(user_id, since) "
            "join public.meals m on m.user_id = w.user_id and m.logged_at >= w.since "
            "where exists (select 1 from public.meal_items mi "
            "where mi.meal_id = m.id and mi.user_id = m.user_id "
            "and mi.recipe_id = any(%s::uuid[]) and mi.portions is not null "
            "and not mi.typed_totals "
            ") order by m.id asc for update of m",
            ([w[0] for w in since], [w[1] for w in since], list(recipe_ids)),
        )
    return [str(r["id"]) for r in found]


async def recipe_items_of_meals(
    tx: Tx, meal_ids: Sequence[str], recipe_ids: Sequence[str]
) -> list[dict[str, Any]]:
    """The items of these recipes in these meals, in meal id then line order, leaving
    out an item whose totals a person typed (``typed_totals``): a recipe's change
    never rewrites those."""
    if not meal_ids or not recipe_ids:
        return []
    with failing_as("list recipe items"):
        return await tx.rows(
            sql.SQL(
                "select {cols} from public.meal_items where meal_id = any(%s::uuid[]) "
                "and recipe_id = any(%s::uuid[]) and portions is not null "
                "and not typed_totals "
                "order by meal_id asc, sort_order asc, id asc"
            ).format(cols=_ITEM_SELECT),
            (list(meal_ids), list(recipe_ids)),
        )


async def update_item_figures(
    tx: Tx, item_id: str, user_id: str, figures: dict[str, Any]
) -> None:
    """Rewrite a stored item's nutrient columns."""
    with failing_as("update meal item"):
        await tx.execute(
            sql.SQL(
                "update public.meal_items set {sets} where id = %s and user_id = %s"
            ).format(
                sets=sql.SQL(", ").join(
                    sql.SQL("{} = %s").format(sql.Identifier(c)) for c in figures
                )
            ),
            (*figures.values(), item_id, user_id),
        )
