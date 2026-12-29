"""SQL for the kitchen's tables, run as the caller (row level security applies).

The fridge (``fridge_locations``, ``fridge_items``), the stock ledger
(``stock_movements``), the grocery list (``grocery_lines``) and the stores and their
sections (``grocery_stores``, ``grocery_sections``), as ``db/fridge.ts``,
``db/stock.ts``, ``db/grocery.ts`` and ``db/grocery-stores.ts`` read and write them.
Reads keep the TypeScript ordering, so rows come back in one order on either server.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, LiteralString

from psycopg import sql

from foodable_api.core import clock
from foodable_api.core.db import Tx, failing_as
from foodable_api.core.dismissals import (
    cleanup_for_fridge_location,
    cleanup_for_subject,
)
from foodable_api.core.ids import is_pg_uuid
from foodable_api.domains.profile.service import js_iso

type Row = dict[str, Any]

LOCATION_COLS = "id::text as id, household_id::text as household_id, name, sort_order"
ITEM_COLS = (
    "id::text as id, household_id::text as household_id, "
    "location_id::text as location_id, kind, display_name, amount, unit, "
    "food_id::text as food_id, purchased_on::text as purchased_on, "
    "opened_on::text as opened_on, expires_on::text as expires_on"
)
MOVEMENT_COLS = (
    "id::text as id, household_id::text as household_id, food_id::text as food_id, "
    "fridge_item_id::text as fridge_item_id, delta, unit, reason, "
    "grocery_line_id::text as grocery_line_id, recipe_id::text as recipe_id, "
    "meal_id::text as meal_id, actor_user_id::text as actor_user_id, created_at"
)


# ---- fridge locations


async def list_locations(tx: Tx, household_id: str) -> list[Row]:
    with failing_as("list fridge locations"):
        return await tx.rows(
            f"select {LOCATION_COLS} from public.fridge_locations "  # noqa: S608 - fixed text
            "where household_id = %s order by sort_order asc, name asc",
            (household_id,),
        )


async def insert_location(tx: Tx, row: Row) -> Row:
    with failing_as("add fridge location"):
        return await tx.one(
            "insert into public.fridge_locations (id, household_id, name, sort_order) "  # noqa: S608 - fixed text
            f"values (%s, %s, %s, %s) returning {LOCATION_COLS}",
            (row["id"], row["household_id"], row["name"], row["sort_order"]),
            "add fridge location",
        )


async def delete_location(tx: Tx, household_id: str, location_id: str) -> bool:
    with failing_as("delete fridge location"):
        await cleanup_for_fridge_location(tx, household_id, location_id)
        gone = await tx.rows(
            "delete from public.fridge_locations "
            "where id = %s and household_id = %s returning id",
            (location_id, household_id),
        )
        return len(gone) > 0


# ---- fridge items


async def list_items(tx: Tx, household_id: str) -> list[Row]:
    """Oldest first, as ``listItems`` reads them."""
    with failing_as("list fridge items"):
        return await tx.rows(
            f"select {ITEM_COLS} from public.fridge_items "  # noqa: S608 - fixed text
            "where household_id = %s order by created_at asc",
            (household_id,),
        )


# The one lock order every api write takes its row locks in, TS's own where TS
# takes one (``removeFridgeLocation`` takes a place's items out before it deletes
# the place). Advisory locks (a batch, the plan, a recipe's align and version
# locks, an import's food names in name order) come before any row lock. Then:
#
#   R. recipes (``recipes.repository``), by id: ``for update`` to delete one (a
#      single delete, or every recipe of a Saved bulk delete, all up front),
#      ``no key update`` for an edit (``lock_recipe_for_edit``, after the align
#      lock), ``key share`` for a write that files a row under the recipe
#      (``hold_recipe``: a version row, a meal item, a plan's repeat day; what the
#      foreign key would take, taken first). Only a delete waits for a key share.
#   0. foods (``FoodsStore.lock_foods``), by id: ``update`` for both foods of a
#      merge and for a food being archived; ``no key update`` for a food an edit
#      rewrites (the Open Food Facts follow step, ``core/off_sync.py``, takes the
#      foods it writes so, and no recipe), including a food whose link it rewrites (a merge repoints the
#      products and usual products of the dropped food; archiving a food unlinks
#      its plain food, products and usual product; re-filing a product clears its
#      old plain food's usual) and a food whose usual store a store delete clears;
#      ``key share`` for a food a write files a row under (a fridge add, eat or
#      put-away, a grocery add, filing a product, a usual product, the plain food
#      and usual product a merge writes the kept food with, a recipe line or a
#      version row, a meal item) or whose item it takes out (an item or place
#      delete);
#   1. fridge items (``lock_items``), by id;
#   2. place or store rows (``lock_places``, ``lock_stores``, ``write_store_order``),
#      by id;
#   3. grocery lines (``lock_lines``), by id;
#   4. a recipe's child rows (lines, versions, portions, plans and repeats), after
#      its foods: a recipe write holding the recipe takes the key-share locks of
#      every food its lines and versions name (``hold_recipe_foods``) and of the
#      food it files under, then writes only the columns it changes. A merge
#      repoints them last (``REF_TABLES``: items, lines, then recipe rows), and no
#      write that holds one of them goes on to lock a step 1 to 3 row.
#
# A recipe comes before its foods because the recipe is what a recipe write
# reaches first (it edits that recipe), and a merge or an archive never locks a
# recipe: it holds its foods (step 0) and then repoints the lines and version rows
# that name them (step 4) without the recipe's lock. A recipe write therefore
# holds its foods before it touches any line or version row, so of a merge and a
# write that both touch two such rows, one waits at the food, never crossed; and
# it never writes back a line read before the merge's repoint (an amount edit
# writes the amount, unit and note, never ``food_id``). A food it files a line
# under is read again once held: one merged away meanwhile is refused as "Unknown
# food.", as a write made after the merge is. The Saved bulk delete holds the
# batch lock, locks its recipes (``for update``, by id), then its foods (``update``
# to archive, ``key share`` for those its recipes' lines and versions name), then
# archives and deletes; the batch lock keeps two batches from crossing. A cook
# that only takes stock (Cooked it) locks no recipe row and writes no row under it
# (a movement names the recipe without a foreign key); one that logs meals (Ate it)
# writes meals that hold the recipe ``for share``, so it takes that lock first, at
# the start of its transaction, before any food. Either key-share locks every food
# its lines and versions draw and the food of every item it may draw from (step 0),
# then those items (step 1), and reads its lines again once both are held, so a
# line a merge repointed meanwhile is cooked from the kept food
# (``lock_foods_then_items``).
# Every other decrement (an eat, a toss, a quantity edit, an item delete) takes
# its foods and items the same way, and so does a put-away, before its lines. An
# import or a recipe's grocery add holds each food it files a line under (key
# share) and reads it again before the insert; an import first holds the names it
# may make a food under (advisory, in name order). A recipe's grocery add then
# holds the store and the section each line is filed into (key share, step 2),
# and a food archived meanwhile is followed through the recipe line a merge
# repointed. A meal's items key-share lock the recipes and then the
# foods they name, each by id, before any item is written. The missing-foods add
# holds the household's ``plan-missing`` advisory lock, then takes steps 0, 2 and 3
# as a grocery add does. The recipe sheet's add (``add_logged_to_groceries``) takes
# that advisory lock, then inserts its key row (``grocery_add_keys``; one already
# there ends the add), then every ticked food (step 0, ``key share``), every store
# of the household and its sections (step 2, ``key share``), and the unchecked lines
# of those foods' families it may raise, by id (step 3, ``update``). Only then does
# it read what is missing and write, so a person's edit, an agent's note edit (which
# locks its line before it reads it), a check-off, a store delete and a food merge
# each queue before or after it and never across.
#
# A food comes first because a merge moves every row of the dropped food: it holds
# both foods (``for update``, which a key-share lock waits for), then locks the
# items and lines it repoints. A write that files a row under a food takes the
# food's key-share lock before any item or line (where the foreign key would take
# it later, against a merge holding the items it waits for that is a deadlock),
# then reads the food again: one merged away meanwhile is archived and refused as
# "Unknown food.", as a write made after the merge is. A write that reached an item
# first (an eat names the item) locks the item's food before the item when it can
# read it first, and the food the merge moved it to after.
#
# An undo of an agent action (``core/guard.py``) stands in the same order. It locks
# its ``agent_actions`` row first, then the recipes it edits (``no key update``) or
# files a row under (``key share``), then every food it writes or locks (``for
# update``, the one strength, so none is raised later), then its fridge items,
# places, stores and lines (steps 1 to 3), all by id and up front. Only then does it
# write, and its other rows go in the order ``order_for_undo`` gives.
#
# Filing an item into a place, or a line into a store, takes the key-share lock on
# that row just before the write, where the foreign key would take it, after the
# item's or line's own lock; no write takes it any earlier. Taken explicitly, it
# finds a place or store deleted since it was read, which is refused as gone. That
# holds for every write naming a place or store: a fridge add, put-away, item move
# or freeze; a grocery add, a line moved to another store, a section added to a
# store; a food's usual store (``hold_usual_store``) and the default store.
# Deleting an item or a place locks the items' foods, then the items, then the
# place, then reads again; deleting a store locks the foods naming it as their usual
# store first (its delete clears them, as a merge rewrites them). A store write
# locks its stores before its lines (``applyStoreDeletion``'s order).
#
# Which rows a write locks is often read before it locks them (the foods a merge
# rewrites, a product's plain food, the foods naming a store, the items in a
# place). A row that joins that set while the write waits is never locked late,
# after rows that sort above it or after a later step: a write holding it and
# waiting for one of those would close a deadlock. ``core.db.lock_until_stable``
# reads the set again once its locks are held and, when it grew, rolls back to a
# savepoint (which gives back the row locks taken after it) and takes the bigger
# set again in this order. Once the row everything in the set names is held (the
# dropped food, the store, the place, the product), nothing can join the set, so
# a second pass is the last one unless a write slipped in between the two.
#
# Deleting an item clears
# ``grocery_lines.source_fridge_item_id``, a line lock after the item lock, so a
# put-away locks its items before its lines. A write that needs several rows of one
# kind locks them all up front, then reads again what it plans from, so it never
# writes back a row it read before the lock.

RowLock = Literal["update", "share", "key share"]
_PLACE_LOCKS: dict[RowLock, LiteralString] = {
    "update": "select 1 from public.fridge_locations "
    "where id = %s and household_id = %s for update",
    "share": "select 1 from public.fridge_locations "
    "where id = %s and household_id = %s for share",
    "key share": "select 1 from public.fridge_locations "
    "where id = %s and household_id = %s for key share",
}
_STORE_LOCKS: dict[RowLock, LiteralString] = {
    "update": "select 1 from public.grocery_stores "
    "where id = %s and household_id = %s for update",
    "share": "select 1 from public.grocery_stores "
    "where id = %s and household_id = %s for share",
    "key share": "select 1 from public.grocery_stores "
    "where id = %s and household_id = %s for key share",
}

_SECTION_LOCKS: dict[RowLock, LiteralString] = {
    "update": "select 1 from public.grocery_sections "
    "where id = %s and household_id = %s for update",
    "share": "select 1 from public.grocery_sections "
    "where id = %s and household_id = %s for share",
    "key share": "select 1 from public.grocery_sections "
    "where id = %s and household_id = %s for key share",
}


async def _lock_rows(
    tx: Tx,
    household_id: str,
    modes: Mapping[str, RowLock],
    queries: Mapping[RowLock, LiteralString],
) -> set[str]:
    found: set[str] = set()
    for row_id in sorted(modes):
        if not _is_uuid(row_id):
            continue  # no such row; the caller's own check refuses it
        if await tx.rows(queries[modes[row_id]], (row_id, household_id)):
            found.add(row_id)
    return found


def _is_uuid(value: str) -> bool:
    """A row id that is not a uuid Postgres takes names no row, so a lock skips it
    and the caller's own check refuses it as TS does."""
    return is_pg_uuid(value)


async def lock_places(
    tx: Tx, household_id: str, modes: Mapping[str, RowLock]
) -> set[str]:
    """Row locks on these fridge locations, by id (step 1 of the lock order); returns
    the ids still there. ``update`` for a place being deleted, after its items
    (step 2 of the lock order)."""
    with failing_as("lock fridge locations"):
        return await _lock_rows(tx, household_id, modes, _PLACE_LOCKS)


async def lock_stores(
    tx: Tx, household_id: str, modes: Mapping[str, RowLock]
) -> set[str]:
    """Row locks on these grocery stores, by id (step 1 of the lock order); returns
    the ids still there. ``update`` for a store being deleted, ``share`` for the
    store its lines move to (as ``applyStoreDeletion`` takes it), ``key share`` for
    one a line may be filed into."""
    with failing_as("lock grocery stores"):
        return await _lock_rows(tx, household_id, modes, _STORE_LOCKS)


async def lock_sections(
    tx: Tx, household_id: str, modes: Mapping[str, RowLock]
) -> set[str]:
    """Row locks on these grocery sections, by id, right after their store's (step
    2 of the lock order); returns the ids still there. ``key share`` for the one a
    line is filed into, where the insert's foreign key would take it."""
    with failing_as("lock grocery sections"):
        return await _lock_rows(tx, household_id, modes, _SECTION_LOCKS)


async def food_ids_with_usual_store(
    tx: Tx, household_id: str, store_id: str
) -> list[str]:
    """The foods whose usual store this is, read without a lock: what a store
    delete locks at step 0 before the store."""
    if not _is_uuid(store_id):
        return []
    with failing_as("read foods of a usual store"):
        rows = await tx.rows(
            "select id::text as id from public.foods "
            "where household_id = %s and usual_store_id = %s::uuid",
            (household_id, store_id),
        )
    return [str(r["id"]) for r in rows]


async def lock_items(tx: Tx, household_id: str, ids: Sequence[str]) -> None:
    """Row locks on these items, one at a time in one global order (by id), whatever
    order the caller lists them in: step 1 of the lock order above, before any
    place or store row and any grocery line. Every api write takes its item locks
    through here, and before it reads the amounts it plans from, so two api writes
    that share items always queue for them in the same order and never deadlock (an
    eat drawing oldest expiry first and a bulk delete listing the items the other
    way round lock alike). The caller still plans from its own order (a decrement
    draws in ``planDecrement``'s) once it holds the locks.

    What they guarantee: an api write waits for any other api write on the same
    items, and for a TypeScript write that already holds the row (its UPDATE took
    it first), and reads its amounts only after that write committed, so neither
    loses the other's change. What they cannot: TypeScript reads amounts without a
    lock and then writes an absolute amount, so a TypeScript write that read before
    an api write committed waits for the row and then overwrites it (the same race
    two TypeScript writes have today). That limit held only while a TypeScript
    server wrote beside the api; the api is now the only writer."""
    with failing_as("lock fridge items"):
        for item_id in sorted({i for i in ids if _is_uuid(i)}):
            await tx.execute(
                "select 1 from public.fridge_items "
                "where id = %s and household_id = %s for update",
                (item_id, household_id),
            )


# A row's own ``created_at``, not the column default's ``now()``. TS inserts each
# fridge item and grocery line in its own statement, so each gets its own time, and
# rows the api inserts in one transaction (a bulk put-away, the restock job) must
# list and draw in that order too: ``list_items`` and ``list_lines`` sort by
# ``created_at`` alone. ``clock_timestamp()`` is that per-row time; a parity run
# freezes it to the run's instant, as ``clock.sql``'s ``now()`` freezes TS's.
_ROW_TIME = "coalesce(%s::timestamptz, clock_timestamp())"
# The transaction's one time, as the column default gives TS's restock run.
_RUN_TIME = "coalesce(%s::timestamptz, now())"


def frozen_row_time() -> str | None:
    """The frozen instant for ``_ROW_TIME`` in a parity run; None on the wall clock."""
    frozen = clock.frozen_now()
    return js_iso(frozen) if frozen is not None else None


async def insert_item(tx: Tx, row: Row) -> Row:
    """Stamps ``created_at`` per row (``_ROW_TIME``)."""
    with failing_as("add fridge item"):
        return await tx.one(
            "insert into public.fridge_items (id, household_id, location_id, kind, "  # noqa: S608 - fixed text
            "display_name, amount, unit, food_id, purchased_on, opened_on, "
            "expires_on, created_at) values "
            f"(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, {_ROW_TIME}) "
            f"returning {ITEM_COLS}",
            (
                row["id"],
                row["household_id"],
                row["location_id"],
                row["kind"],
                row["display_name"],
                row["amount"],
                row["unit"],
                row["food_id"],
                row.get("purchased_on"),
                row.get("opened_on"),
                row.get("expires_on"),
                frozen_row_time(),
            ),
            "add fridge item",
        )


async def update_item(tx: Tx, row: Row) -> Row | None:
    """Writes the whole item with a fresh ``updated_at``; None when it is gone."""
    with failing_as("update fridge item"):
        return await tx.maybe_one(
            "update public.fridge_items set location_id = %s, kind = %s, "  # noqa: S608 - fixed text
            "display_name = %s, amount = %s, unit = %s, food_id = %s, "
            "purchased_on = %s, opened_on = %s, expires_on = %s, updated_at = %s "
            f"where id = %s and household_id = %s returning {ITEM_COLS}",
            (
                row["location_id"],
                row["kind"],
                row["display_name"],
                row["amount"],
                row["unit"],
                row["food_id"],
                row.get("purchased_on"),
                row.get("opened_on"),
                row.get("expires_on"),
                js_iso(clock.now()),
                row["id"],
                row["household_id"],
            ),
            "update fridge item",
        )


async def delete_item(tx: Tx, household_id: str, item_id: str) -> bool:
    with failing_as("delete fridge item"):
        gone = await tx.rows(
            "delete from public.fridge_items "
            "where id = %s and household_id = %s returning id",
            (item_id, household_id),
        )
        if gone:
            await cleanup_for_subject(tx, household_id, "fridge_item", item_id)
        return len(gone) > 0


async def stock_rows(tx: Tx, household_id: str) -> list[Row]:
    """Each item's kind, food and amount, oldest first (the usuals' stock read)."""
    with failing_as("list fridge items"):
        return await tx.rows(
            "select kind, food_id::text as food_id, amount, unit "
            "from public.fridge_items where household_id = %s "
            "order by created_at asc",
            (household_id,),
        )


async def item_display_names(tx: Tx, household_id: str) -> list[str]:
    """The fridge half of the household's food names, oldest first."""
    with failing_as("list household food names"):
        found = await tx.rows(
            "select display_name from public.fridge_items "
            "where household_id = %s order by created_at asc, id asc",
            (household_id,),
        )
    return [str(r["display_name"]) for r in found]


# ---- the catalog's references (foods' merge and duplicate counts call these)


async def newest_purchases(
    tx: Tx, household_id: str, food_ids: Sequence[str]
) -> list[Row]:
    """The time of the newest ``purchase`` movement of each of these foods, the
    foods with none left out (``tx.fetch``: ``at`` is a ``datetime``)."""
    if not food_ids:
        return []
    with failing_as("read newest purchases"):
        return await tx.fetch(
            "select food_id::text as food_id, max(created_at) as at "
            "from public.stock_movements where household_id = %s "
            "and food_id = any(%s::uuid[]) "
            "and reason = 'purchase' "
            "group by food_id",
            (household_id, list(food_ids)),
        )


# The kitchen tables that hold a ``food_id``, in the order a merge repoints them.
FOOD_REF_TABLES = ("fridge_items", "grocery_lines", "stock_movements")
_CAPTURE_ORDER: dict[str, LiteralString] = {
    "fridge_items": "select id::text as id from public.fridge_items "
    "where household_id = %s and food_id = %s::uuid order by created_at, id",
    "grocery_lines": "select id::text as id from public.grocery_lines "
    "where household_id = %s and food_id = %s::uuid order by created_at, id",
    "stock_movements": "select id::text as id from public.stock_movements "
    "where household_id = %s and food_id = %s::uuid order by created_at, id",
}


async def food_ref_counts(tx: Tx, household_id: str) -> dict[str, int]:
    """How many fridge items, grocery lines and movements name each food."""
    with failing_as("count food references"):
        found = await tx.rows(
            "select food_id::text as food_id, count(*)::int as count from ("
            "select food_id from public.fridge_items where household_id = %s "
            "union all select food_id from public.grocery_lines where household_id = %s "
            "union all select food_id from public.stock_movements "
            "where household_id = %s) r where food_id is not null group by food_id",
            (household_id, household_id, household_id),
        )
    return {str(r["food_id"]): int(r["count"]) for r in found}


async def food_item_and_line_counts(tx: Tx, household_id: str) -> dict[str, int]:
    """How many fridge items and grocery lines name each food (no movements)."""
    with failing_as("count food references"):
        found = await tx.rows(
            "select food_id::text as food_id, count(*)::int as count from ("
            "select food_id from public.fridge_items where household_id = %s "
            "union all select food_id from public.grocery_lines where household_id = %s"
            ") r where food_id is not null group by food_id",
            (household_id, household_id),
        )
    return {str(r["food_id"]): int(r["count"]) for r in found}


async def food_ref_ids(
    tx: Tx, table: str, household_id: str, food_id: str
) -> list[str]:
    """The ids of ``table``'s rows that name the food (a merge records them)."""
    with failing_as(f"list {table}"):
        found = await tx.rows(_CAPTURE_ORDER[table], (household_id, food_id))
    return [str(r["id"]) for r in found]


async def repoint_food(
    tx: Tx, table: str, household_id: str, from_id: str, to_id: str
) -> None:
    """``table``'s rows that name ``from_id`` name ``to_id`` instead."""
    if table not in FOOD_REF_TABLES:
        raise ValueError(f"not a kitchen table: {table}")
    with failing_as(f"repoint {table}"):
        await tx.execute(
            sql.SQL(
                "update {} set food_id = %s where household_id = %s and food_id = %s"
            ).format(sql.Identifier("public", table)),
            (to_id, household_id, from_id),
        )


# ---- the stock ledger


async def insert_movement(tx: Tx, row: Row) -> Row:
    with failing_as("record stock movement"):
        return await tx.one(
            "insert into public.stock_movements (id, household_id, food_id, "  # noqa: S608 - fixed text
            "fridge_item_id, delta, unit, reason, grocery_line_id, recipe_id, "
            "meal_id, actor_user_id, created_at) values "
            "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            f"returning {MOVEMENT_COLS}",
            (
                row["id"],
                row["household_id"],
                row["food_id"],
                row["fridge_item_id"],
                row["delta"],
                row["unit"],
                row["reason"],
                row["grocery_line_id"],
                row["recipe_id"],
                row["meal_id"],
                row["actor_user_id"],
                row["created_at"],
            ),
            "record stock movement",
        )


async def link_meal(tx: Tx, household_id: str, movement_id: str, meal_id: str) -> None:
    with failing_as("link stock movement to meal"):
        await tx.execute(
            "update public.stock_movements set meal_id = %s "
            "where household_id = %s and id = %s",
            (meal_id, household_id, movement_id),
        )


async def has_movement(tx: Tx, household_id: str, movement_id: str) -> bool:
    """``hasMovement``: whether the ledger holds this row."""
    with failing_as("read stock movement"):
        found = await tx.rows(
            "select 1 as found from public.stock_movements "
            "where household_id = %s and id = %s",
            (household_id, movement_id),
        )
        return bool(found)


async def list_movements(
    tx: Tx, household_id: str, food_id: str | None = None, since: str | None = None
) -> list[Row]:
    """``listMovementRows``, newest first: the household's, narrowed to a food and to
    those made at or after ``since`` when given (both together when both are)."""
    with failing_as("list stock movements"):
        if food_id is not None and since is not None:
            return await tx.rows(
                f"select {MOVEMENT_COLS} from public.stock_movements "  # noqa: S608 - fixed text
                "where household_id = %s and food_id = %s and created_at >= %s "
                "order by created_at desc",
                (household_id, food_id, since),
            )
        if since is not None:
            return await tx.rows(
                f"select {MOVEMENT_COLS} from public.stock_movements "  # noqa: S608 - fixed text
                "where household_id = %s and created_at >= %s "
                "order by created_at desc",
                (household_id, since),
            )
        if food_id is not None:
            return await tx.rows(
                f"select {MOVEMENT_COLS} from public.stock_movements "  # noqa: S608 - fixed text
                "where household_id = %s and food_id = %s order by created_at desc",
                (household_id, food_id),
            )
        return await tx.rows(
            f"select {MOVEMENT_COLS} from public.stock_movements "  # noqa: S608 - fixed text
            "where household_id = %s order by created_at desc",
            (household_id,),
        )


# ---- grocery lines


async def grocery_line_foods(tx: Tx, household_id: str) -> list[Row]:
    """Each line's food and whether it is ticked, oldest first (``listLines``)."""
    with failing_as("list grocery lines"):
        return await tx.rows(
            "select food_id::text as food_id, checked from public.grocery_lines "
            "where household_id = %s order by created_at asc",
            (household_id,),
        )


LINE_COLS = (
    "id::text as id, household_id::text as household_id, store_id::text as store_id, "
    "section_id::text as section_id, kind, display_name, amount, unit, "
    "food_id::text as food_id, checked, source, "
    "source_fridge_item_id::text as source_fridge_item_id, note"
)
# ``created_at`` per row (``_ROW_TIME``), as ``insert_item``.
_LINE_INSERT = (
    "insert into public.grocery_lines (id, household_id, store_id, section_id, kind, "  # noqa: S608 - fixed text
    "display_name, amount, unit, food_id, checked, source, source_fridge_item_id, "
    "note, created_at) values "
    f"(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, {_ROW_TIME}) "
    f"returning {LINE_COLS}"
)
_LINE_INSERT_RUN_TIME = _LINE_INSERT.replace(_ROW_TIME, _RUN_TIME)
_LINE_FIELDS = (
    "id",
    "household_id",
    "store_id",
    "section_id",
    "kind",
    "display_name",
    "amount",
    "unit",
    "food_id",
    "checked",
    "source",
    "source_fridge_item_id",
    "note",
)


def _line_params(row: Row) -> tuple[Any, ...]:
    return (*(row[f] for f in _LINE_FIELDS), frozen_row_time())


def _line_insert(run_time: bool) -> LiteralString:
    """``run_time``: the transaction's ``now()`` instead of a per-row time, for the
    restock job, whose TS twin (``commitRestockRun``) inserts all its lines in one
    transaction, so they tie on ``created_at`` and list as TS's do."""
    return _LINE_INSERT_RUN_TIME if run_time else _LINE_INSERT


def grocery_line_key(household_id: str, store_id: str, family_id: str) -> str:
    """The advisory lock ``insertLineUnlessListed`` takes: one family at one store."""
    return f"grocery-line:{household_id}:{store_id}:{family_id}"


async def list_lines(tx: Tx, household_id: str) -> list[Row]:
    with failing_as("list grocery lines"):
        return await tx.rows(
            f"select {LINE_COLS} from public.grocery_lines "  # noqa: S608 - fixed text
            "where household_id = %s order by created_at asc",
            (household_id,),
        )


async def lock_lines(tx: Tx, household_id: str, ids: Sequence[str]) -> None:
    """Row locks on these lines, one at a time in one global order (by id), so two
    api writes sharing lines never deadlock: step 3 of the lock order (see above
    ``lock_places``), the last one. A write that holds a line lock never then locks
    an item or a place: deleting an item locks the lines that name it after the
    item, so a put-away locks its items first (``put_away_lines``)."""
    with failing_as("lock grocery lines"):
        for line_id in sorted({i for i in ids if _is_uuid(i)}):
            await tx.execute(
                "select 1 from public.grocery_lines "
                "where id = %s and household_id = %s for update",
                (line_id, household_id),
            )


async def insert_line(tx: Tx, row: Row, *, run_time: bool = False) -> Row:
    with failing_as("add grocery line"):
        return await tx.one(
            _line_insert(run_time), _line_params(row), "add grocery line"
        )


async def insert_line_unless_listed(
    tx: Tx,
    row: Row,
    family_id: str,
    food_ids: Sequence[str],
    *,
    run_time: bool = False,
) -> tuple[Row, bool]:
    """``insertLineUnlessListed``: the family's unticked line at that store, or this
    one inserted; under the family's advisory lock, so two adds make one line."""
    from foodable_api.core.db import advisory_xact_lock

    with failing_as("add grocery line"):
        await advisory_xact_lock(
            tx, grocery_line_key(row["household_id"], row["store_id"], family_id)
        )
        found = await tx.maybe_one(
            f"select {LINE_COLS} from public.grocery_lines "  # noqa: S608 - fixed text
            "where household_id = %s and store_id = %s and not checked "
            "and food_id = any(%s::uuid[]) order by created_at asc, id asc limit 1",
            (row["household_id"], row["store_id"], list(food_ids)),
            "find grocery line",
        )
        if found is not None:
            return found, True
        inserted = await tx.one(
            _line_insert(run_time), _line_params(row), "add grocery line"
        )
        return inserted, False


async def update_line(tx: Tx, row: Row) -> Row | None:
    with failing_as("update grocery line"):
        return await tx.maybe_one(
            "update public.grocery_lines set store_id = %s, section_id = %s, "  # noqa: S608 - fixed text
            "kind = %s, display_name = %s, amount = %s, unit = %s, food_id = %s, "
            "checked = %s, source = %s, source_fridge_item_id = %s, note = %s, "
            f"updated_at = %s where id = %s and household_id = %s returning {LINE_COLS}",
            (
                row["store_id"],
                row["section_id"],
                row["kind"],
                row["display_name"],
                row["amount"],
                row["unit"],
                row["food_id"],
                row["checked"],
                row["source"],
                row["source_fridge_item_id"],
                row["note"],
                js_iso(clock.now()),
                row["id"],
                row["household_id"],
            ),
            "update grocery line",
        )


async def delete_line(tx: Tx, household_id: str, line_id: str) -> bool:
    with failing_as("delete grocery line"):
        gone = await tx.rows(
            "delete from public.grocery_lines "
            "where id = %s and household_id = %s returning id",
            (line_id, household_id),
        )
        if gone:
            await cleanup_for_subject(tx, household_id, "grocery_line", line_id)
        return len(gone) > 0


# ---- stores and sections

STORE_COLS = "id::text as id, household_id::text as household_id, name, sort_order"
SECTION_COLS = (
    "id::text as id, household_id::text as household_id, store_id::text as store_id, "
    "name, sort_order, hidden, is_other"
)


async def list_stores(tx: Tx, household_id: str) -> list[Row]:
    with failing_as("list grocery stores"):
        return await tx.rows(
            f"select {STORE_COLS} from public.grocery_stores "  # noqa: S608 - fixed text
            "where household_id = %s order by sort_order asc, name asc",
            (household_id,),
        )


async def list_sections(tx: Tx, store_id: str) -> list[Row]:
    with failing_as("list grocery sections"):
        return await tx.rows(
            f"select {SECTION_COLS} from public.grocery_sections "  # noqa: S608 - fixed text
            "where store_id = %s order by sort_order asc, name asc",
            (store_id,),
        )


async def grocery_preferences(tx: Tx, household_id: str) -> Any:
    with failing_as("load grocery preferences"):
        row = await tx.maybe_one(
            "select household_preferences as prefs from public.households "
            "where id = %s",
            (household_id,),
            "load grocery preferences",
        )
    return None if row is None else row["prefs"]


async def insert_store(tx: Tx, row: Row) -> Row:
    with failing_as("add grocery store"):
        return await tx.one(
            "insert into public.grocery_stores (id, household_id, name, sort_order) "  # noqa: S608 - fixed text
            f"values (%s, %s, %s, %s) returning {STORE_COLS}",
            (row["id"], row["household_id"], row["name"], row["sort_order"]),
            "add grocery store",
        )


async def rename_store(
    tx: Tx, household_id: str, store_id: str, name: str
) -> Row | None:
    with failing_as("update grocery store"):
        return await tx.maybe_one(
            "update public.grocery_stores set name = %s "  # noqa: S608 - fixed text
            f"where id = %s and household_id = %s returning {STORE_COLS}",
            (name, store_id, household_id),
            "update grocery store",
        )


async def get_section(tx: Tx, household_id: str, section_id: str) -> Row | None:
    with failing_as("load grocery section"):
        return await tx.maybe_one(
            f"select {SECTION_COLS} from public.grocery_sections "  # noqa: S608 - fixed text
            "where id = %s and household_id = %s",
            (section_id, household_id),
            "load grocery section",
        )


async def insert_section(tx: Tx, row: Row) -> Row:
    with failing_as("add grocery section"):
        return await tx.one(
            "insert into public.grocery_sections (id, household_id, store_id, name, "  # noqa: S608 - fixed text
            "sort_order, hidden, is_other) values (%s, %s, %s, %s, %s, %s, %s) "
            f"returning {SECTION_COLS}",
            (
                row["id"],
                row["household_id"],
                row["store_id"],
                row["name"],
                row["sort_order"],
                row["hidden"],
                row["is_other"],
            ),
            "add grocery section",
        )


async def update_section(tx: Tx, row: Row) -> Row | None:
    with failing_as("update grocery section"):
        return await tx.maybe_one(
            "update public.grocery_sections set store_id = %s, name = %s, "  # noqa: S608 - fixed text
            "sort_order = %s, hidden = %s, is_other = %s "
            f"where id = %s and household_id = %s returning {SECTION_COLS}",
            (
                row["store_id"],
                row["name"],
                row["sort_order"],
                row["hidden"],
                row["is_other"],
                row["id"],
                row["household_id"],
            ),
            "update grocery section",
        )


class ListChangedError(Exception):
    """A write found the list changed under it; the caller words it."""


async def _line_deletes(tx: Tx) -> int:
    row = await tx.one(
        "select pg_stat_get_xact_tuples_deleted('public.grocery_lines'::regclass) as n",
        (),
        "count grocery line deletes",
    )
    return int(row["n"] or 0)


async def delete_section(tx: Tx, household_id: str, section_id: str) -> bool:
    """``deleteSection``. ``grocery_lines.section_id`` cascades, so this
    transaction's own count of line deletes, read around the delete, says whether
    a line went with it; then it refuses (and the caller's rollback keeps it)."""
    with failing_as("delete grocery section"):
        before = await _line_deletes(tx)
        gone = await tx.rows(
            "delete from public.grocery_sections where id = %s and household_id = %s "
            "returning id",
            (section_id, household_id),
        )
        if await _line_deletes(tx) != before:
            raise ListChangedError
        return len(gone) > 0


async def apply_store_deletion(
    tx: Tx,
    household_id: str,
    store_id: str,
    move_to: str | None,
    moves: Sequence[tuple[str, str]],
    delete_line_ids: Sequence[str],
) -> bool:
    """``applyStoreDeletion``: the store's lines moved or deleted, then the store,
    then the default-store preference when it named it. False when the store is
    gone; raises ``ListChangedError`` when its lines are not the planned ones."""
    with failing_as("delete grocery store"):
        store = await tx.maybe_one(
            "select id from public.grocery_stores where id = %s and household_id = %s "
            "for update",
            (store_id, household_id),
            "lock grocery store",
        )
        if store is None:
            return False
        if move_to is not None:
            target = await tx.maybe_one(
                "select id from public.grocery_stores "
                "where id = %s and household_id = %s for share",
                (move_to, household_id),
                "check destination store",
            )
            if target is None:
                return False
        await lock_lines(
            tx, household_id, [*(line_id for line_id, _ in moves), *delete_line_ids]
        )
        for line_id, section_id in moves:
            moved = await tx.rows(
                "update public.grocery_lines set store_id = %s, section_id = %s, "
                "updated_at = now() where id = %s and household_id = %s "
                "and store_id = %s returning id",
                (move_to, section_id, line_id, household_id, store_id),
            )
            if len(moved) != 1:
                raise ListChangedError
        for line_id in delete_line_ids:
            removed = await tx.rows(
                "delete from public.grocery_lines where id = %s and household_id = %s "
                "and store_id = %s returning id",
                (line_id, household_id, store_id),
            )
            if len(removed) != 1:
                raise ListChangedError
            await cleanup_for_subject(tx, household_id, "grocery_line", line_id)
        left = await tx.one(
            "select count(*)::int as n from public.grocery_lines where store_id = %s",
            (store_id,),
            "recount store lines",
        )
        if int(left["n"] or 0) > 0:
            raise ListChangedError
        await tx.execute(
            "delete from public.grocery_stores where id = %s and household_id = %s",
            (store_id, household_id),
        )
        await tx.execute(
            "update public.households set household_preferences = "
            "household_preferences - 'grocery.default_store_id'::text "
            "where id = %s and household_preferences ->> "
            "'grocery.default_store_id'::text = %s",
            (household_id, store_id),
        )
        return True


async def write_store_order(
    tx: Tx, household_id: str, ordered_ids: Sequence[str]
) -> bool:
    """``writeStoreOrder``: False when the stores are not exactly these."""
    with failing_as("reorder grocery stores"):
        locked = await tx.rows(
            "select id::text as id from public.grocery_stores "
            "where household_id = %s order by id for update",
            (household_id,),
        )
        have = {str(r["id"]) for r in locked}
        if len(have) != len(ordered_ids) or any(i not in have for i in ordered_ids):
            return False
        for index, store_id in enumerate(ordered_ids):
            await tx.execute(
                "update public.grocery_stores set sort_order = %s "
                "where id = %s and household_id = %s",
                (index, store_id, household_id),
            )
        return True


async def set_grocery_preferences(
    tx: Tx, household_id: str, default_store_id: str | None, use_usual_store: bool
) -> Any:
    """``setGroceryPreferences``; the saved preferences, or None for no household.
    The caller checks the default store first."""
    with failing_as("save grocery preferences"):
        row = await tx.maybe_one(
            "update public.households set household_preferences = "
            "(coalesce(household_preferences, '{}'::jsonb) "
            "- 'grocery.default_store_id'::text) "
            "|| jsonb_strip_nulls(jsonb_build_object("
            "'grocery.default_store_id'::text, %s::text)) "
            "|| jsonb_build_object('grocery.use_usual_store'::text, %s::boolean) "
            "where id = %s returning household_preferences as prefs",
            (default_store_id, use_usual_store, household_id),
            "save grocery preferences",
        )
    return None if row is None else row["prefs"]


# ---- the restock runner (``db/restock.ts``)


async def restock_enabled_households(tx: Tx) -> list[Row]:
    """``listRestockEnabledHouseholds``: every household that turned restock on. It
    spans households, so it runs as the system."""
    with failing_as("list restock households"):
        return await tx.rows(
            "select id::text as id, name, recipe_search_places, household_preferences "
            "from public.households "
            "where household_preferences->'restock'->>'enabled' = 'true'",
            (),
        )


async def claim_restock_run(tx: Tx, household_id: str, run_on: str) -> bool:
    """The day's claim (``commitRestockRun``'s first statement): ``lastRunOn`` set to
    ``run_on`` unless a run already claimed that day or a later one."""
    with failing_as("restock last run"):
        claimed = await tx.maybe_one(
            "update public.households set household_preferences = jsonb_set("
            "jsonb_set(coalesce(household_preferences, '{}'::jsonb), '{restock}', "
            "coalesce(household_preferences->'restock', '{}'::jsonb), true), "
            "'{restock,lastRunOn}', to_jsonb(%s::text), true) "
            "where id = %s and coalesce("
            "household_preferences->'restock'->>'lastRunOn', '') < %s "
            "returning id",
            (run_on, household_id, run_on),
            "restock last run",
        )
    return claimed is not None


async def set_restock_added(tx: Tx, household_id: str, added: int) -> None:
    """``lastRunAdded``: how many lines the claimed run added."""
    with failing_as("restock last run added"):
        await tx.execute(
            "update public.households set household_preferences = jsonb_set("
            "household_preferences, '{restock,lastRunAdded}', to_jsonb(%s::int), true) "
            "where id = %s",
            (added, household_id),
        )
