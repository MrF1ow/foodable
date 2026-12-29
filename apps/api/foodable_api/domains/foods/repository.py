"""SQL for ``foods``, ``food_barcodes`` and ``food_aliases``, run as the caller in
one transaction (``db/foods.ts``).

``FoodsStore`` is the store the service's flows take: every method runs in the
transaction it was opened with, so a flow (a merge, an upsert) commits or rolls back
as one. Numbers are bound as float8, as Bun.sql binds a JS number, so a value both
servers store is the same numeric.
"""

import itertools
import json
import uuid
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal, LiteralString, cast

from psycopg import sql
from psycopg.types.json import Jsonb

from foodable_api.core import dismissals
from foodable_api.core import product_score as ps
from foodable_api.core.db import Tx, failing_as
from foodable_api.core.ids import is_pg_uuid
from foodable_api.core.js_number import js_json, math_round
from foodable_api.core.mcp import in_tool_call
from foodable_api.core.quantity import (
    convert_quantity,
    dimension_of,
    from_grams,
    is_quantity_unit,
    to_grams,
)

FOOD_COLS = (
    "id, household_id, kind, name, normalized_name, brand, default_unit, "
    "grams_per_each, grams_per_ml, serving_label, serving_amount, serving_unit, "
    "nutrition_basis, calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g, "
    "saturated_fat_g, alcohol_g, caffeine_mg, nutrition_source, off_nutrient_levels, "
    "allergens, off_source_id, generic_food_id, usual_product_id, usual_store_id, "
    "usual_amount, usual_unit, restock_schedule, restock_every_weeks, restock_paused, "
    "restock_when_low, restock_low_level, last_restocked_on::text as "
    "last_restocked_on, usual_added_at, nutriscore_grade, nova_group, ecoscore_grade, "
    "additives_tags, allergens_tags, traces_tags, ingredients_analysis_tags, "
    "labels_tags, off_quality_fetched_at, "
    "fallback_product_id, fallback_off_code, fallback_off::text as fallback_off, "
    "concept, concept_source, quick_logged, ai_made, "
    "created_by, archived_at, created_at, updated_at"
)

FoodLock = Literal["update", "no key update", "key share"]
# One statement takes a run of foods of one mode in id order: the rows are locked as
# the sort hands them over, so the order is the one a lock per food gave. It reads
# each id as the caller spelled it (a uuid has more than one spelling).
_FOOD_LOCKS: dict[FoodLock, LiteralString] = {
    "update": "select i.raw as id, f.archived_at from unnest(%s::text[]) as i(raw) "
    "join public.foods f on f.id = i.raw::uuid and f.household_id = %s "
    "order by f.id for update of f",
    "no key update": "select i.raw as id, f.archived_at "
    "from unnest(%s::text[]) as i(raw) "
    "join public.foods f on f.id = i.raw::uuid and f.household_id = %s "
    "order by f.id for no key update of f",
    "key share": "select i.raw as id, f.archived_at "
    "from unnest(%s::text[]) as i(raw) "
    "join public.foods f on f.id = i.raw::uuid and f.household_id = %s "
    "order by f.id for key share of f",
}
# The same statements that never wait: a row another transaction holds in a mode that
# conflicts is left out (``lock_foods_free``).
_FOOD_LOCKS_FREE: dict[FoodLock, LiteralString] = dict(_FOOD_LOCKS)
_FOOD_LOCKS_FREE["update"] += " skip locked"
_FOOD_LOCKS_FREE["no key update"] += " skip locked"
_FOOD_LOCKS_FREE["key share"] += " skip locked"
_LOCK_STRENGTH: dict[FoodLock, int] = {"key share": 0, "no key update": 1, "update": 2}


def stronger_lock(held: FoodLock | None, wanted: FoodLock) -> FoodLock:
    """The stronger of two row lock modes (a row asked for twice takes the one that
    covers both, so it is never raised later)."""
    if held is None or _LOCK_STRENGTH[wanted] > _LOCK_STRENGTH[held]:
        return wanted
    return held


def widen_locks(
    held: Mapping[str, FoodLock], wanted: Mapping[str, FoodLock]
) -> dict[str, FoodLock]:
    """``held`` with every lock of ``wanted`` it does not cover."""
    out = dict(held)
    for food_id, mode in wanted.items():
        out[food_id] = stronger_lock(out.get(food_id), mode)
    return out


# Every table whose ``food_id`` a merge moves to the kept food (``REF_TABLES``).
REF_TABLES = (
    "fridge_items",
    "grocery_lines",
    "recipe_ingredients",
    "recipe_variant_overrides",
    "member_dislikes",
    "stock_movements",
    "meal_items",
)

_NUMERIC = frozenset(
    {
        "grams_per_each",
        "grams_per_ml",
        "serving_amount",
        "calories",
        "protein_g",
        "carbs_g",
        "fat_g",
        "fiber_g",
        "sugar_g",
        "saturated_fat_g",
        "alcohol_g",
        "caffeine_mg",
        "usual_amount",
        "restock_low_level",
    }
)
_TEXT_ARRAYS = frozenset(
    {
        "allergens",
        "additives_tags",
        "allergens_tags",
        "traces_tags",
        "ingredients_analysis_tags",
        "labels_tags",
    }
)


def numeric(value: float | int | None) -> float | None:
    """A JS number as Bun.sql binds it: a float8, which Postgres casts to the
    numeric column at 15 significant digits (``0.1 + 0.2`` is stored as ``0.3``).
    An integer is made a double first, as JSON gives JS one (``2**53 + 1`` is
    ``2**53``)."""
    if value is None:
        return None
    return float(value)


def _escape_like(text: str) -> str:
    """``text`` as the text of a ``like`` pattern: ``\\``, ``%`` and ``_`` stand for
    themselves."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _param(column: str, value: Any) -> Any:
    if value is None:
        return None
    if column in _NUMERIC:
        return numeric(value)
    if column == "off_nutrient_levels":
        return Jsonb(js_json(value))
    return value


def _placeholder(column: str) -> sql.Composable:
    if column in _TEXT_ARRAYS:
        return sql.SQL("%s::text[]")
    return sql.SQL("%s")


# The most rows of one concept a search loads for a food: the closest names, which
# the caller then judges (``service.pick_from_ingredient``).
OFF_CANDIDATES = 200
# What JavaScript's ``parseFloat`` skips before a number, as a Postgres bracket list
# (``core.js_text.JS_WHITESPACE``).
_JS_SPACE: LiteralString = (
    "\\t\\n\\v\\f\\r \\u00a0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f"
    "\\u3000\\ufeff"
)


# What a lookup reads a per-100 macro from (``core.food_source._adapt_off_product``): a
# document with an ``aggregated_set`` object has its nutriments rebuilt from it alone,
# the flat ``nutriments`` ignored, and the value is that nutrient's ``value`` whatever
# the set's ``per`` and the block's ``unit`` say (they only decide the serving
# figures); any other document keeps its flat ``nutriments``. A wrong type anywhere on
# either path is a missing value (``#>`` answers null, it never raises), as the reader
# reads it.
_OFF_AGGREGATED: LiteralString = (
    "select jsonb_typeof(p.product #> '{nutrition,aggregated_set}') = 'object' "
    "as aggregated offset 0"
)


def _off_macro(nutrient: LiteralString, flat: LiteralString) -> LiteralString:
    """The JSON value a lookup reads the per-100 ``nutrient`` from, null if none."""
    return (
        "case when a.aggregated then p.product #> '{nutrition,aggregated_set,nutrients,"
        + nutrient
        + ",value}' else p.product #> '{nutriments,"
        + flat
        + "}' end"
    )


# A regular expression for what ``parseFloat`` reads off the start of a text: the
# whitespace it skips, a sign and a decimal literal with its exponent
# (``food_source._parse_float``; "Infinity" is infinity to it and no number to a lookup).
_JS_NUMBER: LiteralString = (
    "'^[" + _JS_SPACE + "]*([+-]?(?:[0-9]+[.]?[0-9]*|[.][0-9]+)(?:[eE][+-]?[0-9]+)?)'"
)


def _off_macro_ok(value: LiteralString) -> LiteralString:
    """A necessary test for a per-100 macro (``value``, a ``jsonb`` or null) as a
    lookup reads it (``food_source.num``): a JSON number, or a text that starts as one
    (a ``parseFloat`` prefix), that is not below zero once rounded to one decimal (so
    -0.05 still is zero, as the reader makes it) and that ten times over still fits a
    double. It never raises on a wrong type. It is loose only where the reader needs
    more than a database can say cheaply: a text with an exponent, a number within a
    tenth of a percent of that edge and a negative text of over a thousand characters
    pass, and the reader drops the ones that are infinite."""
    text = "(" + value + " #>> '{}')"
    literal = "substring(" + text + " from " + _JS_NUMBER + ")"
    return (
        "(case jsonb_typeof("
        + value
        + ") when 'number' then "
        + text
        + "::numeric between -0.0500000000000001 and 1.8e307 "
        + "when 'string' then (case when "
        + literal
        + " is null then false when "
        + literal
        + " ~ '^[+]?0*[1-9]([0-9]{100}){3}[0-9]{8}' then false when "
        + literal
        + " !~ '^-' then true when "
        + literal
        + " ~ '[eE]' then true when length("
        + literal
        + ") > 1000 then true else substring("
        + literal
        + " from 2)::numeric <= 0.0500000000000001 end) else false end)"
    )


_OFF_MACROS: LiteralString = (
    "select "
    + _off_macro("energy-kcal", "energy-kcal_100g")
    + " as kcal, "
    + _off_macro("proteins", "proteins_100g")
    + " as protein, "
    + _off_macro("carbohydrates", "carbohydrates_100g")
    + " as carbs, "
    + _off_macro("fat", "fat_100g")
    + " as fat offset 0"
)
_OFF_HAS_FOUR_MACROS: LiteralString = (
    _off_macro_ok("m.kcal")
    + " and "
    + _off_macro_ok("m.protein")
    + " and "
    + _off_macro_ok("m.carbs")
    + " and "
    + _off_macro_ok("m.fat")
)
# ``obsolete`` as OFF writes it: true, 1, "on", "1" or "true" (``service.off_obsolete``
# reads the same ones).
_OFF_NOT_OBSOLETE: LiteralString = (
    "coalesce(lower(p.product->>'obsolete'), '') not in ('true', '1', 'on')"
)
_OFF_CONCEPT_QUERY: LiteralString = (
    "select w.food_id::text as food_id, c.code, c.product, c.last_modified_t, "  # noqa: S608 - fixed text
    "c.concept, c.similarity, "
    # The second similarity: the product's name to the ingredient's own name (its id
    # as words when it has no English name), for the 200 rows kept only.
    "similarity(lower(coalesce(nullif(d.doc->>'product_name_en', ''), "
    "nullif(d.doc->>'product_name', ''), '')), "
    "lower(coalesce(nullif(n.name_en, ''), "
    "replace(regexp_replace(w.concept, '^[^:]*:', ''), '-', ' ')))) "
    "as ingredient_similarity "
    "from unnest(%s::uuid[], %s::text[], %s::text[]) as w(food_id, concept, name) "
    "cross join lateral (select p.code, p.product::text as product, "
    "p.last_modified_t, p.concept, "
    "similarity(lower(coalesce(nullif(p.product->>'product_name_en', ''), "
    "nullif(p.product->>'product_name', ''), '')), lower(w.name)) as similarity "
    "from public.off_products p cross join lateral (" + _OFF_AGGREGATED + ") a "
    "cross join lateral (" + _OFF_MACROS + ") m "
    "where p.concept = w.concept and "
    + _OFF_HAS_FOUR_MACROS
    + " and "
    + _OFF_NOT_OBSOLETE
    + " order by similarity desc, p.last_modified_t desc, p.code asc limit %s) c "
    "cross join lateral (select c.product::jsonb as doc) d "
    "left join public.off_concepts n on n.id = w.concept "
    # A concept the taxonomy no longer has counts as none (once a taxonomy is loaded).
    "where exists (select 1 from public.off_concepts k where k.id = w.concept) "
    "or not exists (select 1 from public.off_concepts)"
)
_OFF_BY_CODE_QUERY: LiteralString = (
    "select p.code, p.product::text as product, p.last_modified_t, p.concept "
    "from public.off_products p where p.code = any(%s::text[])"
)


async def off_copy_state(tx: Tx) -> Mapping[str, Any] | None:
    """What the sync's state row says of the copy of Open Food Facts: whether its first
    match to ingredients has finished (``matched``, from ``concepts_assigned_at``),
    whether the copy is ``ready``, the ``kept_version`` it was written in and the
    ``region`` it holds. ``None`` where the state row does not exist. The sync's own
    table, which the people's role cannot read, so this runs as the system, in a run of
    its own."""
    rows = await tx.fetch(
        "select concepts_assigned_at is not null as matched, ready, kept_version, "
        "region from public.off_sync_state where id = 1"
    )
    return rows[0] if rows else None


_DROP_PICK: LiteralString = (
    "update public.foods set fallback_off_code = null, fallback_off = null "
    "where household_id = %s and id = %s and fallback_off_code is not null "
    "and fallback_off_code is distinct from %s"
)
_SEARCH_CONCEPTS_NAME: LiteralString = (
    "select id, name_en from public.off_concepts "
    "where lower(coalesce(name_en, '')) like %s escape '\\' "
    "order by similarity(folded, %s) desc, length(folded), id limit %s"
)
_SEARCH_CONCEPTS_FOLDED: LiteralString = (
    "select id, name_en from public.off_concepts "
    "where lower(coalesce(name_en, '')) like %s escape '\\' "
    "or folded like %s escape '\\' or folded_slug like %s escape '\\' "
    "order by similarity(folded, %s) desc, length(folded), id limit %s"
)


class FoodsStore:
    """The catalog's reads and writes, in one open transaction."""

    def __init__(self, tx: Tx) -> None:
        self.tx = tx

    # ---- foods

    async def list_foods(self, household_id: str) -> list[dict[str, Any]]:
        """Live foods, by name as Postgres sorts it (the TS store's order)."""
        with failing_as("list foods"):
            return await self.tx.rows(
                f"select {FOOD_COLS} from public.foods where household_id = %s "  # noqa: S608 - fixed text
                "and archived_at is null order by name asc",
                (household_id,),
            )

    async def list_food_names(self, household_id: str) -> list[dict[str, Any]]:
        """``list_foods`` with only what a possible-duplicate search reads of a
        food it does not compare field by field."""
        with failing_as("list foods"):
            return await self.tx.rows(
                "select id, household_id, kind, name, normalized_name, brand, "
                "generic_food_id, off_source_id, usual_product_id, quick_logged, "
                "archived_at, created_at from public.foods where household_id = %s "
                "and archived_at is null order by name asc",
                (household_id,),
            )

    async def foods_page(
        self, household_id: str, limit: int, after: tuple[str, str] | None
    ) -> list[dict[str, Any]]:
        """Live foods by ``(created_at, id)``, ``limit`` after the cursor's row."""
        with failing_as("list foods"):
            if after is None:
                return await self.tx.rows(
                    f"select {FOOD_COLS} from public.foods where household_id = %s "  # noqa: S608 - fixed text
                    "and archived_at is null order by created_at, id limit %s",
                    (household_id, limit),
                )
            return await self.tx.rows(
                f"select {FOOD_COLS} from public.foods where household_id = %s "  # noqa: S608 - fixed text
                "and archived_at is null and (created_at, id) > (%s::timestamptz, %s::uuid) "
                "order by created_at, id limit %s",
                (household_id, after[0], after[1], limit),
            )

    async def get_food(self, household_id: str, food_id: str) -> dict[str, Any] | None:
        with failing_as("load food"):
            return await self.tx.maybe_one(
                f"select {FOOD_COLS} from public.foods "  # noqa: S608 - fixed text
                "where household_id = %s and id = %s",
                (household_id, food_id),
                "load food",
            )

    async def get_foods_by_ids(
        self, household_id: str, ids: Iterable[str]
    ) -> list[dict[str, Any]]:
        unique = list(dict.fromkeys(ids))
        if not unique:
            return []
        with failing_as("load foods by ids"):
            return await self.tx.rows(
                f"select {FOOD_COLS} from public.foods "  # noqa: S608 - fixed text
                "where household_id = %s and id = any(%s::uuid[])",
                (household_id, unique),
            )

    async def lock_foods(
        self, household_id: str, modes: Mapping[str, FoodLock]
    ) -> dict[str, bool]:
        """Row locks on these foods in id order: step 0 of the api's one lock order
        (``domains/kitchen/repository.py``), before any item, place, store or line.
        ``update`` for a merge's foods, ``no key update`` for a food an edit rewrites,
        ``key share`` for one a write files a row under (what the foreign key would
        take, taken first so a merge holding the food is waited for). A run of foods
        of one mode is one statement, so the number of round trips follows the
        number of changes of mode, not of foods. Returns each found id with whether
        it is live, read after the lock, so a food merged away meanwhile reads as
        archived. A text that is not a uuid names no food and is skipped."""
        ordered = sorted(
            (i for i in modes if is_pg_uuid(i)), key=lambda i: uuid.UUID(i).int
        )
        found: dict[str, bool] = {}
        with failing_as("lock foods"):
            for _, run in itertools.groupby(ordered, key=lambda i: modes[i]):
                ids = list(run)
                for row in await self.tx.rows(
                    _FOOD_LOCKS[modes[ids[0]]], (ids, household_id)
                ):
                    found[str(row["id"])] = row["archived_at"] is None
        return found

    async def lock_foods_free(
        self, household_id: str, modes: Mapping[str, FoodLock]
    ) -> dict[str, bool]:
        """``lock_foods``, but never a wait: in id order, in one statement per run of one
        mode, each food another transaction holds in a conflicting mode is left out.
        For a writer that already holds foods and must not wait on any other (the
        sync's step after its follow). Returns each food it holds, live or not."""
        ordered = sorted(
            (i for i in modes if is_pg_uuid(i)), key=lambda i: uuid.UUID(i).int
        )
        found: dict[str, bool] = {}
        with failing_as("lock foods"):
            for _, run in itertools.groupby(ordered, key=lambda i: modes[i]):
                ids = list(run)
                for row in await self.tx.rows(
                    _FOOD_LOCKS_FREE[modes[ids[0]]], (ids, household_id)
                ):
                    found[str(row["id"])] = row["archived_at"] is None
        return found

    # ---- stored fallbacks

    async def plain_food_ids(self, household_id: str, ids: Sequence[str]) -> list[str]:
        """The live plain foods (no supplies) the ids stand for, in id order: a plain
        food stands for itself, a product for the plain food it is filed under. A text
        that is not a uuid names no food."""
        wanted = [i for i in ids if is_pg_uuid(i)]
        if not wanted:
            return []
        with failing_as("read plain foods"):
            rows = await self.tx.rows(
                "select distinct p.id::text as id from public.foods f "
                "join public.foods p on p.household_id = f.household_id "
                "and p.id = coalesce(f.generic_food_id, f.id) "
                "where f.household_id = %s and f.id = any(%s::uuid[]) "
                "and p.kind = 'food' and p.generic_food_id is null "
                "and p.archived_at is null order by id",
                (household_id, wanted),
            )
        return [str(r["id"]) for r in rows]

    async def live_products_of(
        self, household_id: str, plain_ids: Sequence[str]
    ) -> list[str]:
        """The live products filed under these plain foods, in id order. Read without a
        lock, to know what to lock: any of them can be the pick of its plain food, and
        storing the pick takes ``key share`` on the product it names."""
        ids = [i for i in plain_ids if is_pg_uuid(i)]
        if not ids:
            return []
        with failing_as("read products"):
            rows = await self.tx.rows(
                "select id::text as id from public.foods "
                "where household_id = %s and generic_food_id = any(%s::uuid[]) "
                "and archived_at is null order by id",
                (household_id, ids),
            )
        return [str(r["id"]) for r in rows]

    async def foods_with_fallback_product(
        self, household_id: str, product_ids: Sequence[str]
    ) -> list[str]:
        """The foods (live or not) whose stored fallback is one of these products, in
        id order. Read without a lock, to know what to refresh; the refresh takes its
        locks and reads again."""
        ids = [i for i in product_ids if is_pg_uuid(i)]
        if not ids:
            return []
        with failing_as("read fallbacks"):
            rows = await self.tx.rows(
                "select id::text as id from public.foods "
                "where household_id = %s and fallback_product_id = any(%s::uuid[]) "
                "order by id",
                (household_id, ids),
            )
        return [str(r["id"]) for r in rows]

    async def plain_foods_with_products(
        self, household_id: str, plain_ids: Sequence[str]
    ) -> list[dict[str, Any]]:
        """The live plain foods and the live products filed under them, one read."""
        with failing_as("read plain foods and products"):
            return await self.tx.rows(
                f"select {FOOD_COLS} from public.foods "  # noqa: S608 - fixed text
                "where household_id = %s and archived_at is null "
                "and (id = any(%s::uuid[]) or generic_food_id = any(%s::uuid[]))",
                (household_id, list(plain_ids), list(plain_ids)),
            )

    async def off_rows_by_code(self, codes: Sequence[str]) -> list[dict[str, Any]]:
        """The rows of the Open Food Facts copy with these codes (OFF's own form of
        them). Whatever the sync state says: ``foodable_app``, the role a person's
        request runs as, can read ``off_products`` and not ``off_sync_state``. The
        document comes as text, so one the driver cannot read as JSON (a number of
        more than 4,300 digits) fails only its own row, in the caller."""
        if not codes:
            return []
        with failing_as("read Open Food Facts rows"):
            return await self.tx.rows(_OFF_BY_CODE_QUERY, (list(codes),))

    async def off_concept_rows(
        self,
        searches: Sequence[tuple[str, str, str]],
        limit: int = OFF_CANDIDATES,
    ) -> list[dict[str, Any]]:
        """For each ``(food id, concept, name)``, the rows of its concept that have
        all four per-100 macros and are not obsolete, the 200 whose product name is
        closest to the name by trigram similarity (ties: newest, then lowest code),
        each with a second similarity, of its name to the ingredient's own
        (``ingredient_similarity``), read for those 200 only. The search reads the
        indexed concept first, so only that concept's rows. A necessary test only: the
        caller reads each row as a lookup does and drops what it cannot use. Whatever
        the sync state says, and the document as text (see ``off_rows_by_code``)."""
        if not searches:
            return []
        with failing_as("search Open Food Facts rows"):
            return await self.tx.rows(
                _OFF_CONCEPT_QUERY,
                (
                    [s[0] for s in searches],
                    [s[1] for s in searches],
                    [s[2] for s in searches],
                    limit,
                ),
            )

    async def write_fallbacks(
        self,
        household_id: str,
        picks: Sequence[tuple[str, str | None, str | None, Mapping[str, Any] | None]],
    ) -> None:
        """Each ``(food id, fallback product, OFF code, OFF document)`` onto the food,
        the three fallback columns only (no ``updated_at``: nothing a person edited
        changed), and only where one differs."""
        if not picks:
            return
        with failing_as("store fallbacks"):
            await self.tx.execute(
                "update public.foods f set fallback_product_id = v.product_id, "
                "fallback_off_code = v.off_code, fallback_off = v.off::jsonb "
                "from unnest(%s::uuid[], %s::uuid[], %s::text[], %s::text[]) "
                "as v(id, product_id, off_code, off) "
                "where f.household_id = %s and f.id = v.id "
                "and (f.fallback_product_id, f.fallback_off_code, f.fallback_off) "
                "is distinct from (v.product_id, v.off_code, v.off::jsonb)",
                (
                    [p[0] for p in picks],
                    [p[1] for p in picks],
                    [p[2] for p in picks],
                    [None if p[3] is None else json.dumps(p[3]) for p in picks],
                    household_id,
                ),
            )

    async def clear_product_fallbacks(
        self, household_id: str, food_ids: Sequence[str]
    ) -> None:
        """What a plain food that is now filed under another one keeps no more: its
        product pick (``fallback_product_id``) and its concept (``concept`` and
        ``concept_source``), the one thing it was matched to, which only a plain food
        has. Its Open Food Facts pair stays as it is: a product reads no fallback, but
        the last numbers Open Food Facts gave it are kept for the day it is taken out
        again. Not ``updated_at``."""
        ids = [i for i in food_ids if is_pg_uuid(i)]
        if not ids:
            return
        with failing_as("clear fallbacks"):
            await self.tx.execute(
                "update public.foods set fallback_product_id = null, "
                "concept = null, concept_source = null "
                "where household_id = %s and id = any(%s::uuid[]) "
                "and (fallback_product_id is not null or concept is not null "
                "or concept_source is not null)",
                (household_id, ids),
            )

    async def insert_food(self, row: Mapping[str, Any]) -> dict[str, Any]:
        """Every food row is made here. A food made while an MCP tool's handler runs
        is the agent's, and is marked so; no caller passes the mark, and no other
        write sets it."""
        row = {**row, "ai_made": in_tool_call()}
        columns = list(row)
        query = sql.SQL(
            "insert into public.foods ({cols}) values ({vals}) returning {ret}"
        ).format(
            cols=sql.SQL(", ").join(sql.Identifier(c) for c in columns),
            vals=sql.SQL(", ").join(_placeholder(c) for c in columns),
            ret=sql.SQL(FOOD_COLS),  # pyright: ignore[reportArgumentType]
        )
        with failing_as("add food"):
            return await self.tx.one(
                query, tuple(_param(c, row[c]) for c in columns), "add food"
            )

    async def update_food_row(self, row: Mapping[str, Any]) -> dict[str, Any] | None:
        """Writes every column of ``row``; archiving a food clears the notices
        dismissed on it, as ``updateFoodRow`` does."""
        with failing_as("update food"):
            prior = await self.tx.maybe_one(
                "select archived_at from public.foods "
                "where id = %s and household_id = %s",
                (row["id"], row["household_id"]),
                "read food archive state",
            )
            columns = list(row)
            query = sql.SQL(
                "update public.foods set {sets} where id = %s and household_id = %s "
                "returning {ret}"
            ).format(
                sets=sql.SQL(", ").join(
                    sql.SQL("{} = {}").format(sql.Identifier(c), _placeholder(c))
                    for c in columns
                ),
                ret=sql.SQL(FOOD_COLS),  # pyright: ignore[reportArgumentType]
            )
            saved = await self.tx.maybe_one(
                query,
                (
                    *(_param(c, row[c]) for c in columns),
                    row["id"],
                    row["household_id"],
                ),
                "update food",
            )
            if (
                saved is not None
                and (prior is None or prior["archived_at"] is None)
                and row.get("archived_at") is not None
            ):
                await dismissals.cleanup_for_food(
                    self.tx, str(row["household_id"]), str(row["id"])
                )
            return saved

    async def linked_food_ids(self, household_id: str, food_id: str) -> list[str]:
        """The foods ``food_id`` names or is named by as a plain food or usual
        product: its plain food and usual product, the products filed under it and
        a food whose usual product it is. Read without a lock, to know what to lock
        (step 0 of the lock order) before reading them again."""
        if not is_pg_uuid(food_id):
            return []
        with failing_as("read linked foods"):
            rows = await self.tx.rows(
                "select l.id::text as id from public.foods f "
                "join public.foods l on l.household_id = f.household_id "
                "and (l.id in (f.generic_food_id, f.usual_product_id) "
                "or f.id in (l.generic_food_id, l.usual_product_id)) "
                "where f.household_id = %s and f.id = %s::uuid and l.id <> f.id",
                (household_id, food_id),
            )
        return sorted({str(r["id"]) for r in rows})

    async def clear_usual_product(
        self, household_id: str, food_id: str, product_id: str, updated_at: str
    ) -> None:
        """Clears ``food_id``'s usual product when it is still ``product_id``, and
        writes nothing else of the row, so an edit of the food made meanwhile is
        kept."""
        with failing_as("update food"):
            await self.tx.execute(
                "update public.foods set usual_product_id = null, "
                "updated_at = %s::timestamptz where household_id = %s "
                "and id = %s::uuid and usual_product_id = %s::uuid",
                (updated_at, household_id, food_id, product_id),
            )

    async def merge_lock_plan(
        self, household_id: str, keep_id: str, drop_id: str
    ) -> dict[str, FoodLock]:
        """The foods a merge of ``drop_id`` into ``keep_id`` touches, besides those
        two: every live food naming the dropped one (a product filed under it, a
        food whose usual product it is), ``no key update``, as their link is
        rewritten; and the foods either one names (its plain food and usual
        product), ``key share``, as the kept row is written with them. Read without
        a lock, to know what to lock (step 0 of the lock order)."""
        with failing_as("read the foods a merge touches"):
            rows = await self.tx.rows(
                "select id::text as id, 'no key update' as mode from public.foods "
                "where household_id = %s and archived_at is null "
                "and %s::uuid in (generic_food_id, usual_product_id) "
                "union all select l.id::text, 'key share' from public.foods f "
                "join public.foods l on l.household_id = f.household_id "
                "and l.id in (f.generic_food_id, f.usual_product_id) "
                "where f.household_id = %s and f.id in (%s::uuid, %s::uuid)",
                (household_id, drop_id, household_id, keep_id, drop_id),
            )
        plan: dict[str, FoodLock] = {}
        for row in rows:
            mode = cast(FoodLock, row["mode"])
            plan[str(row["id"])] = stronger_lock(plan.get(str(row["id"])), mode)
        return plan

    async def refile_products(
        self, household_id: str, from_id: str, to_id: str, updated_at: str
    ) -> None:
        """A merge's move of the live products filed under ``from_id`` to ``to_id``,
        writing only that link, so an edit of a product made meanwhile is kept."""
        with failing_as("update food"):
            await self.tx.execute(
                "update public.foods set generic_food_id = %s::uuid, "
                "updated_at = %s::timestamptz where household_id = %s "
                "and generic_food_id = %s::uuid and archived_at is null "
                "and id <> %s::uuid",
                (to_id, updated_at, household_id, from_id, to_id),
            )

    async def repoint_usual_products(
        self, household_id: str, from_id: str, to_id: str, updated_at: str
    ) -> None:
        """A merge's move of every live food's usual product ``from_id`` to
        ``to_id``, writing only that link."""
        with failing_as("update food"):
            await self.tx.execute(
                "update public.foods set usual_product_id = %s::uuid, "
                "updated_at = %s::timestamptz where household_id = %s "
                "and usual_product_id = %s::uuid and archived_at is null "
                "and id <> %s::uuid",
                (to_id, updated_at, household_id, from_id, to_id),
            )

    async def unfile_products(
        self, household_id: str, food_id: str, updated_at: str
    ) -> None:
        """Takes every live product still filed under ``food_id`` out of it (TS's
        ``updateFood`` unfiles the listed, live ones), writing only that link and
        their ingredient (none, as a person's: a person just separated them, so the
        name is not matched again), so an edit, re-filing or merge of a product made
        meanwhile is kept."""
        with failing_as("update food"):
            await self.tx.execute(
                "update public.foods set generic_food_id = null, concept = null, "
                "concept_source = 'person', "
                "updated_at = %s::timestamptz where household_id = %s "
                "and generic_food_id = %s::uuid and archived_at is null",
                (updated_at, household_id, food_id),
            )

    async def set_food_quality(
        self,
        household_id: str,
        food_id: str,
        fields: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """The only writer of the OFF quality columns. Applies to a live row whose
        stored ``off_quality_fetched_at`` is null or older."""
        fetched_at = fields["off_quality_fetched_at"]
        with failing_as("set food quality"):
            return await self.tx.maybe_one(
                "update public.foods set nutriscore_grade = %s, nova_group = %s, "  # noqa: S608 - fixed text
                "ecoscore_grade = %s, additives_tags = %s::text[], "
                "allergens_tags = %s::text[], traces_tags = %s::text[], "
                "ingredients_analysis_tags = %s::text[], labels_tags = %s::text[], "
                "off_quality_fetched_at = %s::timestamptz, updated_at = now() "
                "where household_id = %s and id = %s and archived_at is null and ("
                "off_quality_fetched_at is null or "
                f"off_quality_fetched_at < %s::timestamptz) returning {FOOD_COLS}",
                (
                    fields["nutriscore_grade"],
                    fields["nova_group"],
                    fields["ecoscore_grade"],
                    fields["additives_tags"],
                    fields["allergens_tags"],
                    fields["traces_tags"],
                    fields["ingredients_analysis_tags"],
                    fields["labels_tags"],
                    fetched_at,
                    household_id,
                    food_id,
                    fetched_at,
                ),
                "set food quality",
            )

    async def set_food_off_nutrition(
        self, household_id: str, food_id: str, patch: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """Fills only what is null from an OFF refresh (``setFoodOffNutrition``)."""

        def non_negative(key: str) -> float | None:
            value = patch.get(key)
            return numeric(value) if value is not None and value >= 0 else None

        sat = non_negative("saturated_fat_g")
        macros = [
            non_negative(k)
            for k in (
                "calories",
                "protein_g",
                "carbs_g",
                "fat_g",
                "fiber_g",
                "sugar_g",
                "alcohol_g",
            )
        ]
        serving = patch.get("serving")
        basis = patch.get("nutrition_basis")
        levels = patch.get("off_nutrient_levels")
        if (
            sat is None
            and all(m is None for m in macros)
            and serving is None
            and basis is None
            and levels is None
        ):
            return None
        label = serving.label if serving else None
        amount = numeric(serving.amount) if serving else None
        unit = serving.unit if serving else None
        levels_json = Jsonb(js_json(levels)) if levels is not None else None
        adoptable = (
            "(nutrition_source = 'openfoodfacts' or (saturated_fat_g is null and "
            "calories is null and protein_g is null and carbs_g is null and "
            "fat_g is null and fiber_g is null and sugar_g is null and "
            "alcohol_g is null))"
        )
        names = ("calories", "protein_g", "carbs_g", "fat_g", "fiber_g", "sugar_g")
        names = (*names, "alcohol_g")
        sets = ", ".join(
            f"{n} = case when nutrition_source = 'openfoodfacts' then "
            f"coalesce({n}, %s::numeric) else {n} end"
            for n in names
        )
        conds = " or ".join(
            f"(%s::numeric is not null and {n} is null and "
            "nutrition_source = 'openfoodfacts')"
            for n in names
        )
        query = (
            "update public.foods set saturated_fat_g = coalesce(saturated_fat_g, "  # noqa: S608 - fixed text
            f"%s::numeric), {sets}, nutrition_basis = case when nutrition_basis is "
            f"null and {adoptable} then %s::text else nutrition_basis end, "
            "serving_label = case when serving_amount is null then %s::text else "
            "serving_label end, serving_unit = case when serving_amount is null then "
            "%s::text else serving_unit end, serving_amount = coalesce("
            "serving_amount, %s::numeric), off_nutrient_levels = coalesce("
            "%s::jsonb, off_nutrient_levels), updated_at = now() where "
            "household_id = %s and id = %s and archived_at is null and ("
            f"(%s::numeric is not null and saturated_fat_g is null) or {conds} or "
            f"(%s::text is not null and nutrition_basis is null and {adoptable}) or "
            "(%s::numeric is not null and serving_amount is null) or "
            f"%s::jsonb is not null) returning {FOOD_COLS}"
        )
        params = (
            sat,
            *macros,
            basis,
            label,
            unit,
            amount,
            levels_json,
            household_id,
            food_id,
            sat,
            *macros,
            basis,
            amount,
            levels_json,
        )
        with failing_as("set food off nutrition"):
            return await self.tx.maybe_one(query, params, "set food off nutrition")

    async def concepts_folding_to(self, key: str) -> list[str]:
        """The ids of the taxonomy entries whose English name or slug folds to ``key``
        (``plural_free_food_key``, as the load folded them), the first two in id order:
        the caller needs to know only whether there is one. ``foodable_app`` may read
        the taxonomy."""
        with failing_as("match an ingredient"):
            rows = await self.tx.rows(
                "select id from public.off_concepts "
                "where folded = %s or folded_slug = %s order by id limit 2",
                (key, key),
            )
        return [str(r["id"]) for r in rows]

    async def copy_progress(self) -> tuple[bool, int] | None:
        """Whether the sync's first match of foods to ingredients has finished, and the
        ``kept_version`` its copy was written in (``off_copy_state``); ``None`` before
        the first sync. The sync's own table, so the transaction is the system's."""
        found = await off_copy_state(self.tx)
        if found is None:
            return None
        return bool(found["matched"]), int(found["kept_version"])

    async def has_concepts(self) -> bool:
        """Whether the taxonomy holds any entry at all (the sync has loaded it)."""
        with failing_as("read the ingredients"):
            found = await self.tx.rows(
                "select exists (select 1 from public.off_concepts) as found"
            )
        return bool(found[0]["found"])

    async def concept_exists(self, concept: str) -> bool:
        """Whether the taxonomy has this entry."""
        with failing_as("read an ingredient"):
            return (
                await self.tx.maybe_one(
                    "select 1 as found from public.off_concepts where id = %s",
                    (concept,),
                    "read an ingredient",
                )
                is not None
            )

    async def set_concept_by_person(
        self, household_id: str, food_id: str, concept: str | None, updated_at: str
    ) -> bool:
        """A person's choice of the food's ingredient (or of none): the concept and
        ``concept_source = 'person'`` with a fresh ``updated_at``, only where one of
        them differs. Whether the row changed."""
        with failing_as("set an ingredient"):
            row = await self.tx.maybe_one(
                "update public.foods set concept = %s, concept_source = 'person', "
                "updated_at = %s::timestamptz where household_id = %s and id = %s "
                "and (concept, concept_source) is distinct from (%s::text, 'person') "
                "returning id",
                (concept, updated_at, household_id, food_id, concept),
                "set an ingredient",
            )
        return row is not None

    async def set_concept_by_name(
        self, household_id: str, food_id: str, concept: str | None
    ) -> bool:
        """The name match's choice of the food's ingredient (or of none, which also
        empties the source), never over a person's: a food whose source is
        ``person`` is left as it is, whatever happened meanwhile. Not
        ``updated_at``: nothing a person edited changed. Whether the row changed."""
        with failing_as("set an ingredient"):
            row = await self.tx.maybe_one(
                "update public.foods set concept = %s::text, "
                "concept_source = case when %s::text is null then null "
                "else 'name' end where household_id = %s and id = %s "
                "and concept_source is distinct from 'person' "
                "and (concept, concept_source) is distinct from "
                "(%s::text, case when %s::text is null then null else 'name' end) "
                "returning id",
                (concept, concept, household_id, food_id, concept, concept),
                "set an ingredient",
            )
        return row is not None

    async def drop_concept_pick(
        self, household_id: str, food_id: str, keep_code: str | None
    ) -> None:
        """Lets go of the Open Food Facts pick a food holds, except the one under
        ``keep_code`` (the food's own code, which is no pick of an ingredient). A
        product pick (``fallback_product_id``) is not touched. Not ``updated_at``."""
        with failing_as("clear fallbacks"):
            await self.tx.execute(_DROP_PICK, (household_id, food_id, keep_code))

    async def concept_names(self, concepts: Sequence[str]) -> dict[str, str | None]:
        """The English name of each of these taxonomy entries (``None`` for one with
        none); an id the taxonomy does not have is left out. One statement."""
        wanted = list(dict.fromkeys(concepts))
        if not wanted:
            return {}
        with failing_as("read ingredient names"):
            rows = await self.tx.rows(
                "select id, name_en from public.off_concepts "
                "where id = any(%s::text[])",
                (wanted,),
            )
        return {str(r["id"]): r["name_en"] for r in rows}

    async def search_concepts(
        self, text: str, key: str, limit: int
    ) -> list[dict[str, Any]]:
        """The taxonomy entries whose English name holds ``text`` (lower case, as it
        was typed) or whose folded name or folded slug holds ``key`` (the text folded
        as a food's name is, which drops punctuation and plurals; used from two
        characters, so a stray letter does not name every entry), the closest first by
        trigram similarity of the folded name to ``key``, then the shorter name, then
        the id, so the order is the same on every call. ``%``, ``_`` and the
        backslash in either are text, never a pattern: they are escaped and bound."""
        like_text = "%" + _escape_like(text) + "%"
        folded = len(key) >= 2
        like_key = "%" + _escape_like(key) + "%"
        with failing_as("search ingredients"):
            return await self.tx.rows(
                _SEARCH_CONCEPTS_FOLDED if folded else _SEARCH_CONCEPTS_NAME,
                (like_text, like_key, like_key, key, limit)
                if folded
                else (like_text, key, limit),
            )

    async def plurals_same_food(self, household_id: str) -> bool:
        with failing_as("load plurals_same_food"):
            row = await self.tx.maybe_one(
                "select plurals_same_food from public.households where id = %s",
                (household_id,),
                "load plurals_same_food",
            )
        return row is not None and row["plurals_same_food"] is True

    async def get_by_off_source_id(
        self, household_id: str, off_source_id: str
    ) -> dict[str, Any] | None:
        """``getByOffSourceId``: the live food made from that Open Food Facts id."""
        with failing_as("match food source"):
            return await self.tx.maybe_one(
                f"select {FOOD_COLS} from public.foods where household_id = %s "  # noqa: S608 - fixed text
                "and off_source_id = %s and archived_at is null",
                (household_id, off_source_id),
                "match food source",
            )

    async def get_by_normalized_name(
        self, household_id: str, kind: str, normalized: str
    ) -> dict[str, Any] | None:
        with failing_as("match food name"):
            found = await self.tx.rows(
                f"select {FOOD_COLS} from public.foods where household_id = %s "  # noqa: S608 - fixed text
                "and kind = %s and normalized_name = %s and archived_at is null "
                "order by (brand is null) desc, created_at asc, id asc limit 1",
                (household_id, kind, normalized),
            )
        return found[0] if found else None

    async def concept_merge_foods(
        self, household_id: str, concept: str | None
    ) -> list[dict[str, Any]]:
        """The live foods that hold a concept (all, or one), oldest first within a
        concept (then by id), each with ``ref_count`` (its recipe lines, fridge items,
        grocery lines and meal items) and ``has_usual_product`` (its ``usual_product_id``
        names a live product filed under it, as ``live_usual`` reads it; being on
        Usuals or having a product filed under it does not count), for the plan of
        automatic merges. Two statements: kitchen counts its own rows."""
        from foodable_api.domains.kitchen import service as kitchen

        with failing_as("list foods by concept"):
            rows = await self.tx.rows(
                f"select {FOOD_COLS}, "  # noqa: S608 - fixed text
                "(select count(*) from public.recipe_ingredients r "
                "where r.household_id = f.household_id and r.food_id = f.id) "
                "+ (select count(*) from public.meal_items r "
                "where r.household_id = f.household_id and r.food_id = f.id) "
                "as ref_count, "
                "exists (select 1 from public.foods p "
                "where p.household_id = f.household_id and p.id = f.usual_product_id "
                "and p.generic_food_id = f.id and p.archived_at is null) "
                "as has_usual_product "
                "from public.foods f where f.household_id = %s "
                "and f.archived_at is null and f.generic_food_id is null "
                "and f.concept is not null and (%s::text is null or f.concept = %s) "
                "order by f.concept, f.created_at, f.id",
                (household_id, concept, concept),
            )
        kept = await kitchen.food_item_and_line_counts(self.tx, household_id)
        return [
            {**r, "ref_count": int(r["ref_count"]) + kept.get(str(r["id"]), 0)}
            for r in rows
        ]

    async def concept_merge_neighbours(
        self, household_id: str, food_ids: Sequence[str]
    ) -> list[dict[str, Any]]:
        """The live foods filed under, or naming as their usual product, one of
        ``food_ids``: the rest of the catalog a merge of them reads."""
        with failing_as("list foods by concept"):
            return await self.tx.rows(
                f"select {FOOD_COLS} from public.foods "  # noqa: S608 - fixed text
                "where household_id = %s and archived_at is null "
                "and (generic_food_id = any(%s::uuid[]) "
                "or usual_product_id = any(%s::uuid[]))",
                (household_id, list(food_ids), list(food_ids)),
            )

    async def dismissed_duplicate_food_ids(self, household_id: str) -> set[str]:
        """Both foods of every possible-duplicate pair someone kept separate."""
        found = await dismissals.list_for_household(self.tx, household_id)
        return {
            food_id
            for d in found
            if d.code == "food.possible_duplicate" and d.subject_kind == "food"
            for food_id in (d.subject_id, d.related_key)
            if food_id
        }

    async def count_food_refs(self, household_id: str) -> dict[str, int]:
        from foodable_api.domains.kitchen import service as kitchen

        tables = (
            "recipe_ingredients",
            "recipe_variant_overrides",
            "meal_items",
        )
        union = " union all ".join(
            f"select food_id from public.{t} where household_id = %s"  # noqa: S608 - fixed text
            for t in tables
        )
        with failing_as("count food references"):
            found = await self.tx.rows(
                "select food_id::text as food_id, count(*)::int as count from ("  # noqa: S608 - fixed text
                f"{union}) r where food_id is not null group by food_id",
                tuple(household_id for _ in tables),
            )
        counts = await kitchen.food_ref_counts(self.tx, household_id)
        for r in found:
            key = str(r["food_id"])
            counts[key] = counts.get(key, 0) + int(r["count"])
        return counts

    async def repoint_food_refs(
        self, household_id: str, from_id: str, to_id: str
    ) -> None:
        from foodable_api.domains.kitchen import service as kitchen

        for table in REF_TABLES:
            if table in kitchen.FOOD_REF_TABLES:
                await kitchen.repoint_food(self.tx, table, household_id, from_id, to_id)
                continue
            with failing_as(f"repoint {table}"):
                if table == "recipe_variant_overrides":
                    await self._fold_added_variant_rows(household_id, from_id, to_id)
                await self.tx.execute(
                    sql.SQL(
                        "update {} set food_id = %s where household_id = %s "
                        "and food_id = %s"
                    ).format(sql.Identifier("public", table)),
                    (to_id, household_id, from_id),
                )

    async def _fold_added_variant_rows(
        self, household_id: str, from_id: str, to_id: str
    ) -> None:
        """Where one person added both foods to a recipe, the kept food's row
        takes the summed amount and the dropped food's row goes."""
        pairs = await self.tx.rows(
            "select d.id::text as drop_id, k.id::text as keep_id, "
            "d.amount::text as drop_amount, d.unit as drop_unit, "
            "k.amount::text as keep_amount, k.unit as keep_unit "
            "from public.recipe_variant_overrides d "
            "join public.recipe_variant_overrides k on k.recipe_id = d.recipe_id "
            "and k.user_id = d.user_id and k.action = 'add' and k.food_id = %s::uuid "
            "where d.household_id = %s and d.action = 'add' and d.food_id = %s::uuid "
            "for update of d, k",
            (to_id, household_id, from_id),
        )
        for pair in pairs:
            keep_amount = (
                None if pair["keep_amount"] is None else float(pair["keep_amount"])
            )
            drop_amount = (
                None if pair["drop_amount"] is None else float(pair["drop_amount"])
            )
            keep_unit, drop_unit = pair["keep_unit"], pair["drop_unit"]
            amount = keep_amount
            if (
                keep_amount is not None
                and keep_unit is not None
                and drop_amount is not None
                and drop_unit is not None
            ):
                extra = _amount_in_unit(drop_amount, str(drop_unit), str(keep_unit))
                if extra is not None:
                    amount = math_round((keep_amount + extra) * 1e6) / 1e6
            await self.tx.execute(
                "update public.recipe_variant_overrides set amount = %s::numeric, "
                "unit = %s::text, updated_at = now() where id = %s::uuid",
                (numeric(amount), keep_unit, pair["keep_id"]),
            )
            await self.tx.execute(
                "delete from public.recipe_variant_overrides where id = %s::uuid",
                (pair["drop_id"],),
            )

    # ---- barcodes

    async def get_barcode_food_id(self, household_id: str, barcode: str) -> str | None:
        with failing_as("match barcode"):
            row = await self.tx.maybe_one(
                "select food_id from public.food_barcodes "
                "where household_id = %s and barcode = %s",
                (household_id, barcode),
                "match barcode",
            )
        return None if row is None else str(row["food_id"])

    async def list_barcodes(self, household_id: str, food_id: str) -> list[str]:
        with failing_as("list barcodes"):
            found = await self.tx.rows(
                "select barcode from public.food_barcodes "
                "where household_id = %s and food_id = %s",
                (household_id, food_id),
            )
        return [str(r["barcode"]) for r in found]

    async def list_barcodes_for_foods(
        self, household_id: str, food_ids: Sequence[str]
    ) -> dict[str, list[str]]:
        """Each food's barcodes in one read (``listBarcodesForFoods``), in the order
        Postgres returns them, as ``list_barcodes`` reads one food's."""
        unique = list(dict.fromkeys(food_ids))
        if not unique:
            return {}
        with failing_as("list barcodes"):
            found = await self.tx.rows(
                "select food_id, barcode from public.food_barcodes "
                "where household_id = %s and food_id = any(%s::uuid[])",
                (household_id, unique),
            )
        grouped: dict[str, list[str]] = {}
        for r in found:
            grouped.setdefault(str(r["food_id"]), []).append(str(r["barcode"]))
        return grouped

    async def get_barcode_food_ids(
        self, household_id: str, barcodes: Sequence[str]
    ) -> dict[str, str]:
        unique = list(dict.fromkeys(barcodes))
        if not unique:
            return {}
        with failing_as("match barcodes"):
            found = await self.tx.rows(
                "select barcode, food_id from public.food_barcodes "
                "where household_id = %s and barcode = any(%s::text[])",
                (household_id, unique),
            )
        out: dict[str, str] = {}
        for r in found:
            out.setdefault(str(r["barcode"]), str(r["food_id"]))
        return out

    async def list_barcoded_food_ids(self, household_id: str) -> set[str]:
        with failing_as("list barcoded food ids"):
            found = await self.tx.rows(
                "select distinct food_id from public.food_barcodes "
                "where household_id = %s",
                (household_id,),
            )
        return {str(r["food_id"]) for r in found}

    async def set_barcode(self, household_id: str, barcode: str, food_id: str) -> None:
        with failing_as("save barcode"):
            await self.tx.execute(
                "insert into public.food_barcodes (household_id, barcode, food_id) "
                "values (%s, %s, %s) on conflict (household_id, barcode) "
                "do update set food_id = excluded.food_id",
                (household_id, barcode, food_id),
            )

    async def delete_barcodes_for_food(
        self, household_id: str, food_id: str
    ) -> list[str]:
        with failing_as("move barcodes"):
            found = await self.tx.rows(
                "delete from public.food_barcodes where household_id = %s "
                "and food_id = %s returning barcode",
                (household_id, food_id),
            )
        return [str(r["barcode"]) for r in found]

    # ---- aliases

    async def get_alias_food_id(self, household_id: str, alias: str) -> str | None:
        with failing_as("match alias"):
            row = await self.tx.maybe_one(
                "select food_id from public.food_aliases "
                "where household_id = %s and alias = %s",
                (household_id, alias),
                "match alias",
            )
        return None if row is None else str(row["food_id"])

    async def list_aliases(self, household_id: str, food_id: str) -> list[str]:
        with failing_as("list aliases"):
            found = await self.tx.rows(
                "select alias from public.food_aliases where household_id = %s "
                "and food_id = %s order by alias asc",
                (household_id, food_id),
            )
        return [str(r["alias"]) for r in found]

    async def list_all_aliases(self, household_id: str) -> dict[str, list[str]]:
        with failing_as("list aliases"):
            found = await self.tx.rows(
                "select food_id, alias from public.food_aliases "
                "where household_id = %s order by food_id asc, alias asc",
                (household_id,),
            )
        grouped: dict[str, list[str]] = {}
        for r in found:
            grouped.setdefault(str(r["food_id"]), []).append(str(r["alias"]))
        return grouped

    async def set_alias(self, household_id: str, alias: str, food_id: str) -> None:
        with failing_as("save alias"):
            await self.tx.execute(
                "insert into public.food_aliases (household_id, alias, food_id) "
                "values (%s, %s, %s) on conflict (household_id, alias) "
                "do update set food_id = excluded.food_id",
                (household_id, alias, food_id),
            )

    async def delete_alias(self, household_id: str, alias: str) -> None:
        with failing_as("delete alias"):
            await self.tx.execute(
                "delete from public.food_aliases where household_id = %s "
                "and alias = %s",
                (household_id, alias),
            )

    async def delete_aliases_for_food(
        self, household_id: str, food_id: str
    ) -> list[str]:
        with failing_as("move aliases"):
            found = await self.tx.rows(
                "delete from public.food_aliases where household_id = %s "
                "and food_id = %s returning alias",
                (household_id, food_id),
            )
        return [str(r["alias"]) for r in found]

    async def merge_capture_ids(
        self, household_id: str, keep_id: str, drop_id: str
    ) -> dict[str, list[str]]:
        """The rows a merge of ``drop_id`` into ``keep_id`` repoints, by table
        (``recordFoodMerge``): every member's meal items and dislikes too."""
        from foodable_api.domains.kitchen import service as kitchen

        out: dict[str, list[str]] = {}
        queries: dict[str, LiteralString | None] = {
            "fridge_items": None,
            "grocery_lines": None,
            "recipe_ingredients": "select id::text as id from public.recipe_ingredients "
            "where household_id = %s and food_id = %s::uuid "
            "order by recipe_id, sort_order",
            "stock_movements": None,
            "meal_items": "select id::text as id from public.meal_items "
            "where household_id = %s and food_id = %s::uuid order by id",
        }
        for table, query in queries.items():
            if query is None:
                out[table] = await kitchen.food_ref_ids(
                    self.tx, table, household_id, drop_id
                )
                continue
            with failing_as(f"list {table}"):
                found = await self.tx.rows(query, (household_id, drop_id))
            out[table] = [str(r["id"]) for r in found]
        with failing_as("list dislikes"):
            found = await self.tx.rows(
                "select d.id::text as id from public.member_dislikes d "
                "join public.household_members m on m.user_id = d.user_id "
                "and m.household_id = d.household_id "
                "where d.household_id = %s order by m.display_name, d.created_at",
                (household_id,),
            )
        out["member_dislikes"] = [str(r["id"]) for r in found]
        return out

    async def list_overrides_by_food(
        self, household_id: str, food_id: str
    ) -> list[dict[str, Any]]:
        with failing_as("list recipe variant overrides"):
            return await self.tx.rows(
                "select id::text as id, recipe_id::text as recipe_id, "
                "user_id::text as user_id, action from public.recipe_variant_overrides "
                "where household_id = %s and food_id = %s::uuid "
                "order by created_at asc, id asc",
                (household_id, food_id),
            )


def _amount_in_unit(amount: float, unit: str, to: str) -> float | None:
    """``amountInUnit`` with no food: the unit table alone."""
    if unit == to:
        return amount
    if is_quantity_unit(unit) and is_quantity_unit(to):
        if dimension_of(unit) == dimension_of(to):
            return convert_quantity(amount, unit, to)
        grams = to_grams(amount, unit, None)
        return None if grams is None else from_grams(grams, to, None)
    return None


# ---- score settings (rate_product's weights; ``db/score-settings.ts``)


async def member_score_settings(
    tx: Tx, household_id: str, user_id: str
) -> dict[str, Any] | None:
    """A member's ``member_score_settings`` row (``db/score-settings.ts`` getMember)."""
    with failing_as("load score settings"):
        return await tx.maybe_one(
            "select preset, weights, warn_traces, compare_goals "
            "from public.member_score_settings "
            "where household_id = %s and user_id = %s",
            (household_id, user_id),
            "load score settings",
        )


async def put_member_score_settings(
    tx: Tx,
    household_id: str,
    user_id: str,
    settings: ps.MemberScoreSettings,
) -> None:
    """Writes a member's whole record (``putMember``): the weights only for custom."""
    weights = (
        None
        if settings.preset != "custom" or settings.weights is None
        else json.dumps(dict(settings.weights))
    )
    with failing_as("save score settings"):
        await tx.execute(
            "insert into public.member_score_settings "
            "(user_id, household_id, preset, weights, warn_traces, compare_goals) "
            "values (%s, %s, %s, %s::jsonb, %s, %s) "
            "on conflict (user_id) do update set preset = excluded.preset, "
            "weights = excluded.weights, warn_traces = excluded.warn_traces, "
            "compare_goals = excluded.compare_goals, updated_at = now()",
            (
                user_id,
                household_id,
                settings.preset,
                weights,
                settings.warn_traces,
                settings.compare_goals,
            ),
        )


async def set_household_score_default(
    tx: Tx, household_id: str, choice: ps.ScoreChoice | None
) -> None:
    """Writes (or, with ``None``, clears) the household's default; the other
    preferences stay (``setHouseholdDefault``)."""
    value = (
        None
        if choice is None
        else json.dumps(
            {
                "preset": choice.preset,
                "weights": None if choice.weights is None else dict(choice.weights),
            }
        )
    )
    with failing_as("save household score default"):
        await tx.execute(
            "update public.households set household_preferences = "
            "(coalesce(household_preferences, '{}'::jsonb) - 'score.default') "
            "|| jsonb_strip_nulls(jsonb_build_object('score.default', %s::jsonb)) "
            "where id = %s",
            (value, household_id),
        )


async def household_score_default(tx: Tx, household_id: str) -> object:
    """The raw ``score.default`` household preference, or ``None``."""
    with failing_as("load household score default"):
        row = await tx.maybe_one(
            "select household_preferences -> 'score.default' as choice "
            "from public.households where id = %s",
            (household_id,),
            "load household score default",
        )
    return None if row is None else row["choice"]
