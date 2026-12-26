"""``/api/v1/foods``: the household catalog, product scores and the Usuals list
(what the web's product pages, ``/api/foods/search`` and Usuals read and write)."""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from foodable_api.core import food_source, recipe_follow
from foodable_api.core import product_score as ps
from foodable_api.core.auth.viewer import Viewer, member_viewer
from foodable_api.core.db import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    Tx,
    advisory_xact_lock,
    decode_cursor,
    encode_cursor,
    run,
)
from foodable_api.core.dismissals import dismissed_key_set, list_for_household
from foodable_api.core.errors import ApiError, Code, problem_responses
from foodable_api.core.ids import is_pg_uuid
from foodable_api.core.js_number import js_sum
from foodable_api.core.js_text import PostgresText, js_trim
from foodable_api.core.notify import NotifyQueue, notifier_for
from foodable_api.core.permissions import Denied, can
from foodable_api.domains.foods import repository as repo
from foodable_api.domains.foods import service
from foodable_api.domains.foods.repository import FoodsStore
from foodable_api.domains.foods.schemas import (
    BarcodeFoodAdd,
    BarcodeFoodAdded,
    BarcodeOpen,
    BarcodeOpened,
    BarcodeResolve,
    BarcodeResolved,
    BulkDone,
    ConceptList,
    ConceptRef,
    ConceptSet,
    DuplicatePairOut,
    FoodCatalog,
    FoodDetailOut,
    FoodEdit,
    FoodList,
    FoodMatches,
    FoodMergeCreate,
    FoodOut,
    FoodPairMergeCreate,
    FoodRow,
    HouseholdScoreDefaultUpdate,
    PossibleDuplicates,
    ProductAdd,
    ProductAdded,
    ProductPageOut,
    ProductPageScore,
    ProductScoreOut,
    RestockScheduleSet,
    SavedBulkArchive,
    ScanCreate,
    ScoreChoiceIn,
    ScoreChoiceOut,
    ScoreSettingsOut,
    ScoreSettingsUpdate,
    UsualAdd,
    UsualAdded,
    UsualAmountIn,
    UsualList,
    UsualProductSet,
    UsualScan,
)
from foodable_api.domains.household import service as household
from foodable_api.domains.kitchen import service as kitchen
from foodable_api.domains.profile import service as profile
from foodable_api.domains.recipes import service as recipes_service

router = APIRouter(prefix="/api/v1/foods", tags=["foods"])

_ERRORS = (Code.unauthenticated, Code.no_household)


def _household(found: Viewer) -> str:
    return str(found.household_id)


async def _require_food(found: Viewer, food_id: UUID) -> None:
    """404 ``not_found`` unless the path names a live food of the viewer's household:
    an unknown id, an archived food and another household's food alike (row level
    security hides the last). The tools keep TS's "Unknown food." text."""
    async with run(found.actor) as tx:
        row = await FoodsStore(tx).get_food(_household(found), str(food_id))
    if row is None or row["archived_at"] is not None:
        raise ApiError(Code.not_found)


@router.get(
    "/foods",
    operation_id="foods_list_foods",
    summary="The household's live foods and products, a page at a time",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def list_foods(
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    cursor: str | None = None,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FoodList:
    try:
        after = decode_cursor(cursor) if cursor is not None else None
    except ValueError as error:
        raise ApiError(Code.invalid_input, "That cursor is not valid.") from error
    household_id = _household(found)
    async with run(found.actor) as tx:
        store = FoodsStore(tx)
        rows = await store.foods_page(household_id, limit + 1, after)
        foods = [service.food_from_row(r) for r in rows[:limit]]
        payloads = [
            await service.food_payload_of(store, household_id, food) for food in foods
        ]
    next_cursor = (
        encode_cursor(str(rows[limit - 1]["created_at"]), foods[-1].id)
        if len(rows) > limit
        else None
    )
    return FoodList(
        foods=[FoodOut.model_validate(p) for p in payloads], next_cursor=next_cursor
    )


async def read_catalog(
    tx: Tx, household_id: str, also: Sequence[str] = (), *, shows_ai: bool = False
) -> FoodCatalog:
    store = FoodsStore(tx)
    listed = await service.list_foods(store, household_id)
    aliases = await store.list_all_aliases(household_id)
    barcoded = await store.list_barcoded_food_ids(household_id)
    live = {f.id: f for f in listed}
    asked = list(dict.fromkeys(also))
    wanted = [i for i in asked if i not in live]
    found = await service.foods_by_ids(store, household_id, wanted) if wanted else {}
    extra: list[service.Food] = list(found.values())
    # ``effective_foods_by_ids`` reads each asked food's usual product too, live or not.
    # A fallback product is only ever read live, so it is already in the listing.
    named = [live[i] for i in asked if i in live] + extra
    usual = list(
        dict.fromkeys(
            f.usual_product_id
            for f in named
            if f.usual_product_id
            and f.usual_product_id not in live
            and f.usual_product_id not in found
        )
    )
    if usual:
        extra += list((await service.foods_by_ids(store, household_id, usual)).values())
    # Each row carries its numbers and factors as every reader resolves them, read
    # through the usual and fallback products of the same listing (a product that is
    # archived or not filed under the food counts as none, as everywhere).
    by_id = {f.id: f for f in [*listed, *extra]}
    # The name of every ingredient the rows carry, in one statement.
    names = await service.concept_names_of(store, by_id.values())

    def row(f: service.Food) -> service.FoodRow:
        return service.catalog_row(f, by_id, names, shows_ai=shows_ai)

    return FoodCatalog(
        foods=[row(f) for f in listed],
        aliases=aliases,
        barcoded_food_ids=sorted(barcoded),
        extra=[row(f) for f in extra],
    )


@router.get(
    "/food-rows",
    operation_id="foods_list_food_rows",
    summary="Every live food with all its columns, its aliases and its barcodes",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def list_food_rows(
    also: list[UUID] = Query(default_factory=list[UUID]),  # noqa: B008
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FoodCatalog:
    """``also`` names foods to return even when archived (in ``extra``). Each row
    carries ``score`` and ``score_label`` for the viewer's score settings."""
    return await scored_food_catalog(also, found)


async def scored_food_catalog(
    also: Sequence[UUID | str],
    found: Viewer,
    weights: Mapping[str, float] | None = None,
    shows_ai: bool | None = None,
) -> FoodCatalog:
    """The catalog with each row scored for the viewer: by ``weights`` when the
    caller has read them, else by the settings read here in the same transaction.
    The agent icon follows the viewer's Show AI: ``shows_ai`` when the caller has it
    (a view reads the viewer's profile anyway), else read here."""
    household_id = _household(found)
    async with run(found.actor) as tx:
        if shows_ai is None:
            shows_ai = await profile.shows_ai(tx, found.user_id)
        catalog = await read_catalog(
            tx, household_id, [str(i) for i in also], shows_ai=shows_ai
        )
        if weights is None:
            weights = (
                await service.resolved_score_settings(tx, household_id, found.user_id)
            ).weights
    return service.scored_catalog(catalog, weights)


def _choice(choice: ps.ScoreChoice | None) -> ScoreChoiceOut | None:
    if choice is None:
        return None
    weights = None if choice.weights is None else dict(choice.weights)
    return ScoreChoiceOut(preset=choice.preset, weights=weights)


async def read_score_settings(
    tx: Tx, household_id: str, user_id: str
) -> ScoreSettingsOut:
    """``scoreSettingsForViewer``: the member's row, the household's default and what
    they resolve to."""
    stored, default = await service.score_choices(tx, household_id, user_id)
    settings = ps.viewer_score_settings(stored, default)
    member = (
        None
        if stored is None or stored.preset == "household"
        else ps.ScoreChoice(stored.preset, stored.weights)
    )
    return ScoreSettingsOut(
        member=_choice(member),
        household_default=_choice(default),
        weights=settings.weights,
        preset=settings.preset,
        warn_traces=settings.warn_traces,
        compare_goals=settings.compare_goals,
    )


@router.get(
    "/score-settings/me",
    operation_id="foods_get_own_score_settings",
    summary="The viewer's product-score settings and the weights they resolve to",
    responses=problem_responses(*_ERRORS),
)
async def get_own_score_settings(
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> ScoreSettingsOut:
    async with run(found.actor) as tx:
        return await read_score_settings(tx, _household(found), found.user_id)


SCORE_PRESET_ERROR = "Pick a score preset."
SCORE_WEIGHT_RANGE_ERROR = "Each weight is a whole number from 0 to 100."
SCORE_WEIGHTS_SUM_ERROR = "Give at least one part a weight above 0."


def checked_choice(choice: ScoreChoiceIn) -> ps.ScoreChoice:
    """``validateScoreChoice``: a known preset; custom weights for every part,
    whole numbers from 0 to 100, at least one above 0 (422 otherwise)."""
    if choice.preset not in ps.SCORE_PRESET_LABELS:
        raise ApiError(Code.invalid_input, SCORE_PRESET_ERROR)
    if choice.preset != "custom":
        return ps.ScoreChoice(choice.preset, None)
    raw = choice.weights or {}
    weights: dict[str, float] = {}
    for part in ps.SCORE_PARTS:
        value = raw.get(part)
        if value is None or value != int(value) or not 0 <= value <= 100:
            raise ApiError(Code.invalid_input, SCORE_WEIGHT_RANGE_ERROR)
        weights[part] = int(value)
    if set(raw) - set(ps.SCORE_PARTS):
        raise ApiError(Code.invalid_input, SCORE_WEIGHT_RANGE_ERROR)
    if js_sum(weights.values()) <= 0:
        raise ApiError(Code.invalid_input, SCORE_WEIGHTS_SUM_ERROR)
    return ps.ScoreChoice("custom", weights)


@router.patch(
    "/score-settings/me",
    operation_id="foods_update_own_score_settings",
    summary="Change the viewer's product-score choice or switches",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def update_own_score_settings(
    body: ScoreSettingsUpdate,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> ScoreSettingsOut:
    """``updateMemberScoreSettings``: the record is read, the fields sent laid over
    it and the whole record written back, so one switch keeps the rest."""
    household_id = _household(found)
    choice = (
        (None if body.choice is None else checked_choice(body.choice))
        if "choice" in body.model_fields_set
        else ...
    )
    async with run(found.actor) as tx:
        row = await repo.member_score_settings(tx, household_id, found.user_id)
        base = (
            ps.member_score_settings_from_row(row)
            if row
            else ps.MemberScoreSettings("household", None, True, True)
        )
        preset, weights = base.preset, base.weights
        if choice is not ...:
            preset = choice.preset if choice else "household"
            weights = choice.weights if choice else None
        await repo.put_member_score_settings(
            tx,
            household_id,
            found.user_id,
            ps.MemberScoreSettings(
                preset,
                weights,
                base.warn_traces if body.warn_traces is None else body.warn_traces,
                base.compare_goals
                if body.compare_goals is None
                else body.compare_goals,
            ),
        )
        return await read_score_settings(tx, household_id, found.user_id)


@router.put(
    "/score-settings/household",
    operation_id="foods_set_household_score_default",
    summary="Set or clear the household's default product-score choice",
    responses=problem_responses(*_ERRORS, Code.forbidden, Code.invalid_input),
)
async def set_household_score_default(
    body: HouseholdScoreDefaultUpdate,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> ScoreSettingsOut:
    """Owners and admins only (``household.manage``)."""
    household_id = _household(found)
    verdict = can(found.user_id, found.role, "household.manage")
    if isinstance(verdict, Denied):
        raise ApiError(
            Code.forbidden, "Only an owner or admin can change the household default."
        )
    choice = None if body.choice is None else checked_choice(body.choice)
    async with run(found.actor) as tx:
        await repo.set_household_score_default(tx, household_id, choice)
        return await read_score_settings(tx, household_id, found.user_id)


@router.get(
    "/matches",
    operation_id="foods_list_matches",
    summary="Household foods matching the words, then Open Food Facts hits",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def list_matches(
    q: str = "",
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FoodMatches:
    query = js_trim(q)
    if not query:
        return FoodMatches(foods=[])
    household_id = _household(found)
    off_hits: list[dict[str, Any]] = []
    try:
        # No household names, as the web's search passes none: the copy ranks the
        # hits, and the catalog puts the household's own foods first.
        off_hits = await food_source.search_foods_by_name(query, [])
    except Exception:
        off_hits = []
    async with run(found.actor) as tx:
        foods = await service.search_food_catalog(
            FoodsStore(tx), household_id, query, off_hits
        )
    return FoodMatches(foods=foods)


@router.get(
    "/foods/{food_id}",
    operation_id="foods_get_food",
    summary="One catalog food with its products and effective nutrition",
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def get_food(
    food_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FoodDetailOut:
    await _require_food(found, food_id)
    household_id = _household(found)
    async with run(found.actor) as tx:
        store = FoodsStore(tx)
        dismissed = dismissed_key_set(await list_for_household(tx, household_id))
        weights = (
            await service.resolved_score_settings(tx, household_id, found.user_id)
        ).weights
        payload = await service.get_food_payload(
            store, household_id, str(food_id), dismissed, weights
        )
    return FoodDetailOut.model_validate(payload)


async def _shows_alcohol(found: Viewer) -> bool:
    return profile.alcohol_enabled_of(
        await profile.get_profile(found.actor, found.user_id)
    )


@router.get(
    "/foods/{food_id}/score",
    operation_id="foods_get_score",
    summary="The product's score with the viewer's weights, and each member's check",
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def get_score(
    food_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> ProductScoreOut:
    await _require_food(found, food_id)
    out = await service.rate_product(
        found.actor,
        _household(found),
        food_id=str(food_id),
        barcode=None,
        score_for=found.user_id,
        only_member=None,
        shows_alcohol=await _shows_alcohol(found),
    )
    return ProductScoreOut.model_validate(out)


@router.get(
    "/barcodes/{barcode}/score",
    operation_id="foods_get_barcode_score",
    summary="Score a barcode: the household food filed under it, else Open Food Facts",
    responses=problem_responses(*_ERRORS, Code.invalid_input, Code.lookup_failed),
)
async def get_barcode_score(
    barcode: str,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> ProductScoreOut:
    """A barcode no household food holds is looked up in the local copy; when that
    lookup fails (the copy is still loading, or could not be read) the answer is 502
    ``lookup_failed`` with the failure's words in ``detail``, which the web's barcode
    page shows."""
    try:
        out = await service.rate_product(
            found.actor,
            _household(found),
            food_id=None,
            barcode=barcode,
            score_for=found.user_id,
            only_member=None,
            shows_alcohol=await _shows_alcohol(found),
        )
    except food_source.OffLookupError as error:
        raise ApiError(Code.lookup_failed, str(error)) from error
    return ProductScoreOut.model_validate(out)


# The FoodEdit keys that are FoodPatch's own (the rest are links).
_EDIT_PATCH_KEYS = (
    "name", "brand", "default_unit", "grams_per_each", "grams_per_ml",
    "calories", "protein_g", "carbs_g", "fat_g", "fiber_g", "sugar_g",
    "alcohol_g", "caffeine_mg", "allergens", "aliases", "archived",
)  # fmt: skip


@router.patch(
    "/foods/{food_id}",
    operation_id="foods_update_food",
    summary="Edit a saved food: its name, nutrition, aliases, links, or archive it",
    responses=problem_responses(
        *_ERRORS,
        Code.not_found,
        Code.invalid_input,
        Code.quick_logged_food,
        Code.needs_macros,
        Code.last_product_numbers,
        Code.last_numbers,
    ),
)
async def update_food(
    food_id: UUID,
    body: FoodEdit,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FoodOut:
    """All of it or none of it, in one transaction: the edit is checked whole,
    then the food is filed under its plain food, given its usual, and saved."""
    await _require_food(found, food_id)
    household_id = _household(found)
    given = body.model_fields_set
    fid = str(food_id)
    patch = service.FoodPatch(
        **{key: getattr(body, key) for key in _EDIT_PATCH_KEYS if key in given}
    )
    if patch.given("allergens") and patch.allergens is None:
        patch.allergens = []
    generic = _linked_id(given, "generic_food_id", body.generic_food_id)
    usual = _linked_id(given, "usual_product_id", body.usual_product_id)
    queue = NotifyQueue(notifier_for(found.actor, household_id, found.user_id))
    left: str | None = None
    moves = (
        service.patch_moves_fallback(patch)
        or "generic_food_id" in given
        or "usual_product_id" in given
    )
    # A name or a brand that differs is matched to an ingredient again
    # (``update_food``): the plain foods are locked first for any edit that names one.
    locking = moves or service.patch_rematches(patch)
    try:
        async with run(found.actor) as tx:
            store = FoodsStore(tx)

            # Every food the edit rewrites or files under, by id, before anything is
            # read (step 0 of the lock order): a merge of any of them runs before or
            # after this edit, never through it. Archiving rewrites the links of the
            # foods linked to this one, and re-filing it the usual link of the plain
            # food it leaves, so those are locked here too.
            # The links are read before they are locked; one that changed by the
            # time they are held is taken with the rest again, in order.
            async def plan() -> dict[str, repo.FoodLock]:
                locks: dict[str, repo.FoodLock] = {fid: "no key update"}
                if patch.given("archived") and patch.archived is True:
                    locks = await service.archive_locks(store, household_id, [fid])
                elif "generic_food_id" in given:
                    before = await service.get_food(store, household_id, fid)
                    if before is not None and before.generic_food_id:
                        locks[before.generic_food_id] = "no key update"
                if usual:
                    locks.setdefault(usual, "no key update")
                if generic:
                    locks.setdefault(generic, "key share")
                if locking:
                    # The plain foods a fallback refresh of any of them writes, and
                    # each live product of those (``key share``, taken when a pick
                    # names it), in this step with the rest and never after a product.
                    locks = await service.with_plain_foods(store, household_id, locks)
                return locks

            await service.lock_foods_until_stable(store, household_id, plan)
            if "generic_food_id" in given or patch.archived is True:
                # The plain food it is filed under now: archiving a product unfiles
                # it, and the recipes reading through it are found by that food.
                held = await service.get_food(store, household_id, fid)
                left = None if held is None else held.generic_food_id
            purchase = _purchase_of(given, body.usual_store_id, body.usual_amount)
            if purchase is not None:
                await service.parse_usual_purchase(store, household_id, purchase)
                await service.hold_usual_store(
                    store, household_id, purchase.usual_store_id
                )
                patch.usual_store_id = purchase.usual_store_id
                patch.usual_amount = purchase.usual_amount
            await service.build_food_update(store, household_id, fid, patch)
            # What filing would lose is judged once the numbers typed in the same edit
            # are written: nothing is lost when they replace what the food read.
            filing_left: dict[str, service.Standing] = {}
            if "generic_food_id" in given:
                await service.link_product(
                    store,
                    household_id,
                    fid,
                    generic,
                    queue.notify,
                    filing_left=filing_left,
                )
            if "usual_product_id" in given:
                await service.set_usual_product(
                    store, household_id, fid, usual, None, queue.notify
                )
            named = (
                await service.get_food(store, household_id, fid)
                if service.patch_rematches(patch)
                else None
            )
            saved = await service.update_food(store, household_id, fid, patch)
            # The name or the brand matched another ingredient (or none): its numbers
            # can move.
            rematched = named is not None and saved.concept != named.concept
            await service.refuse_lost_numbers(
                store, household_id, filing_left, "filing"
            )
            payload = await service.food_payload_of(store, household_id, saved)
    except BaseException:
        queue.discard()
        raise
    await queue.flush()
    if service.patch_tells_recipes(patch) or moves or rematched:
        await recipe_follow.after_food_write(
            found.actor, household_id, [fid, left, generic, usual]
        )
    return FoodOut.model_validate(payload)


def _linked_id(given: set[str], key: str, raw: str | None) -> str | None:
    """A food the Saved edit links (its plain food or its usual product): blank is
    none, and text that is not a uuid names no food, so it is "Unknown food.", as a
    food that is gone, never a server fault."""
    if key not in given:
        return None
    value = js_trim(raw or "") or None
    if value is not None and not is_pg_uuid(value):
        raise service.FoodsInputError("Unknown food.")
    return value


@router.get(
    "/concepts",
    operation_id="foods_search_concepts",
    summary="Search OFF's ingredients (the entries a food can be matched to) by name",
    responses=problem_responses(*_ERRORS, Code.bad_request, Code.invalid_input),
)
async def search_concepts(
    q: PostgresText | None = None,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> ConceptList:
    """The 20 closest entries of the ingredients taxonomy to ``q``, which is trimmed
    and 2 to 100 characters long (else ``400``): each with its id and its English name
    (or its slug where it has none)."""
    async with run(found.actor) as tx:
        hits = await service.search_concepts(FoodsStore(tx), q)
    return ConceptList(concepts=[ConceptRef(id=i, name=n) for i, n in hits])


@router.put(
    "/foods/{food_id}/concept",
    operation_id="foods_set_concept",
    summary="Choose a plain food's ingredient, or clear it",
    responses=problem_responses(
        *_ERRORS,
        Code.forbidden,
        Code.not_found,
        Code.invalid_input,
        Code.unknown_concept,
        Code.not_a_plain_food,
        Code.last_numbers,
    ),
)
async def set_concept(
    food_id: UUID,
    body: ConceptSet,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FoodRow:
    """The food's ingredient is the person's from now on, so a rename leaves it as it
    is (a cleared one stays cleared). A different one lets go of what the old one
    gave the food and reads the new one's numbers; with ``strict-macros`` on, a choice
    that would leave the food no numbers is refused. Needs the right to edit foods."""
    verdict = can(found.user_id, found.role, "food.edit")
    if isinstance(verdict, Denied):
        raise ApiError(Code.forbidden, verdict.reason)
    await _require_food(found, food_id)
    household_id = _household(found)
    fid = str(food_id)
    async with run(found.actor) as tx:
        store = FoodsStore(tx)
        try:
            saved = await service.set_concept(store, household_id, fid, body.concept)
        except service.FoodsInputError as error:
            raise ApiError(Code.not_found) from error
        shows_ai = await profile.shows_ai(tx, found.user_id)
        (row,) = await service.catalog_rows_of(
            store, household_id, [saved], shows_ai=shows_ai
        )
    await recipe_follow.after_food_write(found.actor, household_id, [fid])
    return row


@router.post(
    "/merges",
    operation_id="foods_create_merge",
    summary="Merge one saved food into another, which keeps everything",
    responses=problem_responses(*_ERRORS, Code.invalid_input, Code.quick_logged_food),
)
async def create_merge(
    body: FoodMergeCreate,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FoodOut:
    household_id = _household(found)
    async with run(found.actor) as tx:
        store = FoodsStore(tx)
        saved = await service.merge_foods(
            store, household_id, body.keep_id, body.drop_id
        )
        payload = await service.food_payload_of(store, household_id, saved)
    await recipe_follow.after_food_write(
        found.actor,
        household_id,
        [body.keep_id, body.drop_id],
        refresh_fallbacks=True,
    )
    payload = await service.payload_after_follow_up(found.actor, household_id, payload)
    return FoodOut.model_validate(payload)


@router.put(
    "/foods/{food_id}/usual-product",
    operation_id="foods_set_usual_product",
    summary="Make a product the food's usual one, or clear it",
    responses=problem_responses(
        *_ERRORS,
        Code.not_found,
        Code.invalid_input,
        Code.forbidden,
        Code.quick_logged_food,
        Code.needs_macros,
        Code.last_product_numbers,
        Code.last_numbers,
    ),
)
async def set_usual_product(
    food_id: UUID,
    body: UsualProductSet,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FoodOut:
    service.require_food_edit_for_macros(found.user_id, found.role, body.macros)
    await _require_food(found, food_id)
    product_id = None if body.product_id is None else str(body.product_id)
    household_id = _household(found)
    given = body.model_fields_set
    purchase = None
    if "usual_store_id" in given or "usual_amount" in given:
        purchase = service.UsualPurchase()
        if "usual_store_id" in given:
            purchase.usual_store_id = body.usual_store_id
        if "usual_amount" in given:
            amount = body.usual_amount
            purchase.usual_amount = (
                None if amount is None else (amount.amount, amount.unit)
            )
    queue = NotifyQueue(notifier_for(found.actor, household_id, found.user_id))
    try:
        async with run(found.actor) as tx:
            store = FoodsStore(tx)
            saved = await service.set_usual_product(
                store,
                household_id,
                str(food_id),
                product_id,
                purchase,
                queue.notify,
                body.macros,
            )
            if body.restock_when_low is not None:
                saved = await service.set_restock_when_low(
                    store, household_id, str(food_id), body.restock_when_low
                )
            weights = {"grams_per_ml", "grams_per_each"} & given
            if weights:
                saved = await service.update_food(
                    store,
                    household_id,
                    str(food_id),
                    service.FoodPatch(
                        **{key: getattr(body, key) for key in sorted(weights)}
                    ),
                )
            payload = await service.food_payload_of(store, household_id, saved)
    except BaseException:
        queue.discard()
        raise
    await queue.flush()
    await recipe_follow.after_food_write(
        found.actor, household_id, [str(food_id), product_id]
    )
    return FoodOut.model_validate(payload)


@router.put(
    "/foods/{food_id}/restock-schedule",
    operation_id="foods_set_restock_schedule",
    summary="Set a usual's restock schedule, paused switch and low level",
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def set_restock_schedule(
    food_id: UUID,
    body: RestockScheduleSet,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FoodOut:
    await _require_food(found, food_id)
    household_id = _household(found)
    async with run(found.actor) as tx:
        store = FoodsStore(tx)
        saved = await service.set_restock_schedule(
            store,
            household_id,
            str(food_id),
            schedule=body.restock_schedule,
            every_weeks=body.restock_every_weeks,
            paused=body.restock_paused,
            low_level=body.restock_low_level,
        )
        payload = await service.food_payload_of(store, household_id, saved)
    return FoodOut.model_validate(payload)


@router.post(
    "/foods/{food_id}/products",
    operation_id="foods_create_product",
    summary="File a product under a plain food: picked, scanned or typed by hand",
    status_code=201,
    responses=problem_responses(
        *_ERRORS,
        Code.not_found,
        Code.invalid_input,
        Code.lookup_failed,
        Code.forbidden,
        Code.quick_logged_food,
        Code.needs_macros,
        Code.last_product_numbers,
        Code.last_numbers,
    ),
)
async def create_product(
    food_id: UUID,
    body: ProductAdd,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> ProductAdded:
    """The usual's first product becomes its usual (which tells the household)."""
    service.require_food_edit_for_macros(found.user_id, found.role, body.macros)
    await _require_food(found, food_id)
    household_id = _household(found)
    queue = NotifyQueue(notifier_for(found.actor, household_id, found.user_id))
    left: str | None = None
    try:
        async with run(found.actor) as tx:
            store = FoodsStore(tx)
            plain = await service.find_food_by_id(store, household_id, str(food_id))
            if body.new_product is not None:
                typed = body.new_product
                fields = typed.model_dump(exclude={"name"})
                made = await service.create_product(
                    store,
                    household_id,
                    str(food_id),
                    typed.name,
                    fields,
                    queue.notify,
                    make_usual=not plain.usual_product_id,
                )
                added = ProductAdded(
                    product_id=made.id, made_usual=not plain.usual_product_id
                )
            elif body.product_id is not None:
                picked = await service.find_food_by_id(
                    store, household_id, str(body.product_id)
                )
                # The plain food the product is filed under now: filing it here
                # clears that food's usual link, and the recipes reading through
                # it are found by that food.
                left = picked.generic_food_id
                product, made_usual = await service.add_product(
                    store,
                    household_id,
                    str(food_id),
                    picked.id,
                    queue.notify,
                    body.macros,
                )
                added = ProductAdded(product_id=product.id, made_usual=made_usual)
            elif body.barcode:
                # The scanned product is filled and filed under every food it needs
                # held first (``file_scanned_product``), the plain food it is under
                # now, which the filing leaves, among them.
                product, made_usual, left = await service.file_scanned_product(
                    store,
                    household_id,
                    str(food_id),
                    body.barcode,
                    queue.notify,
                    macros=body.macros,
                )
                added = ProductAdded(product_id=product.id, made_usual=made_usual)
            else:
                raise service.FoodsInputError("Pick a food or scan a barcode.")
    except BaseException:
        queue.discard()
        raise
    await queue.flush()
    await recipe_follow.after_food_write(
        found.actor, household_id, [str(food_id), added.product_id, left]
    )
    return added


@router.delete(
    "/foods/{food_id}/products/{product_id}",
    operation_id="foods_delete_product",
    summary="Take a product off a plain food's list; it stays as its own food",
    status_code=204,
    responses=problem_responses(
        *_ERRORS, Code.not_found, Code.invalid_input, Code.last_product_numbers
    ),
)
async def delete_product(
    food_id: UUID,
    product_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> None:
    household_id = _household(found)
    async with run(found.actor) as tx:
        await service.remove_product(
            FoodsStore(tx), household_id, str(food_id), str(product_id)
        )
    await recipe_follow.after_food_write(
        found.actor, household_id, [str(food_id), str(product_id)]
    )


def _purchase_of(
    given: set[str], store_id: str | None, amount: UsualAmountIn | None
) -> service.UsualPurchase | None:
    """The usual store and amount a write sends; ``None`` when it sends neither."""
    if "usual_store_id" not in given and "usual_amount" not in given:
        return None
    purchase = service.UsualPurchase()
    if "usual_store_id" in given:
        purchase.usual_store_id = store_id
    if "usual_amount" in given:
        purchase.usual_amount = None if amount is None else (amount.amount, amount.unit)
    return purchase


@router.post(
    "/scans",
    operation_id="foods_create_scan",
    summary="What a scanned barcode is: the household's product, or Open Food Facts'",
    responses=problem_responses(
        *_ERRORS, Code.invalid_input, Code.forbidden, Code.needs_macros
    ),
)
async def create_scan(
    body: ScanCreate,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> UsualScan:
    """A hit from Open Food Facts becomes a product row of its own; a miss and an
    outage both answer ``miss``."""
    service.require_food_edit_for_macros(found.user_id, found.role, body.macros)
    async with run(found.actor) as tx:
        scan = await service.resolve_scan(
            FoodsStore(tx), _household(found), body.barcode, body.macros
        )
    # A product Open Food Facts filled (its nutrition) moves the recipes that read it.
    await recipe_follow.after_food_write(
        found.actor, _household(found), [scan.product_id]
    )
    return UsualScan.model_validate(service.scan_out(scan))


@router.post(
    "/usuals",
    operation_id="foods_create_usual",
    summary="Add a usual: a scanned or found product under its plain food, or typed",
    status_code=201,
    responses=problem_responses(
        *_ERRORS,
        Code.invalid_input,
        Code.forbidden,
        Code.quick_logged_food,
        Code.needs_macros,
        Code.last_numbers,
    ),
)
async def create_usual(
    body: UsualAdd,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> UsualAdded:
    """A refusal is a 422 whose ``field`` names the sheet's input it is about."""
    household_id = _household(found)
    if body.from_product is not None:
        service.require_food_edit_for_macros(
            found.user_id, found.role, body.from_product.macros
        )
    left: str | None = None
    for attempt in (1, 2):
        queue = NotifyQueue(notifier_for(found.actor, household_id, found.user_id))
        try:
            async with run(found.actor) as tx:
                store = FoodsStore(tx)
                if body.from_product is not None:
                    entry = body.from_product
                    # The plain food the product is filed under now: making it
                    # another food's usual clears that food's usual link.
                    held = await service.get_food(
                        store, household_id, str(entry.product_id)
                    )
                    left = None if held is None else held.generic_food_id
                    food = await service.add_usual_from_product(
                        store,
                        household_id,
                        product_id=str(entry.product_id),
                        food_id=None if entry.food_id is None else str(entry.food_id),
                        new_food_name=entry.new_food_name,
                        new_food=entry.new_food,
                        purchase=_purchase_of(
                            entry.model_fields_set,
                            entry.usual_store_id,
                            entry.usual_amount,
                        ),
                        created_by=found.user_id,
                        notify=queue.notify,
                        macros=entry.macros,
                    )
                elif body.by_hand is not None:
                    typed = body.by_hand
                    food = await service.add_usual_by_hand(
                        store,
                        household_id,
                        service.ByHand(
                            name=typed.name,
                            basis=typed.basis,
                            serving_amount=typed.serving_amount,
                            serving_unit=typed.serving_unit,
                            calories=typed.calories,
                            protein_g=typed.protein_g,
                            carbs_g=typed.carbs_g,
                            fat_g=typed.fat_g,
                            barcode=typed.barcode,
                            purchase=_purchase_of(
                                typed.model_fields_set,
                                typed.usual_store_id,
                                typed.usual_amount,
                            ),
                            created_by=found.user_id,
                        ),
                        queue.notify,
                    )
                else:
                    raise service.FoodsInputError(
                        "Scan a barcode, pick a food or type one."
                    )
        except ApiError:
            queue.discard()
            raise
        except Exception:
            queue.discard()
            # Two submits of one new name at once: the second insert loses the name
            # key. The food exists now, so the retry reuses it (and checks its
            # macros) instead of failing the page.
            name = service.collapse_spaces(body.by_hand.name) if body.by_hand else ""
            if attempt == 2 or not name:
                raise
            async with run(found.actor) as tx:
                now = await service.find_plain_food_by_name(
                    FoodsStore(tx), household_id, "food", name
                )
            if now is None:
                raise
            continue
        await queue.flush()
        await recipe_follow.after_food_write(found.actor, household_id, [food.id, left])
        return UsualAdded(food_id=food.id)
    raise AssertionError("unreachable")


@router.delete(
    "/usuals/{food_id}",
    operation_id="foods_delete_usual",
    summary="Take a food off Usuals: its products, its stamp and its schedule",
    status_code=204,
    responses=problem_responses(
        *_ERRORS, Code.invalid_input, Code.last_product_numbers
    ),
)
async def delete_usual(
    food_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> None:
    household_id = _household(found)
    async with run(found.actor) as tx:
        await service.remove_usual(FoodsStore(tx), household_id, str(food_id))
    await recipe_follow.after_food_write(found.actor, household_id, [str(food_id)])


@router.get(
    "/usuals",
    operation_id="foods_list_usuals",
    summary="Every usual with its products, and which are due to restock",
    responses=problem_responses(*_ERRORS),
)
async def list_usuals(
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> UsualList:
    household_id = _household(found)
    config = await household.config_wire(found.actor, household_id)
    async with run(found.actor) as tx:
        store = FoodsStore(tx)
        listed = await service.list_foods(store, household_id)
        stock = [
            service.StockRow(
                str(r["kind"]), r["food_id"], float(r["amount"]), str(r["unit"])
            )
            for r in await kitchen.fridge_stock_rows(tx, household_id)
        ]
        stores = {
            str(s["id"]): str(s["name"])
            for s in await kitchen.store_rows(tx, household_id)
        }
        lines = [
            service.ListLine(r["food_id"], bool(r["checked"]))
            for r in await kitchen.grocery_line_food_rows(tx, household_id)
        ]
        dismissed = dismissed_key_set(await list_for_household(tx, household_id))
    weekday = int(config["restock_weekday"])
    today = profile.today_in_tz(str(config["effective_timezone"]))
    return UsualList(
        today=today,
        is_restock_day=service.is_restock_day_on(today, weekday),
        usuals=service.usuals_list(
            listed, stock, stores, lines, dismissed, today, weekday
        ),
    )


# ---- the web's product page, barcode pages, Possible duplicates and Saved bulk


@router.get(
    "/foods/{food_id}/product-page",
    operation_id="foods_get_product_page",
    summary="One live food as its product page shows it, with its score section",
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def get_product_page(
    food_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> ProductPageOut:
    household_id = _household(found)
    async with run(found.actor) as tx:
        store = FoodsStore(tx)
        food = await service.get_food(store, household_id, str(food_id))
        if food is None or food.archived_at:
            raise ApiError(Code.not_found)
        barcodes = await store.list_barcodes(household_id, food.id)
        plain = (
            await service.get_food(store, household_id, food.generic_food_id)
            if food.generic_food_id
            else None
        )
        settings = await service.resolved_score_settings(
            tx, household_id, found.user_id
        )
        shows_ai = await profile.shows_ai(tx, found.user_id)
        shown, shown_plain = await service.scored_product_rows(
            tx,
            household_id,
            food,
            service.food_row(plain, shows_ai=shows_ai)
            if plain is not None and not plain.archived_at
            else None,
            settings.weights,
            shows_ai=shows_ai,
        )
    score = await service.product_page_score(
        found.actor,
        household_id,
        food,
        found.user_id,
        settings,
        await _shows_alcohol(found),
    )
    return ProductPageOut(
        food=shown,
        plain=shown_plain,
        barcodes=barcodes,
        score=None if score is None else ProductPageScore.model_validate(score),
    )


@router.post(
    "/barcode-opens",
    operation_id="foods_open_barcode",
    summary="Open a scanned barcode: the household's food, made from Open Food Facts",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def open_barcode(
    body: BarcodeOpen,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> BarcodeOpened:
    """A barcode that is not 8 to 14 digits is a 422 with ``field: barcode``. An
    unknown product and a failed lookup are answers, not errors."""
    opened = await service.open_barcode(found.actor, _household(found), body.barcode)
    return BarcodeOpened(
        outcome=opened.outcome,
        barcode=opened.barcode,
        food_id=opened.food_id,
        error=opened.error,
    )


@router.post(
    "/barcode-foods",
    operation_id="foods_create_barcode_food",
    summary="File an unknown barcode under a food named by hand (made when new)",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def create_barcode_food(
    body: BarcodeFoodAdd,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> BarcodeFoodAdded:
    """The food the barcode already names wins over the name."""
    async with run(found.actor) as tx:
        food_id, barcode = await service.add_barcode_food(
            FoodsStore(tx), _household(found), body.barcode, body.name
        )
    return BarcodeFoodAdded(food_id=food_id, barcode=barcode)


@router.post(
    "/barcode-resolutions",
    operation_id="foods_resolve_barcode",
    summary="The household's food for a barcode, made from Open Food Facts when new",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def resolve_barcode(
    body: BarcodeResolve,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> BarcodeResolved:
    """``findOrCreateFoodByBarcode`` for the log sheet: a known barcode's food
    (its Open Food Facts quality filled once), else the food the product makes.
    A code that is no barcode, or a product nobody knows, is a 422 in the words
    the sheet shows."""
    household_id = _household(found)
    async with run(found.actor) as tx:
        normalized = food_source.normalize_barcode(body.barcode)
        if normalized:
            await advisory_xact_lock(
                tx, service.barcode_lock_key(household_id, normalized)
            )
        food = await service.find_or_create_food_by_barcode(
            FoodsStore(tx), household_id, body.barcode
        )
    # A food Open Food Facts filled (its nutrition) moves the recipes that read it.
    await recipe_follow.after_food_write(found.actor, household_id, [food.id])
    return BarcodeResolved(food_id=food.id)


@router.get(
    "/possible-duplicates",
    operation_id="foods_list_possible_duplicates",
    summary="The catalog's possible duplicates nobody kept separate, and use counts",
    responses=problem_responses(*_ERRORS),
)
async def list_possible_duplicates(
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> PossibleDuplicates:
    household_id = _household(found)
    async with run(found.actor) as tx:
        dismissed = dismissed_key_set(await list_for_household(tx, household_id))
        pairs, refs = await service.duplicate_pairs(
            FoodsStore(tx), household_id, dismissed
        )
        shows_ai = await profile.shows_ai(tx, found.user_id)
    return PossibleDuplicates(
        pairs=[
            DuplicatePairOut(
                subject=service.food_row(p.subject, shows_ai=shows_ai),
                related=service.food_row(p.related, shows_ai=shows_ai),
                rule=p.rule,
            )
            for p in pairs
        ],
        ref_counts=refs,
    )


@router.post(
    "/pair-merges",
    operation_id="foods_create_pair_merge",
    summary="Merge a possible-duplicate pair, keeping the picked value of each field",
    responses=problem_responses(*_ERRORS, Code.invalid_input, Code.quick_logged_food),
)
async def create_pair_merge(
    body: FoodPairMergeCreate,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FoodOut:
    household_id = _household(found)
    async with run(found.actor) as tx:
        store = FoodsStore(tx)
        saved = await service.merge_food_pair(
            store, household_id, str(body.keep_id), str(body.drop_id), body.picks
        )
        payload = await service.food_payload_of(store, household_id, saved)
    await recipe_follow.after_food_write(
        found.actor,
        household_id,
        [str(body.keep_id), str(body.drop_id)],
        refresh_fallbacks=True,
    )
    payload = await service.payload_after_follow_up(found.actor, household_id, payload)
    return FoodOut.model_validate(payload)


@router.post(
    "/saved-archives",
    operation_id="foods_create_saved_archive",
    summary="Delete several saved foods at once (each is archived), all or nothing",
    responses=problem_responses(
        *_ERRORS, Code.invalid_input, Code.last_product_numbers, Code.last_numbers
    ),
)
async def create_saved_archive(
    body: SavedBulkArchive,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> BulkDone:
    """A repeat (every food already archived) is ``already``; a batch where some
    foods are gone and others are not is refused whole. With ``recipe_ids`` the
    recipes are deleted in the same transaction (only the creator's or, with
    ``recipe.delete_any``, anyone's)."""
    if body.recipe_ids is not None:
        household_id = _household(found)
        status, count, touched = await recipes_service.delete_saved_items(
            found.actor,
            household_id,
            body.food_ids,
            body.recipe_ids,
            found.user_id,
            can(found.user_id, found.role, "recipe.delete_any").ok,
            notifier_for(found.actor, household_id, found.user_id),
        )
        await recipe_follow.after_food_write(found.actor, household_id, touched)
        return BulkDone(status=status, count=count)
    household_id = _household(found)
    async with run(found.actor) as tx:
        status, count, touched = await service.archive_saved_foods(
            FoodsStore(tx), household_id, body.food_ids
        )
    await recipe_follow.after_food_write(found.actor, household_id, touched)
    return BulkDone(status=status, count=count)
