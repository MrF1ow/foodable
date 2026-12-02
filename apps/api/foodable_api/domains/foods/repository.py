"""SQL for ``foods``, ``food_barcodes`` and ``food_aliases``, run as the caller in
one transaction (``db/foods.ts``).

``FoodsStore`` is the store the service's flows take: every method runs in the
transaction it was opened with, so a flow (a merge, an upsert) commits or rolls back
as one. Numbers are bound as float8, as Bun.sql binds a JS number, so a value both
servers store is the same numeric.
"""

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, LiteralString

from psycopg import sql
from psycopg.types.json import Jsonb

from foodable_api.core import dismissals
from foodable_api.core.db import Tx, failing_as
from foodable_api.core.js_number import js_json, math_round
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
    "labels_tags, off_quality_fetched_at, created_by, archived_at, created_at, "
    "updated_at"
)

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

    async def insert_food(self, row: Mapping[str, Any]) -> dict[str, Any]:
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

    async def set_food_quality(
        self,
        household_id: str,
        food_id: str,
        fields: Mapping[str, Any],
        *,
        only_if_unset: bool = False,
    ) -> dict[str, Any] | None:
        """The only writer of the OFF quality columns. Applies to a live row whose
        stored ``off_quality_fetched_at`` is null or older (only null with
        ``only_if_unset``)."""
        fetched_at = fields["off_quality_fetched_at"]
        with failing_as("set food quality"):
            return await self.tx.maybe_one(
                "update public.foods set nutriscore_grade = %s, nova_group = %s, "  # noqa: S608 - fixed text
                "ecoscore_grade = %s, additives_tags = %s::text[], "
                "allergens_tags = %s::text[], traces_tags = %s::text[], "
                "ingredients_analysis_tags = %s::text[], labels_tags = %s::text[], "
                "off_quality_fetched_at = %s::timestamptz, updated_at = now() "
                "where household_id = %s and id = %s and archived_at is null and ("
                "off_quality_fetched_at is null or (not %s::boolean and "
                f"off_quality_fetched_at < %s::timestamptz)) returning {FOOD_COLS}",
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
                    only_if_unset,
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

    async def plurals_same_food(self, household_id: str) -> bool:
        with failing_as("load plurals_same_food"):
            row = await self.tx.maybe_one(
                "select plurals_same_food from public.households where id = %s",
                (household_id,),
                "load plurals_same_food",
            )
        return row is not None and row["plurals_same_food"] is True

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

    async def count_food_refs(self, household_id: str) -> dict[str, int]:
        tables = (
            "fridge_items",
            "grocery_lines",
            "recipe_ingredients",
            "recipe_variant_overrides",
            "meal_items",
            "stock_movements",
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
        return {str(r["food_id"]): int(r["count"]) for r in found}

    async def repoint_food_refs(
        self, household_id: str, from_id: str, to_id: str
    ) -> None:
        for table in REF_TABLES:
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
        out: dict[str, list[str]] = {}
        queries: dict[str, LiteralString] = {
            "fridge_items": "select id::text as id from public.fridge_items "
            "where household_id = %s and food_id = %s::uuid order by created_at, id",
            "grocery_lines": "select id::text as id from public.grocery_lines "
            "where household_id = %s and food_id = %s::uuid order by created_at, id",
            "recipe_ingredients": "select id::text as id from public.recipe_ingredients "
            "where household_id = %s and food_id = %s::uuid "
            "order by recipe_id, sort_order",
            "stock_movements": "select id::text as id from public.stock_movements "
            "where household_id = %s and food_id = %s::uuid order by created_at, id",
            "meal_items": "select id::text as id from public.meal_items "
            "where household_id = %s and food_id = %s::uuid order by id",
        }
        for table, query in queries.items():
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


# ---------------------------------------------------------------------------
# Borrowed reads: SQL on tables another domain owns (I2), read here only until
# that domain is ported. Each is a line-for-line port of the TS read it names, and
# says which domain owns it and which phase moves it into the owner's repository,
# after which the foods code calls the owner's read and this one goes:
#
#   list_stock_rows          kitchen (fridge)     db/fridge.ts listItems       P11
#   list_grocery_line_foods  kitchen (grocery)    db/grocery.ts listLines      P11
#   list_grocery_stores      kitchen (stores)     db/settings.ts listStores    P11
#   household_food_names     kitchen and recipes  mcp/shared.ts                P11, P12
#                                                 householdFoodNames
#   meal_totals              nutrition (meals)    db/nutrition.ts              P10
#                                                 getMealsByDate + sumMeals
#   goals_for_date           nutrition (goals)    db/nutrition.ts              P10
#                                                 getGoalsForDate


async def list_stock_rows(tx: Tx, household_id: str) -> list[dict[str, Any]]:
    """The fridge's items, oldest first, as the restock rules read them
    (``listItems``). Owner: kitchen (fridge). Moves in P11."""
    with failing_as("list fridge items"):
        return await tx.rows(
            "select kind, food_id::text as food_id, amount, unit "
            "from public.fridge_items where household_id = %s order by created_at asc",
            (household_id,),
        )


async def list_grocery_line_foods(tx: Tx, household_id: str) -> list[dict[str, Any]]:
    """The grocery lines' foods, oldest first (``listLines``). Owner: kitchen
    (grocery). Moves in P11."""
    with failing_as("list grocery lines"):
        return await tx.rows(
            "select food_id::text as food_id, checked from public.grocery_lines "
            "where household_id = %s order by created_at asc",
            (household_id,),
        )


async def list_grocery_stores(tx: Tx, household_id: str) -> list[dict[str, Any]]:
    """The household's stores (``listStores``). Owner: kitchen (stores). Moves in
    P11."""
    with failing_as("list grocery stores"):
        return await tx.rows(
            "select id, household_id, name, sort_order from public.grocery_stores "
            "where household_id = %s order by sort_order asc, name asc",
            (household_id,),
        )


async def household_food_names(tx: Tx, household_id: str) -> list[str]:
    """The fridge's item names, then the saved recipes' ingredient names
    (``householdFoodNames``; its one reader asks only whether a name is among
    them). Owner: kitchen (fridge) and recipes. Moves in P11 and P12."""
    with failing_as("list household food names"):
        found = await tx.rows(
            "select display_name from ("
            " select f.display_name, 0 as part, f.created_at, f.id::text as id,"
            " ''::text as recipe_name, 0 as sort_order"
            " from public.fridge_items f where f.household_id = %s"
            " union all"
            " select i.display_name, 1, i.created_at, i.id::text, r.name,"
            " i.sort_order"
            " from public.recipe_ingredients i"
            " join public.recipes r on r.id = i.recipe_id"
            " where i.household_id = %s and r.verification = 'verified'"
            ") n order by part, recipe_name, sort_order, created_at, id",
            (household_id, household_id),
        )
    return [str(r["display_name"]) for r in found]


DAILY_GOAL_FIELDS = (
    "daily_calories",
    "daily_protein_g",
    "daily_carbs_g",
    "daily_fat_g",
    "daily_fiber_g",
    "daily_sugar_g",
    "daily_alcohol_g",
    "daily_caffeine_mg",
    "daily_water_ml",
)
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


async def meal_totals(
    tx: Tx, user_id: str, start_iso: str, end_iso: str
) -> dict[str, float]:
    """``sumMeals(getMealsByDate(...))``: a person's meals logged in ``[start, end)``
    summed oldest first, as TS adds them (floats summed in another order differ in
    the last bit); a null adds nothing. Owner: nutrition. Moves in P10."""
    with failing_as("get meals"):
        found = await tx.rows(
            "select calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g, alcohol_g, "
            "caffeine_mg from public.meals where user_id = %s and logged_at >= %s "
            "and logged_at < %s order by logged_at asc",
            (user_id, start_iso, end_iso),
        )
    totals: dict[str, float] = dict.fromkeys(MEAL_TOTAL_FIELDS, 0.0)
    for row in found:
        for key in MEAL_TOTAL_FIELDS:
            value = row[key]
            if value is not None:
                totals[key] += float(value)
    return totals


async def goals_for_date(
    tx: Tx, user_id: str, date: str
) -> dict[str, float | None] | None:
    """``getGoalsForDate``'s daily targets (``goalsForDate``): the standing goals
    with the day's override laid over them field by field, or ``None`` with
    neither. Owner: nutrition (goals). Moves in P10."""
    with failing_as("get goals"):
        defaults = await tx.maybe_one(
            "select daily_calories, daily_protein_g, daily_carbs_g, daily_fat_g, "
            "daily_fiber_g, daily_sugar_g, daily_alcohol_g, daily_caffeine_mg, "
            "daily_water_ml from public.nutrition_goals where user_id = %s",
            (user_id,),
            "get goals",
        )
    with failing_as("get goal day"):
        override = await tx.maybe_one(
            "select daily_calories, daily_protein_g, daily_carbs_g, daily_fat_g, "
            "daily_fiber_g, daily_sugar_g, daily_alcohol_g, daily_caffeine_mg, "
            "daily_water_ml from public.nutrition_goal_days where user_id = %s and date = %s::date",
            (user_id, date),
            "get goal day",
        )

    def num(value: object) -> float | None:
        return None if value is None else float(value)  # pyright: ignore[reportArgumentType]

    if override is None:
        if defaults is None:
            return None
        return {f: num(defaults[f]) for f in DAILY_GOAL_FIELDS}
    resolved = {
        f: num(override[f])
        if override[f] is not None
        else num(defaults and defaults[f])
        for f in DAILY_GOAL_FIELDS
    }
    if defaults is None and all(v is None for v in resolved.values()):
        return None
    return resolved
