"""SQL for the recipes' tables, run as the caller (row level security applies).

Recipes and their ingredients, portions, imports and favourites
(``db/recipes.ts``), each person's version of a recipe
(``recipe_variant_overrides``), the week plan (``db/plans.ts``), share links
(``db/share-links.ts``), fetch memory (``db/fetch-memory.ts``) and the social
readers' status (``db/social-readers.ts``). Statements, locks and orderings are
TS's, so either server reads and writes the same rows the same way.
"""

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any, LiteralString

from psycopg import sql

from foodable_api.core.db import (
    Tx,
    advisory_xact_lock,
    advisory_xact_lock_shared,
    failing_as,
)
from foodable_api.core.dismissals import cleanup_for_recipe, cleanup_for_subject
from foodable_api.core.js_text import js_trim

type Row = dict[str, Any]

UUID_SHAPE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z",
    re.IGNORECASE | re.ASCII,
)

RECIPE_COLS = (
    "id::text as id, household_id::text as household_id, "
    "creator_id::text as creator_id, name, yield_portions, instructions, "
    "source_url, tags, notes, prep_minutes, cook_minutes, verification, "
    "draft_expires_at, updated_at"
)
INGREDIENT_COLS = (
    "id::text as id, household_id::text as household_id, "
    "recipe_id::text as recipe_id, kind, display_name, amount, unit, "
    "food_id::text as food_id, sort_order, note"
)
PORTION_COLS = (
    "recipe_id::text as recipe_id, household_id::text as household_id, "
    "user_id::text as user_id, portion_count"
)
IMPORT_COLS = (
    "recipe_id::text as recipe_id, household_id::text as household_id, "
    "source_kind, source_url, source_text, source_text_origin, transcript, credit, "
    "unresolved_lines, problems, dismissed_mentions, imported_at"
)
OVERRIDE_COLS = (
    "id::text as id, household_id::text as household_id, "
    "recipe_id::text as recipe_id, user_id::text as user_id, "
    "ingredient_id::text as ingredient_id, action, amount, unit, "
    "food_id::text as food_id, display_name, created_at, updated_at"
)


def is_uuid(text: str) -> bool:
    return bool(UUID_SHAPE.match(text))


def align_lock_key(recipe_id: str) -> str:
    """``alignLockKey``: one key per recipe whatever the case of its id."""
    return f"recipe-align:{recipe_id.lower()}"


def version_lock_key(recipe_id: str, user_id: str, ingredient_id: str) -> str:
    """The lock ``saveOverride`` merges a person's row for one base ingredient under."""
    return f"recipe-version:{recipe_id}:{user_id}:{ingredient_id}"


# ---- recipes


async def list_recipes(tx: Tx, household_id: str, verification: str) -> list[Row]:
    what = "list recipes" if verification == "verified" else "list draft recipes"
    with failing_as(what):
        return await tx.rows(
            f"select {RECIPE_COLS} from public.recipes "  # noqa: S608 - fixed text
            "where household_id = %s and verification = %s order by name asc",
            (household_id, verification),
        )


async def list_expired_drafts(tx: Tx, household_id: str, now_iso: str) -> list[Row]:
    with failing_as("list expired draft recipes"):
        return await tx.rows(
            f"select {RECIPE_COLS} from public.recipes "  # noqa: S608 - fixed text
            "where household_id = %s and verification = 'unverified' "
            "and coalesce(draft_expires_at, created_at + interval '7 days') "
            "< %s::timestamptz",
            (household_id, now_iso),
        )


async def get_recipe(tx: Tx, household_id: str, recipe_id: str) -> Row | None:
    if not is_uuid(recipe_id):
        return None
    with failing_as("load recipe"):
        return await tx.maybe_one(
            f"select {RECIPE_COLS} from public.recipes "  # noqa: S608 - fixed text
            "where household_id = %s and id = %s",
            (household_id, recipe_id),
            "load recipe",
        )


async def insert_recipe(tx: Tx, row: Row) -> Row:
    """``insertRecipe``: a column TS leaves undefined (``updated_at`` on a new
    recipe) is left out, so the table's default fills it."""
    cols: list[LiteralString] = [
        "id",
        "household_id",
        "creator_id",
        "name",
        "yield_portions",
        "instructions",
        "source_url",
        "tags",
        "notes",
        "prep_minutes",
        "cook_minutes",
        "verification",
        "draft_expires_at",
    ]
    values: list[Any] = [row[c] if c != "tags" else list(row["tags"]) for c in cols]
    if row.get("updated_at") is not None:
        cols.append("updated_at")
        values.append(row["updated_at"])
    marks = ", ".join("%s::text[]" if c == "tags" else "%s" for c in cols)
    with failing_as("add recipe"):
        return await tx.one(
            f"insert into public.recipes ({', '.join(cols)}) values ({marks}) "  # noqa: S608 - fixed text
            f"returning {RECIPE_COLS}",
            tuple(values),
            "add recipe",
        )


async def update_recipe(tx: Tx, row: Row, updated_at: str) -> Row | None:
    """``updateRecipe``: every column TS writes, ``updated_at`` from the clock."""
    with failing_as("update recipe"):
        return await tx.maybe_one(
            "update public.recipes set id = %s, household_id = %s, creator_id = %s, "  # noqa: S608 - fixed text
            "name = %s, yield_portions = %s, instructions = %s, source_url = %s, "
            "tags = %s::text[], notes = %s, prep_minutes = %s, cook_minutes = %s, "
            "verification = %s, draft_expires_at = %s, updated_at = %s "
            "where id = %s and household_id = %s "
            f"returning {RECIPE_COLS}",
            (
                row["id"],
                row["household_id"],
                row["creator_id"],
                row["name"],
                row["yield_portions"],
                row["instructions"],
                row["source_url"],
                list(row["tags"]),
                row["notes"],
                row["prep_minutes"],
                row["cook_minutes"],
                row["verification"],
                row["draft_expires_at"],
                updated_at,
                row["id"],
                row["household_id"],
            ),
            "update recipe",
        )


async def touch_recipe(tx: Tx, household_id: str, recipe_id: str) -> None:
    await tx.rows(
        "update public.recipes set updated_at = now() "
        "where id = %s and household_id = %s returning id",
        (recipe_id, household_id),
    )


async def lock_recipe_for_edit(tx: Tx, household_id: str, recipe_id: str) -> None:
    """``withRecipeLock``'s locks: the align lock shared, then the recipe row."""
    with failing_as("lock recipe"):
        await advisory_xact_lock_shared(tx, align_lock_key(recipe_id))
        if is_uuid(recipe_id):
            await tx.execute(
                "select id from public.recipes where id = %s::uuid "
                "and household_id = %s for no key update",
                (recipe_id, household_id),
            )


async def hold_recipe(tx: Tx, household_id: str, recipe_id: str) -> bool:
    """A key-share lock on the recipe row (what a foreign key to it takes), taken
    before any food or child row a write files under it. Only a delete waits."""
    if not is_uuid(recipe_id):
        return False
    with failing_as("lock recipe"):
        got = await tx.rows(
            "select id from public.recipes where id = %s::uuid "
            "and household_id = %s for key share",
            (recipe_id, household_id),
        )
    return bool(got)


async def recipes_using_foods(
    tx: Tx, household_id: str, food_ids: Sequence[str]
) -> list[str]:
    """The saved recipes with a line or a version row on one of these foods or on
    the plain food one of them is a product of, in id order."""
    ids = [f for f in food_ids if is_uuid(f)]
    if not ids:
        return []
    with failing_as("list recipes using foods"):
        got = await tx.rows(
            "with family as (select id from public.foods where household_id = %s "
            "and id = any(%s::uuid[]) union select generic_food_id from public.foods "
            "where household_id = %s and id = any(%s::uuid[]) "
            "and generic_food_id is not null) "
            "select r.id::text as id from public.recipes r "
            "where r.household_id = %s and r.verification <> 'unverified' "
            "and (exists (select 1 from public.recipe_ingredients i "
            "where i.recipe_id = r.id and i.food_id in (select id from family)) "
            "or exists (select 1 from public.recipe_variant_overrides o "
            "where o.recipe_id = r.id and o.food_id in (select id from family))) "
            "order by r.id",
            (household_id, ids, household_id, ids, household_id),
        )
    return [str(r["id"]) for r in got]


async def share_recipe(tx: Tx, household_id: str, recipe_id: str) -> bool:
    """A ``for share`` lock on the recipe row, held to the end of the transaction:
    every writer of a recipe item takes it before it reads the recipe's numbers, so
    a recipe edit (``for no key update``) runs wholly before or after it and its
    re-snapshot sees the meal the writer committed. False for no such recipe."""
    if not is_uuid(recipe_id):
        return False
    with failing_as("lock recipe"):
        got = await tx.rows(
            "select id from public.recipes where id = %s::uuid "
            "and household_id = %s for share",
            (recipe_id, household_id),
        )
    return bool(got)


async def hold_ingredient(
    tx: Tx, household_id: str, recipe_id: str, ingredient_id: str
) -> bool:
    """A key-share lock on one base line (what a version row's foreign key to it
    takes), after the recipe and its food and before the version row. Only a delete
    of the line waits; False when it is gone."""
    if not (is_uuid(recipe_id) and is_uuid(ingredient_id)):
        return False
    with failing_as("lock recipe ingredient"):
        got = await tx.rows(
            "select id from public.recipe_ingredients where id = %s::uuid "
            "and recipe_id = %s::uuid and household_id = %s for key share",
            (ingredient_id, recipe_id, household_id),
        )
    return bool(got)


async def foods_named_by_recipes(
    tx: Tx, household_id: str, recipe_ids: Sequence[str]
) -> frozenset[str]:
    """The foods the recipes' lines and versions are filed under, read without a
    lock (``lock_until_stable``'s plan)."""
    ids = [r for r in recipe_ids if is_uuid(r)]
    if not ids:
        return frozenset()
    with failing_as("list recipe foods"):
        got = await tx.rows(
            "select food_id::text as food_id from public.recipe_ingredients "
            "where household_id = %s and recipe_id = any(%s::uuid[]) "
            "and food_id is not null union "
            "select food_id::text from public.recipe_variant_overrides "
            "where household_id = %s and recipe_id = any(%s::uuid[]) "
            "and food_id is not null",
            (household_id, ids, household_id, ids),
        )
    return frozenset(str(r["food_id"]) for r in got)


async def foods_of_recipe_rows(
    tx: Tx,
    household_id: str,
    ingredient_ids: Sequence[str],
    override_ids: Sequence[str],
) -> frozenset[str]:
    """The foods these lines and version rows are filed under now, read without a
    lock (``lock_until_stable``'s plan): a merge repoints them to its kept food."""
    lines = [i for i in ingredient_ids if is_uuid(i)]
    versions = [i for i in override_ids if is_uuid(i)]
    if not lines and not versions:
        return frozenset()
    with failing_as("read recipe line foods"):
        got = await tx.rows(
            "select food_id::text as food_id from public.recipe_ingredients "
            "where household_id = %s and id = any(%s::uuid[]) "
            "and food_id is not null union "
            "select food_id::text from public.recipe_variant_overrides "
            "where household_id = %s and id = any(%s::uuid[]) "
            "and food_id is not null",
            (household_id, lines, household_id, versions),
        )
    return frozenset(str(r["food_id"]) for r in got)


async def key_share_foods(tx: Tx, household_id: str, food_ids: frozenset[str]) -> None:
    """Key-share locks on these foods, in id order (the sort sits under the row
    locks, so they are taken in that order), in one statement."""
    ids = sorted(f for f in food_ids if is_uuid(f))
    if not ids:
        return
    with failing_as("lock foods"):
        await tx.execute(
            "select id from public.foods where household_id = %s "
            "and id = any(%s::uuid[]) order by id for key share",
            (household_id, ids),
        )


async def lock_recipes_for_delete(
    tx: Tx, household_id: str, recipe_ids: Sequence[str]
) -> None:
    """A batch delete's recipe locks, taken up front before any food: each
    recipe's align lock shared, then the rows ``for update``, by id (what each
    single delete takes)."""
    ids = sorted({r for r in recipe_ids if is_uuid(r)})
    with failing_as("lock recipes"):
        for key in sorted(align_lock_key(r) for r in ids):
            await advisory_xact_lock_shared(tx, key)
        for recipe_id in ids:
            await tx.execute(
                "select id from public.recipes where id = %s::uuid "
                "and household_id = %s for update",
                (recipe_id, household_id),
            )


async def delete_recipe(
    tx: Tx, household_id: str, recipe_id: str, *, draft_only: bool
) -> bool:
    """``deleteRecipe`` / ``deleteDraftRecipe``: the align lock shared, the row, the
    dismissals, then the delete."""
    what = "delete draft recipe" if draft_only else "delete recipe"
    draft = " and verification = 'unverified'" if draft_only else ""
    with failing_as(what):
        await advisory_xact_lock_shared(tx, align_lock_key(recipe_id))
        found = await tx.rows(
            "select id from public.recipes where id = %s and household_id = %s"  # noqa: S608 - fixed text
            f"{draft} for update",
            (recipe_id, household_id),
        )
        if not found:
            return False
        await cleanup_for_recipe(tx, household_id, recipe_id)
        gone = await tx.rows(
            "delete from public.recipes where id = %s and household_id = %s"  # noqa: S608 - fixed text
            f"{draft} returning id",
            (recipe_id, household_id),
        )
        return bool(gone)


async def promote_draft(tx: Tx, household_id: str, recipe_id: str) -> bool:
    with failing_as("save recipe draft"):
        got = await tx.rows(
            "update public.recipes set verification = 'verified', "
            "draft_expires_at = null where id = %s and household_id = %s "
            "and verification = 'unverified' returning id",
            (recipe_id, household_id),
        )
        return bool(got)


async def find_by_source_url(
    tx: Tx, household_id: str, urls: Sequence[str]
) -> Row | None:
    cleaned = [u for u in (js_trim(u) for u in urls) if u]
    if not cleaned:
        return None
    with failing_as("find recipe by source url"):
        return await tx.maybe_one(
            f"select {RECIPE_COLS} from public.recipes "  # noqa: S608 - fixed text
            "where household_id = %s and source_url = any(%s::text[]) limit 1",
            (household_id, cleaned),
            "find recipe by source url",
        )


async def recipe_activity(tx: Tx, household_id: str) -> list[Row]:
    with failing_as("list recipe activity"):
        return await tx.rows(
            "select id::text as id, coalesce(updated_at, created_at) as activity_at "
            "from public.recipes where household_id = %s",
            (household_id,),
        )


# ---- ingredients


async def list_ingredients(tx: Tx, household_id: str, recipe_id: str) -> list[Row]:
    with failing_as("list recipe ingredients"):
        return await tx.rows(
            f"select {INGREDIENT_COLS} from public.recipe_ingredients "  # noqa: S608 - fixed text
            "where household_id = %s and recipe_id = %s order by sort_order asc",
            (household_id, recipe_id),
        )


async def list_household_ingredients(tx: Tx, household_id: str) -> list[Row]:
    with failing_as("list recipe ingredients for household"):
        return await tx.rows(
            f"select {INGREDIENT_COLS} from public.recipe_ingredients "  # noqa: S608 - fixed text
            "where household_id = %s order by recipe_id asc, sort_order asc",
            (household_id,),
        )


async def insert_ingredient(tx: Tx, row: Row) -> Row:
    with failing_as("add recipe ingredient"):
        saved = await tx.one(
            "insert into public.recipe_ingredients (id, household_id, recipe_id, "  # noqa: S608 - fixed text
            "kind, display_name, amount, unit, food_id, sort_order, note) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            f"returning {INGREDIENT_COLS}",
            (
                row["id"],
                row["household_id"],
                row["recipe_id"],
                row["kind"],
                row["display_name"],
                row["amount"],
                row["unit"],
                row["food_id"],
                row["sort_order"],
                row["note"],
            ),
            "add recipe ingredient",
        )
    await touch_recipe(tx, row["household_id"], row["recipe_id"])
    return saved


# The columns an ingredient edit may change. The rest (``id``, ``household_id``,
# ``recipe_id``, ``kind``) never change.
INGREDIENT_EDIT_COLS: frozenset[LiteralString] = frozenset(
    {"display_name", "amount", "unit", "food_id", "sort_order", "note"}
)


async def update_ingredient(
    tx: Tx,
    household_id: str,
    recipe_id: str,
    ingredient_id: str,
    changes: Mapping[str, Any],
) -> Row | None:
    """Writes only the columns in ``changes``. A merge repoints ``food_id`` on lines
    without the recipe's lock, so an edit that wrote the whole line back from its
    read would undo the merge: an amount edit never names ``food_id``."""
    cols = sorted(c for c in INGREDIENT_EDIT_COLS if c in changes)
    if len(cols) != len(changes):
        raise ValueError(f"not an ingredient edit column: {sorted(changes)}")
    sets = sql.SQL(", ").join(
        sql.SQL("{} = %s").format(sql.Identifier(c)) for c in cols
    )
    query = sql.SQL(
        "update public.recipe_ingredients set {sets} "
        "where id = %s and household_id = %s and recipe_id = %s "
        "returning {ret}"
    ).format(sets=sets, ret=sql.SQL(INGREDIENT_COLS))
    with failing_as("update recipe ingredient"):
        saved = await tx.maybe_one(
            query,
            (*(changes[c] for c in cols), ingredient_id, household_id, recipe_id),
            "update recipe ingredient",
        )
        await touch_recipe(tx, household_id, recipe_id)
        return saved


async def delete_ingredient(tx: Tx, household_id: str, ingredient_id: str) -> bool:
    with failing_as("delete recipe ingredient"):
        target = await tx.maybe_one(
            "select recipe_id::text as recipe_id from public.recipe_ingredients "
            "where id = %s and household_id = %s",
            (ingredient_id, household_id),
            "load recipe ingredient",
        )
        gone = await tx.rows(
            "delete from public.recipe_ingredients where id = %s "
            "and household_id = %s returning id",
            (ingredient_id, household_id),
        )
        if gone:
            await cleanup_for_subject(
                tx, household_id, "recipe_ingredient", ingredient_id
            )
        if gone and target:
            await touch_recipe(tx, household_id, str(target["recipe_id"]))
        return bool(gone)


async def lock_base_ingredient(tx: Tx, household_id: str, ingredient_id: str) -> bool:
    if not is_uuid(ingredient_id):
        return False
    with failing_as("lock recipe ingredient"):
        got = await tx.rows(
            "select id from public.recipe_ingredients where id = %s::uuid "
            "and household_id = %s::uuid for no key update",
            (ingredient_id, household_id),
        )
        return bool(got)


# ---- portions


async def get_portion(
    tx: Tx, household_id: str, recipe_id: str, user_id: str
) -> Row | None:
    with failing_as("load recipe portion"):
        return await tx.maybe_one(
            f"select {PORTION_COLS} from public.recipe_portions "  # noqa: S608 - fixed text
            "where household_id = %s and recipe_id = %s and user_id = %s",
            (household_id, recipe_id, user_id),
            "load recipe portion",
        )


async def list_portions(
    tx: Tx, household_id: str, recipe_ids: Sequence[str]
) -> list[Row]:
    """Every member's saved portions of the given recipes, in one read."""
    if not recipe_ids:
        return []
    with failing_as("list recipe portions"):
        return await tx.rows(
            f"select {PORTION_COLS} from public.recipe_portions "  # noqa: S608 - fixed text
            "where household_id = %s and recipe_id = any(%s::uuid[]) "
            "order by recipe_id, user_id",
            (household_id, list(recipe_ids)),
        )


async def upsert_portion(tx: Tx, row: Row) -> Row:
    with failing_as("save recipe portion"):
        return await tx.one(
            "insert into public.recipe_portions "  # noqa: S608 - fixed text
            "(recipe_id, household_id, user_id, portion_count) values (%s, %s, %s, %s) "
            "on conflict (recipe_id, user_id) do update set "
            "household_id = excluded.household_id, "
            "portion_count = excluded.portion_count "
            f"returning {PORTION_COLS}",
            (
                row["recipe_id"],
                row["household_id"],
                row["user_id"],
                row["portion_count"],
            ),
            "save recipe portion",
        )


# ---- imports


async def get_import(tx: Tx, household_id: str, recipe_id: str) -> Row | None:
    with failing_as("load recipe import"):
        return await tx.maybe_one(
            f"select {IMPORT_COLS} from public.recipe_imports "  # noqa: S608 - fixed text
            "where household_id = %s and recipe_id = %s",
            (household_id, recipe_id),
            "load recipe import",
        )


async def list_imports(tx: Tx, household_id: str) -> list[Row]:
    with failing_as("list recipe imports"):
        return await tx.rows(
            f"select {IMPORT_COLS} from public.recipe_imports "  # noqa: S608 - fixed text
            "where household_id = %s",
            (household_id,),
        )


async def upsert_import(tx: Tx, row: Row) -> Row:
    """``upsertImport``: an existing row keeps its dismissed mentions."""
    with failing_as("save recipe import"):
        return await tx.one(
            "insert into public.recipe_imports (recipe_id, household_id, "  # noqa: S608 - fixed text
            "source_kind, source_url, source_text, source_text_origin, transcript, "
            "credit, unresolved_lines, problems, dismissed_mentions, imported_at) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, "
            "%s::jsonb, %s) "
            "on conflict (recipe_id) do update set "
            "household_id = excluded.household_id, "
            "source_kind = excluded.source_kind, source_url = excluded.source_url, "
            "source_text = excluded.source_text, "
            "source_text_origin = excluded.source_text_origin, "
            "transcript = excluded.transcript, credit = excluded.credit, "
            "unresolved_lines = excluded.unresolved_lines, "
            "problems = excluded.problems, imported_at = excluded.imported_at "
            f"returning {IMPORT_COLS}",
            (
                row["recipe_id"],
                row["household_id"],
                row["source_kind"],
                row["source_url"],
                row["source_text"],
                row["source_text_origin"],
                row["transcript"],
                row["credit"],
                json.dumps(row["unresolved_lines"], ensure_ascii=False),
                json.dumps(row["problems"], ensure_ascii=False),
                json.dumps(row["dismissed_mentions"], ensure_ascii=False),
                row["imported_at"],
            ),
            "save recipe import",
        )


async def add_dismissed_mention(
    tx: Tx, household_id: str, recipe_id: str, key: str
) -> bool:
    with failing_as("dismiss recipe mention"):
        changed = await tx.rows(
            "update public.recipe_imports set dismissed_mentions = "
            "dismissed_mentions || jsonb_build_array(%s::text) "
            "where household_id = %s and recipe_id = %s "
            "and not dismissed_mentions @> jsonb_build_array(%s::text) "
            "returning recipe_id",
            (key, household_id, recipe_id, key),
        )
        if changed:
            return True
        present = await tx.rows(
            "select recipe_id from public.recipe_imports "
            "where household_id = %s and recipe_id = %s",
            (household_id, recipe_id),
        )
        return bool(present)


async def record_problems(
    tx: Tx, household_id: str, recipe_id: str, problems: Sequence[Row]
) -> None:
    with failing_as("record recipe problems"):
        await tx.rows(
            "update public.recipe_imports set problems = %s::jsonb "
            "where recipe_id = %s and household_id = %s returning recipe_id",
            (json.dumps(list(problems), ensure_ascii=False), recipe_id, household_id),
        )


# ---- favourites


async def set_favourite(
    tx: Tx, household_id: str, user_id: str, recipe_id: str, on: bool
) -> bool:
    with failing_as("set recipe favourite"):
        # Key share: a delete of the recipe waits for this write, or this one
        # finds it gone, never a favourite left pointing at nothing.
        found = await tx.rows(
            "select id from public.recipes where id = %s and household_id = %s "
            "for key share",
            (recipe_id, household_id),
        )
        if not found:
            return False
        if on:
            await tx.rows(
                "insert into public.recipe_favourites (household_id, user_id, "
                "recipe_id) values (%s, %s, %s) on conflict (user_id, recipe_id) "
                "do nothing returning recipe_id",
                (household_id, user_id, recipe_id),
            )
        else:
            await tx.rows(
                "delete from public.recipe_favourites where household_id = %s "
                "and user_id = %s and recipe_id = %s returning recipe_id",
                (household_id, user_id, recipe_id),
            )
        return True


async def list_favourites(tx: Tx, household_id: str, user_id: str) -> list[str]:
    with failing_as("list recipe favourites"):
        got = await tx.rows(
            "select recipe_id::text as recipe_id from public.recipe_favourites "
            "where household_id = %s and user_id = %s "
            "order by created_at asc, recipe_id asc",
            (household_id, user_id),
        )
        return [str(r["recipe_id"]) for r in got]


# ---- each person's version (recipe_variant_overrides)


async def list_overrides(tx: Tx, household_id: str, recipe_id: str) -> list[Row]:
    if not is_uuid(recipe_id):
        return []
    with failing_as("list recipe versions"):
        return await tx.rows(
            f"select {OVERRIDE_COLS} from public.recipe_variant_overrides "  # noqa: S608 - fixed text
            "where household_id = %s and recipe_id = %s "
            "order by created_at asc, id asc",
            (household_id, recipe_id),
        )


async def list_overrides_for_recipes(
    tx: Tx, household_id: str, recipe_ids: Sequence[str]
) -> list[Row]:
    if not recipe_ids:
        return []
    with failing_as("list recipe versions"):
        return await tx.rows(
            f"select {OVERRIDE_COLS} from public.recipe_variant_overrides "  # noqa: S608 - fixed text
            "where household_id = %s and recipe_id = any(%s::uuid[]) "
            "order by created_at asc, id asc",
            (household_id, list(recipe_ids)),
        )


async def list_overrides_by_food(tx: Tx, household_id: str, food_id: str) -> list[Row]:
    if not is_uuid(food_id):
        return []
    with failing_as("list recipe versions"):
        return await tx.rows(
            f"select {OVERRIDE_COLS} from public.recipe_variant_overrides "  # noqa: S608 - fixed text
            "where household_id = %s and food_id = %s::uuid "
            "order by created_at asc, id asc",
            (household_id, food_id),
        )


async def lock_versions(tx: Tx, recipe_id: str) -> None:
    with failing_as("lock recipe versions"):
        await advisory_xact_lock_shared(tx, align_lock_key(recipe_id))


async def lock_align(tx: Tx, recipe_id: str) -> None:
    """``recipeAlignTransaction``: the align lock exclusive, then the recipe row."""
    await advisory_xact_lock(tx, align_lock_key(recipe_id))
    if is_uuid(recipe_id):
        await tx.execute(
            "select id from public.recipes where id = %s::uuid for no key update",
            (recipe_id,),
        )


async def read_override_for_ingredient(
    tx: Tx, household_id: str, recipe_id: str, user_id: str, ingredient_id: str
) -> Row | None:
    """The person's row for one base ingredient, under its version lock."""
    await advisory_xact_lock(tx, version_lock_key(recipe_id, user_id, ingredient_id))
    # Locked, so a merge repointing its food meanwhile is waited for and read: the
    # food it carries forward is never the merged-away one.
    return await tx.maybe_one(
        f"select {OVERRIDE_COLS} from public.recipe_variant_overrides "  # noqa: S608 - fixed text
        "where household_id = %s::uuid and recipe_id = %s::uuid "
        "and user_id = %s::uuid and ingredient_id = %s::uuid for update",
        (household_id, recipe_id, user_id, ingredient_id),
        "read recipe version",
    )


async def insert_override(tx: Tx, row: Row) -> Row:
    """``saveOverride``'s insert: an add replaces the person's earlier add of that
    food, a base row their earlier row for that ingredient."""
    if row["ingredient_id"] is None:
        conflict = (
            "on conflict (recipe_id, user_id, food_id) where action = 'add' "
            "do update set amount = excluded.amount, unit = excluded.unit, "
            "display_name = excluded.display_name, updated_at = now() "
        )
    else:
        conflict = (
            "on conflict (recipe_id, user_id, ingredient_id) "
            "where ingredient_id is not null do update set "
            "action = excluded.action, amount = excluded.amount, "
            "unit = excluded.unit, food_id = excluded.food_id, "
            "display_name = excluded.display_name, updated_at = now() "
        )
    return await tx.one(
        "insert into public.recipe_variant_overrides (id, household_id, "  # noqa: S608 - fixed text
        "recipe_id, user_id, ingredient_id, action, amount, unit, food_id, "
        "display_name) select %s::uuid, r.household_id, r.id, %s::uuid, %s::uuid, "
        "%s::text, %s::numeric, %s::text, %s::uuid, %s::text "
        "from public.recipes r where r.id = %s::uuid and r.household_id = %s::uuid "
        f"{conflict}returning {OVERRIDE_COLS}",
        (
            row["id"],
            row["user_id"],
            row["ingredient_id"],
            row["action"],
            row["amount"],
            row["unit"],
            row["food_id"],
            row["display_name"],
            row["recipe_id"],
            row["household_id"],
        ),
        "save recipe version",
    )


async def delete_override(
    tx: Tx, household_id: str, recipe_id: str, user_id: str, ref: str
) -> bool:
    if not is_uuid(ref):
        return False
    with failing_as("delete recipe version"):
        await advisory_xact_lock_shared(tx, align_lock_key(recipe_id))
        got = await tx.rows(
            "delete from public.recipe_variant_overrides where household_id = %s "
            "and recipe_id = %s::uuid and user_id = %s::uuid "
            "and (id = %s::uuid or ingredient_id = %s::uuid) returning id",
            (household_id, recipe_id, user_id, ref, ref),
        )
        return bool(got)


async def delete_override_if_unchanged(tx: Tx, household_id: str, row: Row) -> bool:
    if not is_uuid(row["id"]):
        return False
    with failing_as("delete recipe version"):
        await advisory_xact_lock_shared(tx, align_lock_key(row["recipe_id"]))
        got = await tx.rows(
            "delete from public.recipe_variant_overrides where household_id = %s "
            "and id = %s::uuid and recipe_id = %s::uuid and user_id = %s::uuid "
            "and action = %s::text "
            "and amount::float8 is not distinct from %s::float8 "
            "and unit is not distinct from %s::text "
            "and food_id is not distinct from %s::uuid "
            "and display_name is not distinct from %s::text returning id",
            (
                household_id,
                row["id"],
                row["recipe_id"],
                row["user_id"],
                row["action"],
                row["amount"],
                row["unit"],
                row["food_id"],
                row["display_name"],
            ),
        )
        return bool(got)


async def clear_variant(tx: Tx, household_id: str, recipe_id: str, user_id: str) -> int:
    with failing_as("clear recipe version"):
        await advisory_xact_lock_shared(tx, align_lock_key(recipe_id))
        got = await tx.rows(
            "delete from public.recipe_variant_overrides where household_id = %s "
            "and recipe_id = %s::uuid and user_id = %s::uuid returning id",
            (household_id, recipe_id, user_id),
        )
        return len(got)


async def lock_aligns_for_person(tx: Tx, user_id: str) -> None:
    """``lockRecipeAlignsForPerson``: the align lock of every recipe the person has
    a version of, shared, in sorted key order."""
    got = await tx.rows(
        "select distinct recipe_id::text as recipe_id "
        "from public.recipe_variant_overrides where user_id = %s::uuid",
        (user_id,),
    )
    for key in sorted(align_lock_key(str(r["recipe_id"])) for r in got):
        await advisory_xact_lock_shared(tx, key)


# ---- the week plan (``db/plans.ts``)

# date::text keeps the calendar day as written, whatever the session zone.
PLAN_COLS = (
    "id::text as id, household_id::text as household_id, "
    "recipe_id::text as recipe_id, date::text as date, slot, servings, "
    "member_ids::text[] as member_ids, created_by::text as created_by, created_at"
)
PLAN_RULE_COLS = (
    "id::text as id, household_id::text as household_id, "
    "recipe_id::text as recipe_id, meal, servings, starts_on::text as starts_on, "
    "rule, days::int[] as days, ends_on::text as ends_on, "
    "skipped_on::text[] as skipped_on, member_ids::text[] as member_ids, "
    "created_by::text as created_by, created_at"
)
# Day, then breakfast to snack, then the order they were planned in.
PLAN_ORDER = (
    "date, case slot when 'breakfast' then 0 when 'lunch' then 1 "
    "when 'dinner' then 2 else 3 end, created_at, id"
)


def plan_lock_key(operation: str, household_id: str) -> str:
    """``planTransaction``'s key: one planning write of a kind per household."""
    return f"{operation}:{household_id}"


async def lock_household_plans(tx: Tx, household_id: str) -> None:
    """``lockHouseholdPlans``: the key ``planTransaction("plan-recipe")`` takes."""
    await advisory_xact_lock(tx, plan_lock_key("plan-recipe", household_id))


async def plan_rows_between(
    tx: Tx, household_id: str, date_from: str, date_to: str
) -> list[Row]:
    return await tx.rows(
        f"select {PLAN_COLS} from public.recipe_plans "  # noqa: S608 - fixed text
        "where household_id = %s and date between %s::date and %s::date "
        f"order by {PLAN_ORDER}",
        (household_id, date_from, date_to),
    )


async def rule_rows_between(
    tx: Tx, household_id: str, date_from: str, date_to: str
) -> list[Row]:
    """``rulesInRange``: the repeats that cover any day from ``date_from`` to
    ``date_to``."""
    return await tx.rows(
        f"select {PLAN_RULE_COLS} from public.plan_rules "  # noqa: S608 - fixed text
        "where household_id = %s and starts_on <= %s::date "
        "and (ends_on is null or ends_on >= %s::date) order by created_at, id",
        (household_id, date_to, date_from),
    )


async def locked_rule_row(tx: Tx, household_id: str, rule_id: str) -> Row | None:
    """``lockedRule``: a repeat with its row locked."""
    return await tx.maybe_one(
        f"select {PLAN_RULE_COLS} from public.plan_rules "  # noqa: S608 - fixed text
        "where household_id = %s and id = %s::uuid for update",
        (household_id, rule_id),
        "get plan rule",
    )


async def skip_rule_day(tx: Tx, household_id: str, rule_id: str, date: str) -> None:
    await tx.execute(
        "update public.plan_rules set skipped_on = ("
        "select coalesce(array_agg(d order by d), '{}'::date[]) from ("
        "select distinct d from unnest(array_append(skipped_on, %s::date)) as d"
        ") days), updated_at = now() where household_id = %s and id = %s::uuid",
        (date, household_id, rule_id),
    )


async def one_offs_from(
    tx: Tx, household_id: str, recipe_id: str, slot: str, starts_on: str
) -> list[Row]:
    """``absorbOneOffs``'s read: the one-offs of a recipe and meal from a day on,
    locked."""
    return await tx.rows(
        "select id::text as id, date::text as date from public.recipe_plans "
        "where household_id = %s and recipe_id = %s::uuid and slot = %s::text "
        "and date >= %s::date order by created_at, id for update",
        (household_id, recipe_id, slot, starts_on),
    )


async def insert_plan_row(tx: Tx, row: Row) -> Row | None:
    """A one-off made from a day of a repeat (``moveRuleDay``)."""
    return await tx.maybe_one(
        "insert into public.recipe_plans (id, household_id, recipe_id, date, slot, "  # noqa: S608 - fixed text
        "servings, member_ids, created_by) values (%s::uuid, %s::uuid, %s::uuid, "
        "%s::date, %s::text, %s::numeric, %s::uuid[], %s::uuid) "
        f"returning {PLAN_COLS}",
        (
            row["id"],
            row["household_id"],
            row["recipe_id"],
            row["date"],
            row["slot"],
            row["servings"],
            list(row["member_ids"]),
            row["created_by"],
        ),
        "move plan",
    )


async def insert_plan_of_saved_recipe(tx: Tx, row: Row) -> Row | None:
    """``addPlan``'s insert: selecting from saved recipes keeps another household's
    recipe, or a draft, from being planned (no row, no insert)."""
    return await tx.maybe_one(
        "insert into public.recipe_plans (id, household_id, recipe_id, date, slot, "  # noqa: S608 - fixed text
        "servings, member_ids, created_by) select %s::uuid, r.household_id, r.id, "
        "%s::date, %s::text, %s::numeric, %s::uuid[], %s::uuid "
        "from public.recipes r where r.id = %s::uuid and r.household_id = %s::uuid "
        f"and r.verification = 'verified' returning {PLAN_COLS}",
        (
            row["id"],
            row["date"],
            row["slot"],
            row["servings"],
            list(row["member_ids"]),
            row["created_by"],
            row["recipe_id"],
            row["household_id"],
        ),
        "plan recipe",
    )


async def get_plan_row(
    tx: Tx, household_id: str, plan_id: str, *, for_update: bool = False
) -> Row | None:
    lock = " for update" if for_update else ""
    return await tx.maybe_one(
        f"select {PLAN_COLS} from public.recipe_plans "  # noqa: S608 - fixed text
        f"where household_id = %s and id = %s::uuid{lock}",
        (household_id, plan_id),
        "get plan",
    )


async def move_plan_row(
    tx: Tx,
    household_id: str,
    plan_id: str,
    date: str,
    slot: str,
    servings: float | None,
) -> Row | None:
    return await tx.maybe_one(
        "update public.recipe_plans set date = %s::date, slot = %s::text, "  # noqa: S608 - fixed text
        "servings = coalesce(%s::numeric, servings) "
        "where household_id = %s and id = %s::uuid "
        f"returning {PLAN_COLS}",
        (date, slot, servings, household_id, plan_id),
        "move plan",
    )


async def set_plan_servings(
    tx: Tx, household_id: str, plan_id: str, servings: float
) -> Row | None:
    return await tx.maybe_one(
        "update public.recipe_plans set servings = %s::numeric "  # noqa: S608 - fixed text
        f"where household_id = %s and id = %s::uuid returning {PLAN_COLS}",
        (servings, household_id, plan_id),
        "update plan servings",
    )


async def delete_plan_row(tx: Tx, household_id: str, plan_id: str) -> bool:
    got = await tx.rows(
        "delete from public.recipe_plans where household_id = %s and id = %s::uuid "
        "returning id",
        (household_id, plan_id),
    )
    return len(got) > 0


async def rules_of_recipe_meal(
    tx: Tx, household_id: str, recipe_id: str, slot: str
) -> list[Row]:
    """Every repeat of a recipe and meal, ended ones too (``addRule``'s clash
    check)."""
    return await tx.rows(
        f"select {PLAN_RULE_COLS} from public.plan_rules "  # noqa: S608 - fixed text
        "where household_id = %s::uuid and recipe_id = %s::uuid and meal = %s::text",
        (household_id, recipe_id, slot),
    )


async def insert_rule_of_saved_recipe(tx: Tx, row: Row) -> Row | None:
    return await tx.maybe_one(
        "insert into public.plan_rules (id, household_id, recipe_id, meal, servings, "  # noqa: S608 - fixed text
        "starts_on, rule, days, member_ids, created_by, ends_on, skipped_on) "
        "select %s::uuid, r.household_id, r.id, %s::text, %s::numeric, %s::date, "
        "%s::text, %s::int[]::smallint[], %s::uuid[], %s::uuid, %s::date, "
        "%s::text[]::date[] from public.recipes r where r.id = %s::uuid "
        "and r.household_id = %s::uuid and r.verification = 'verified' "
        f"returning {PLAN_RULE_COLS}",
        (
            row["id"],
            row["slot"],
            row["servings"],
            row["starts_on"],
            row["repeat"],
            list(row["days"]),
            list(row["member_ids"]),
            row["created_by"],
            row["ends_on"],
            list(row["skipped_on"]),
            row["recipe_id"],
            row["household_id"],
        ),
        "plan recipe",
    )


async def get_rule_row(tx: Tx, household_id: str, rule_id: str) -> Row | None:
    return await tx.maybe_one(
        f"select {PLAN_RULE_COLS} from public.plan_rules "  # noqa: S608 - fixed text
        "where household_id = %s and id = %s::uuid",
        (household_id, rule_id),
        "get plan rule",
    )


async def open_rule_rows(tx: Tx, household_id: str) -> list[Row]:
    return await tx.rows(
        f"select {PLAN_RULE_COLS} from public.plan_rules "  # noqa: S608 - fixed text
        "where household_id = %s and ends_on is null order by created_at, id",
        (household_id,),
    )


async def delete_rule_row(tx: Tx, household_id: str, rule_id: str) -> bool:
    got = await tx.rows(
        "delete from public.plan_rules where household_id = %s and id = %s::uuid "
        "returning id",
        (household_id, rule_id),
    )
    return len(got) > 0


async def end_rule_row(
    tx: Tx, household_id: str, rule_id: str, last_day: str
) -> Row | None:
    """Ending from a later day never brings an earlier end back."""
    return await tx.maybe_one(
        "update public.plan_rules set ends_on = least(coalesce(ends_on, %s::date), "  # noqa: S608 - fixed text
        "%s::date), updated_at = now() where household_id = %s and id = %s::uuid "
        f"returning {PLAN_RULE_COLS}",
        (last_day, last_day, household_id, rule_id),
        "end plan rule",
    )


# ======== share links (``db/share-links.ts``)

# token_hash is deliberately not selected: nothing outside the table needs it.
SHARE_LINK_COLS = (
    "id, household_id, kind, target_id, created_by, created_at, expires_at, revoked_at"
)


async def insert_share_link(
    tx: Tx,
    *,
    link_id: str,
    household_id: str,
    kind: str,
    target_id: str | None,
    token_hash: str,
    created_by: str | None,
    expires_at: str | None,
) -> Row:
    with failing_as("create share link"):
        row = await tx.maybe_one(
            "insert into public.share_links (id, household_id, kind, target_id, "  # noqa: S608 - fixed text
            "token_hash, created_by, expires_at) values (%s::uuid, %s, %s, %s, %s, "
            f"%s, %s::timestamptz) returning {SHARE_LINK_COLS}",
            (
                link_id,
                household_id,
                kind,
                target_id,
                token_hash,
                created_by,
                expires_at,
            ),
            "create share link",
        )
    if row is None:
        raise RuntimeError("Failed to create share link: no row returned")
    return row


async def find_share_link_by_hash(tx: Tx, token_hash: str) -> Row | None:
    with failing_as("load share link"):
        return await tx.maybe_one(
            f"select {SHARE_LINK_COLS} from public.share_links "  # noqa: S608 - fixed text
            "where token_hash = %s",
            (token_hash,),
            "load share link",
        )


async def list_share_links(
    tx: Tx, household_id: str, now_iso: str, *, include_inactive: bool = False
) -> list[Row]:
    with failing_as("list share links"):
        return await tx.rows(
            f"select {SHARE_LINK_COLS} from public.share_links "  # noqa: S608 - fixed text
            "where household_id = %s and (%s::boolean or (revoked_at is null and "
            "(expires_at is null or expires_at > %s::timestamptz))) "
            "order by created_at desc, id desc",
            (household_id, include_inactive, now_iso),
        )


async def revoke_share_link(
    tx: Tx, household_id: str, link_id: str, now_iso: str
) -> Row | None:
    # An id from a tool call may not be a uuid; Postgres would fail the cast rather
    # than find nothing.
    if not is_uuid(link_id):
        return None
    with failing_as("revoke share link"):
        return await tx.maybe_one(
            "update public.share_links set revoked_at = coalesce(revoked_at, "  # noqa: S608 - fixed text
            "%s::timestamptz) where household_id = %s and id = %s "
            f"returning {SHARE_LINK_COLS}",
            (now_iso, household_id, link_id),
            "revoke share link",
        )


async def saved_ingredient_names(tx: Tx, household_id: str) -> list[str]:
    """The saved recipes' ingredient names, the recipe half of foods'
    ``householdFoodNames``."""
    with failing_as("list household food names"):
        found = await tx.rows(
            "select i.display_name from public.recipe_ingredients i"
            " join public.recipes r on r.id = i.recipe_id"
            " where i.household_id = %s and r.verification = 'verified'"
            " order by r.name, i.sort_order, i.created_at, i.id::text",
            (household_id,),
        )
    return [str(r["display_name"]) for r in found]


# ---- the draft sweep


async def household_ids(tx: Tx) -> list[str]:
    """``listHouseholdsForRecipeSweep``: every household's id."""
    with failing_as("list households for the recipe sweep"):
        rows = await tx.rows("select id::text as id from public.households order by id")
    return [str(r["id"]) for r in rows]


# ---- fetch memory (``db/fetch-memory.ts``)

_REFUSAL_COLS = "host, status, refused_at, expires_at"
_DEAD_LINK_COLS = "url_hash, url, status, seen_at, expires_at"


async def get_refusal(tx: Tx, household_id: str, host: str, now_iso: str) -> Row | None:
    """The host's unexpired refusal."""
    rows = await tx.rows(
        f"select {_REFUSAL_COLS} from public.fetch_host_refusals "  # noqa: S608 - fixed text
        "where household_id = %s and host = %s and expires_at > %s::timestamptz",
        (household_id, host, now_iso),
    )
    return rows[0] if rows else None


async def record_refusal(
    tx: Tx, household_id: str, host: str, status: int, now_iso: str, expires_iso: str
) -> None:
    await tx.execute(
        "insert into public.fetch_host_refusals "
        "(household_id, host, status, refused_at, expires_at) "
        "values (%s, %s, %s, %s::timestamptz, %s::timestamptz) "
        "on conflict (household_id, host) do update set status = excluded.status, "
        "refused_at = excluded.refused_at, expires_at = excluded.expires_at",
        (household_id, host, status, now_iso, expires_iso),
    )


async def clear_refusal(tx: Tx, household_id: str, host: str) -> None:
    await tx.execute(
        "delete from public.fetch_host_refusals where household_id = %s and host = %s",
        (household_id, host),
    )


async def list_live_refusal_hosts(tx: Tx, household_id: str, now_iso: str) -> list[str]:
    """``listAllRefusalHosts``: every refusal still in force, newest first."""
    rows = await tx.rows(
        "select host from public.fetch_host_refusals where household_id = %s "
        "and expires_at > %s::timestamptz order by refused_at desc, host desc",
        (household_id, now_iso),
    )
    return [str(r["host"]) for r in rows]


async def clear_live_refusals(tx: Tx, household_id: str, now_iso: str) -> int:
    """Every refusal still in force (``listRefusals``' rows), gone; how many."""
    rows = await tx.rows(
        "delete from public.fetch_host_refusals where household_id = %s "
        "and expires_at > %s::timestamptz returning host",
        (household_id, now_iso),
    )
    return len(rows)


async def get_dead_link(
    tx: Tx, household_id: str, url_hash: str, now_iso: str
) -> Row | None:
    """The link's dead-link row: a 410 forever, a 404 until it expires."""
    rows = await tx.rows(
        f"select {_DEAD_LINK_COLS} from public.dead_links "  # noqa: S608 - fixed text
        "where household_id = %s and url_hash = %s "
        "and (expires_at is null or expires_at > %s::timestamptz)",
        (household_id, url_hash, now_iso),
    )
    return rows[0] if rows else None


async def record_dead_link(
    tx: Tx,
    household_id: str,
    url_hash: str,
    url: str,
    status: int,
    now_iso: str,
    expires_iso: str | None,
) -> None:
    """A 410 stays a 410 (no expiry); a 404 is remembered until ``expires_iso``."""
    await tx.execute(
        "insert into public.dead_links "
        "(household_id, url_hash, url, status, seen_at, expires_at) "
        "values (%s, %s, %s, %s, %s::timestamptz, %s::timestamptz) "
        "on conflict (household_id, url_hash) do update set url = excluded.url, "
        "seen_at = excluded.seen_at, status = case "
        "when dead_links.status = 410 then dead_links.status "
        "when excluded.status = 410 then excluded.status else excluded.status end, "
        "expires_at = case when dead_links.status = 410 then null "
        "when excluded.status = 410 then null else excluded.expires_at end",
        (household_id, url_hash, url, status, now_iso, expires_iso),
    )


async def clear_dead_link(tx: Tx, household_id: str, url_hash: str) -> None:
    await tx.execute(
        "delete from public.dead_links where household_id = %s and url_hash = %s",
        (household_id, url_hash),
    )


_SWEEP_REFUSALS: LiteralString = (
    "delete from public.fetch_host_refusals where ctid in (select ctid "
    "from public.fetch_host_refusals where expires_at <= %s::timestamptz limit %s) "
    "returning 1 as _"
)
_SWEEP_DEAD_LINKS: LiteralString = (
    "delete from public.dead_links where ctid in (select ctid from public.dead_links "
    "where expires_at is not null and expires_at <= %s::timestamptz limit %s) "
    "returning 1 as _"
)


async def sweep_fetch_memory(tx: Tx, now_iso: str, batch_size: int) -> int:
    """Delete every expired refusal and 404, ``batch_size`` rows a statement, in
    one transaction; how many went. A 410 never expires."""
    total = 0
    for statement in (_SWEEP_REFUSALS, _SWEEP_DEAD_LINKS):
        for _ in range(10_000):
            deleted = await tx.rows(statement, (now_iso, batch_size))
            total += len(deleted)
            if len(deleted) < batch_size:
                break
    return total


# ---- the social readers' status (``db/social-readers.ts``)


async def reader_status(tx: Tx, household_id: str) -> list[Row]:
    return await tx.rows(
        "select reader, last_success_at, last_failure_at, last_failure_reason "
        "from public.social_reader_status where household_id = %s",
        (household_id,),
    )


async def record_reader_success(
    tx: Tx, household_id: str, reader: str, at_iso: str
) -> None:
    await tx.execute(
        "insert into public.social_reader_status (household_id, reader, last_success_at) "
        "values (%s, %s, %s::timestamptz) on conflict (household_id, reader) do update "
        "set last_success_at = excluded.last_success_at",
        (household_id, reader, at_iso),
    )


async def record_reader_failure(
    tx: Tx, household_id: str, reader: str, at_iso: str, reason: str
) -> None:
    await tx.execute(
        "insert into public.social_reader_status "
        "(household_id, reader, last_failure_at, last_failure_reason) "
        "values (%s, %s, %s::timestamptz, %s) on conflict (household_id, reader) do update "
        "set last_failure_at = excluded.last_failure_at, "
        "last_failure_reason = excluded.last_failure_reason",
        (household_id, reader, at_iso, reason),
    )
