"""``python -m foodable_api.cli merge-duplicate-foods``: the duplicate-foods merge job,
ported from the TS ``scripts/merge-duplicate-foods.ts`` and ``domain/food-merge-job.ts``.

An operator job across every household: it plans the merges ``duplicate_pairs``
finds (the same rules as ``service.duplicate_merges``, with the reason for each merge
and each skip), prints them, and with ``--apply`` makes each one with
``service.merge_foods`` in a system transaction of its own, then runs the follow-up
the REST and MCP merges run once theirs has committed (the kept food's fallback is
chosen again, and the meals from today on that hold either food, or a recipe that uses
it, follow). A dry run is the default and writes nothing.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal, cast

from foodable_api.core import recipe_follow
from foodable_api.core.actor import SystemActor
from foodable_api.core.db import run
from foodable_api.core.js_number import number_to_string
from foodable_api.core.js_text import json_stringify
from foodable_api.domains.foods import service
from foodable_api.domains.foods.repository import FoodsStore
from foodable_api.domains.foods.service import Food
from foodable_api.domains.recipes import service as recipes_service

USAGE = """Usage: bun run foods:merge-duplicates [--dry-run] [--apply] [--json] [--help]

  --dry-run   Plan merges only (default)
  --apply     Execute merges
  --json      Print JSON report
  --help      Show this message"""


@dataclass(frozen=True, slots=True)
class Side:
    id: str
    household_id: str
    kind: str
    name: str
    brand: str | None
    references: int
    created_at: str

    def wire(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "householdId": self.household_id,
            "kind": self.kind,
            "name": self.name,
            "brand": self.brand,
            "references": self.references,
            "createdAt": self.created_at,
        }


@dataclass(slots=True)
class Merge:
    keep: Side
    drop: Side
    reason: str
    fields_filled: list[str]
    # None in a dry run; ("merged", None) or ("failed", message) when applied.
    result: tuple[Literal["merged", "failed"], str | None] | None = None

    def wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "keep": self.keep.wire(),
            "drop": self.drop.wire(),
            "reason": self.reason,
            "fieldsFilled": self.fields_filled,
        }
        if self.result is not None:
            status, error = self.result
            out["result"] = (
                {"status": "merged"}
                if status == "merged"
                else {"status": "failed", "error": error}
            )
        return out


@dataclass(frozen=True, slots=True)
class Skip:
    keep: Side
    drop: Side
    reason: str

    def wire(self) -> dict[str, Any]:
        return {
            "keep": self.keep.wire(),
            "drop": self.drop.wire(),
            "reason": self.reason,
        }


@dataclass(slots=True)
class HouseholdReport:
    household_id: str
    plurals_same_food: bool
    merges: list[Merge] = field(default_factory=lambda: [])
    skipped: list[Skip] = field(default_factory=lambda: [])


@dataclass(slots=True)
class Report:
    mode: Literal["dry-run", "apply"]
    households: list[HouseholdReport]
    merged_count: int = 0
    failed_count: int = 0
    skipped_count: int = 0

    def wire(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "households": [
                {
                    "householdId": h.household_id,
                    "pluralsSameFood": h.plurals_same_food,
                    "merges": [m.wire() for m in h.merges],
                    "skipped": [s.wire() for s in h.skipped],
                }
                for h in self.households
            ],
            "mergedCount": self.merged_count,
            "failedCount": self.failed_count,
            "skippedCount": self.skipped_count,
        }


# ``FIELDS_FILLED_KEY_ORDER``: the TS names the report prints, and each one's field.
_FIELDS_FILLED = (
    ("calories", "calories"),
    ("proteinG", "protein_g"),
    ("carbsG", "carbs_g"),
    ("fatG", "fat_g"),
    ("fiberG", "fiber_g"),
    ("sugarG", "sugar_g"),
    ("saturatedFatG", "saturated_fat_g"),
    ("alcoholG", "alcohol_g"),
    ("caffeineMg", "caffeine_mg"),
    ("nutritionSource", "nutrition_source"),
    ("gramsPerEach", "grams_per_each"),
    ("gramsPerMl", "grams_per_ml"),
    ("defaultUnit", "default_unit"),
    ("allergens", "allergens"),
    ("usualStoreId", "usual_store_id"),
    ("usualAmount", "usual_amount"),
    ("usualProductId", "usual_product_id"),
    ("restockSchedule", "restock_schedule"),
)


def _js(value: float | None) -> str:
    """``String(value)`` of a JS number, ``"unknown"`` for null where asked."""
    return "null" if value is None else number_to_string(value)


def _fields_filled(state: Food, drop: Food, merged: Mapping[str, Any]) -> list[str]:
    filled: list[str] = []
    for name, attr in _FIELDS_FILLED:
        if attr == "usual_product_id":
            if not state.usual_product_id and drop.usual_product_id:
                filled.append(name)
            continue
        if attr == "usual_amount":
            before, after = state.usual_amount, merged["usual_amount"]
            if before is None and after is None:
                continue
            if (
                before is None
                or after is None
                or before.amount != after.amount
                or before.unit != after.unit
            ):
                filled.append(name)
            continue
        if attr == "allergens":
            if list(state.allergens) != list(merged["allergens"]):
                filled.append(name)
            continue
        if getattr(state, attr) != merged[attr]:
            filled.append(name)
    return filled


def _merge_reason(keep: Food, drop: Food, refs: Mapping[str, int]) -> str:
    if keep.quick_logged != drop.quick_logged:
        return "not a quick log (its numbers are per serving)"
    kr, dr = refs.get(keep.id, 0), refs.get(drop.id, 0)
    if kr != dr:
        return f"more references ({kr} vs {dr})"
    if keep.created_at != drop.created_at:
        k_date, d_date = keep.created_at[:10], drop.created_at[:10]
        shown_keep = k_date if k_date != d_date else keep.created_at
        shown_drop = d_date if k_date != d_date else drop.created_at
        return f"same references, older ({shown_keep} vs {shown_drop})"
    return "same references and age, lower id"


def _side(row: Food, refs: Mapping[str, int]) -> Side:
    return Side(
        id=row.id,
        household_id=row.household_id,
        kind=row.kind,
        name=row.name,
        brand=service.duplicate_brand_key(row.brand),
        references=refs.get(row.id, 0),
        created_at=row.created_at,
    )


def duplicate_pairs(
    foods: Sequence[Food],
    refs: Mapping[str, int],
    aliases: Mapping[str, Sequence[str]],
    *,
    plurals: bool = False,
) -> tuple[list[Merge], list[Skip]]:
    """``duplicatePairs``: the merges the job makes, as ``mergeFoods`` would make them
    one after another (each against the kept food as the ones before left it), and the
    pairs it leaves, with why. ``created_at`` is the row's JSON timestamp text."""
    group_key = service.plural_free_food_key if plurals else service.loose_food_key
    by_id = {row.id: row for row in foods}
    alias_owner: dict[str, str] = {}
    for food_id, texts in aliases.items():
        for raw in texts:
            norm = service.normalize_food_name(raw)
            if norm:
                alias_owner[norm] = food_id
    planned: dict[str, str] = {}
    live = [row for row in foods if row.archived_at is None]
    live_plain = [row for row in live if row.generic_food_id is None]

    def has_products(food_id: str) -> bool:
        return any(row.generic_food_id == food_id for row in live)

    by_key: dict[tuple[str, str, str, str | None], list[Food]] = {}
    for row in live_plain:
        loose = group_key(row.name)
        if not loose:
            continue
        key = (
            row.household_id,
            row.kind,
            loose,
            service.duplicate_brand_key(row.brand),
        )
        by_key.setdefault(key, []).append(row)
    groups = [
        by_key[key]
        for key in sorted(
            (k for k, rows in by_key.items() if len(rows) >= 2),
            key=service.duplicate_group_sort_key,
        )
    ]

    merges: list[Merge] = []
    skipped: list[Skip] = []
    for group in groups:
        rows = service.duplicate_survivor_order(group, refs)
        keep_original = rows[0]
        state: Food = service.copy_food(keep_original)
        accepted: list[str] = []
        for drop in rows[1:]:
            keep_side, drop_side = _side(keep_original, refs), _side(drop, refs)

            def skip(
                reason: str, keep_side: Side = keep_side, drop_side: Side = drop_side
            ) -> None:
                skipped.append(Skip(keep_side, drop_side, reason))

            if state.id == drop.id:
                skip("Pick two different foods to merge.")
                continue
            if service.family_of(state) == service.family_of(drop):
                skip("Those are already the same food. Use Set usual instead.")
                continue
            if state.kind != drop.kind:
                skip("Foods must be the same kind to merge.")
                continue
            if any(has_products(i) for i in [state.id, *accepted]) and has_products(
                drop.id
            ):
                skip("both have products")
                continue
            if state.usual_product_id is not None and drop.usual_product_id is not None:
                skip("both have a usual product")
                continue
            drop_norm = service.normalize_food_name(drop.name)
            owner = alias_owner.get(drop_norm)
            if owner is None:
                owner = planned.get(f"{drop.household_id}\0{drop_norm}")
            if owner is not None and owner not in {
                keep_original.id,
                drop.id,
                *accepted,
            }:
                found = by_id.get(owner)
                label = found.name if found is not None else owner
                skip(f'"{drop.name}" is already another name for "{label}"')
                continue
            if (
                state.grams_per_each is not None
                and drop.grams_per_each is not None
                and state.grams_per_each != drop.grams_per_each
            ):
                skip(
                    f"grams per each differ: {_js(state.grams_per_each)} vs "
                    f"{_js(drop.grams_per_each)}"
                )
                continue
            if (
                state.grams_per_ml is not None
                and drop.grams_per_ml is not None
                and state.grams_per_ml != drop.grams_per_ml
            ):
                skip(
                    f"grams per ml differ: {_js(state.grams_per_ml)} vs "
                    f"{_js(drop.grams_per_ml)}"
                )
                continue
            keep_unit = service.ledger_default_unit(state)
            drop_unit = service.ledger_default_unit(drop)
            if keep_unit != drop_unit:
                skip(f"default unit differs: {keep_unit} vs {drop_unit}")
                continue
            conflict = service.nutrition_block_conflict(state, drop)
            if conflict:
                skip(conflict)
                continue
            merged: dict[str, Any] = service.merged_food_fields(state, drop)
            generic: str | None = state.generic_food_id or drop.generic_food_id
            filled = _fields_filled(state, drop, merged)
            merges.append(
                Merge(
                    keep_side,
                    drop_side,
                    _merge_reason(keep_original, drop, refs),
                    filled,
                )
            )
            # ``state`` is read again by the next pair, so its type is stated here, not
            # inferred from ``replace`` over the very variable it is assigned to.
            state = cast(
                "Food",
                replace(
                    state,
                    **merged,
                    usual_product_id=state.usual_product_id or drop.usual_product_id,
                    generic_food_id=generic,
                ),
            )
            if generic:
                state.usual_added_at = None
            accepted.append(drop.id)
            if (
                drop_norm
                and drop_norm != keep_original.normalized_name
                and drop_norm not in alias_owner
            ):
                planned.setdefault(
                    f"{drop.household_id}\0{drop_norm}", keep_original.id
                )
    return merges, skipped


def _label(name: str, brand: str | None) -> str:
    quoted = json_stringify(name)
    return quoted if brand is None else f"{quoted} ({brand})"


def format_report(report: Report) -> str:
    """``formatMergeJobReport``: the text the job prints without ``--json``."""
    lines: list[str] = []
    if report.mode == "dry-run":
        lines.append("DRY RUN — nothing was written. Re-run with --apply to merge.")
    else:
        lines.append("APPLY")
    lines.append("")
    any_listed = False
    for h in report.households:
        n, m = len(h.merges), len(h.skipped)
        if n == 0 and m == 0:
            continue
        any_listed = True
        plurals = " (singular and plural are one food)" if h.plurals_same_food else ""
        lines.append(f"Household {h.household_id}{plurals}: {n} to merge, {m} skipped")
        for merge in h.merges:
            lines.append(
                f"KEEP {_label(merge.keep.name, merge.keep.brand)} {merge.keep.id} — "
                f"{merge.reason}"
            )
            lines.append(
                f"  drop {_label(merge.drop.name, merge.drop.brand)} {merge.drop.id} "
                f"({merge.drop.references} references)"
            )
            fills = ", ".join(merge.fields_filled) if merge.fields_filled else "nothing"
            lines.append(f"  fills: {fills}")
            if merge.result is not None:
                status, error = merge.result
                lines.append(
                    "  result: merged"
                    if status == "merged"
                    else f"  result: failed — {error}"
                )
        if h.skipped:
            lines.append("Skipped")
            for s in h.skipped:
                lines.append(
                    f"{_label(s.keep.name, s.keep.brand)} / "
                    f"{_label(s.drop.name, s.drop.brand)}: {s.reason}"
                )
        lines.append("")
    if not any_listed:
        lines.append("Nothing to merge.")
        lines.append("")
    lines.append(
        f"Summary: merged {report.merged_count}, failed {report.failed_count}, "
        f"skipped {report.skipped_count}."
    )
    return "\n".join(lines)


def parse_args(argv: Sequence[str]) -> tuple[bool, bool, bool] | str:
    """``parseMergeJobArgs``: ``(apply, json, help)``, or the refusal to print."""
    allowed = {"--dry-run", "--apply", "--json", "--help"}
    for arg in argv:
        if arg.startswith("-") and arg not in allowed:
            return f"{USAGE}\n\nUnknown flag: {arg}"
    if "--apply" in argv and "--dry-run" in argv:
        return f"{USAGE}\n\n--apply and --dry-run together are not allowed."
    return "--apply" in argv, "--json" in argv, "--help" in argv


async def _household_ids() -> list[str]:
    async with run(SystemActor()) as tx:
        rows = await tx.rows(
            "select id::text as id from public.households order by created_at asc, id asc",
            (),
        )
    return [str(r["id"]) for r in rows]


async def _catalog(
    household_id: str,
) -> tuple[list[Food], dict[str, int], dict[str, list[str]], bool]:
    async with run(SystemActor()) as tx:
        store = FoodsStore(tx)
        rows = await store.list_foods(household_id)
        # The TS store read each created_at through json_agg in UTC: that text is
        # what the report prints and what ties sort on.
        stamps = {
            str(r["id"]): str(r["created_at"])
            for r in await tx.rows(
                "select id::text as id, to_json(created_at) #>> '{}' as created_at "
                "from public.foods where household_id = %s",
                (household_id,),
            )
        }
        foods = [service.food_from_row(row) for row in rows]
        foods = [replace(f, created_at=stamps.get(f.id, f.created_at)) for f in foods]
        refs = await store.count_food_refs(household_id)
        aliases = await store.list_all_aliases(household_id)
        plurals = bool(await store.plurals_same_food(household_id))
    return foods, refs, aliases, plurals


async def _merge(household_id: str, keep_id: str, drop_id: str) -> None:
    async with run(SystemActor()) as tx:
        await service.merge_foods(FoodsStore(tx), household_id, keep_id, drop_id)


async def _follow(household_id: str, keep_id: str, drop_id: str) -> None:
    """What the REST merge runs once its transaction has committed. It logs its own
    failures (to stderr, here) and never raises: the merge it follows stays merged."""
    await recipe_follow.after_food_write(
        SystemActor(), household_id, [keep_id, drop_id], refresh_fallbacks=True
    )


def _message(err: BaseException) -> str:
    message = getattr(err, "message", None)
    return message if isinstance(message, str) else str(err)


async def run_job(*, apply: bool) -> Report:
    """``runMergeJob``: every household, oldest first."""
    report = Report(mode="apply" if apply else "dry-run", households=[])
    if apply:
        # The follow-up reaches the recipes only through the function their domain
        # installs; the api's process has it from boot, this one asks for it here.
        recipes_service.install_seams()
    for household_id in await _household_ids():
        foods, refs, aliases, plurals = await _catalog(household_id)
        planned, skipped = duplicate_pairs(foods, refs, aliases, plurals=plurals)
        if apply:
            for merge in planned:
                try:
                    await _merge(household_id, merge.keep.id, merge.drop.id)
                except (
                    Exception
                ) as err:  # each failure is reported per merge, as TS did
                    merge.result = ("failed", _message(err))
                    report.failed_count += 1
                    continue
                merge.result = ("merged", None)
                report.merged_count += 1
                await _follow(household_id, merge.keep.id, merge.drop.id)
        report.skipped_count += len(skipped)
        report.households.append(
            HouseholdReport(household_id, plurals, planned, skipped)
        )
    return report


__all__ = [
    "USAGE",
    "Report",
    "duplicate_pairs",
    "format_report",
    "parse_args",
    "run_job",
]
