"""The recipes domain's background jobs: the draft sweep (``sweepExpiredDrafts`` and
``startDraftSweep`` in ``domain/recipe-import.ts``) and the fetch-memory sweep
(``startFetchMemorySweep``).

An imported recipe is a draft until a person saves it, and it goes 7 days after the
import. Once shortly after boot, then daily, every household's expired drafts are
deleted, each in its own transaction through the delete a person's discard uses (the
align lock shared, the row, its dismissals), which leaves alone a draft saved since it
was listed. Silent: nobody is told. A draft that cannot be deleted is logged and left
for the next run. Idempotent per draft, as ``core.jobs`` asks.

The stored-fallback re-snapshot makes the meals planned before the backfill that
stores fallbacks (``20261223090000_backfill_product_model.sql``) read what their
recipes make now. The backfill is SQL and tells nobody, and the refreshes after it
find each pick already stored, so no event follows it. Once a couple of minutes after
boot, then daily, every household's recipes that read a plain food holding a stored
fallback are re-snapshot through ``resnapshot_for_foods``, as the system, each recipe
in its own transaction under its lock. That path leaves meals dated before their
owner's today (in the owner's own zone, else the household's clock), a meal item
whose totals a person typed and a hand edit of a meal's total alone, and writes only
the figures that differ, so a run when nothing moved writes nothing; a household with
nothing stored is one query. A recipe that cannot be re-snapshot is logged and left
for the next run.

It is a job of its own, and the Open Food Facts sync's pass cannot stand in for it:
that pass returns before any refresh when a download fails or waits for its retry,
and it never looks at a food whose pick is a bought product, which is the pick the
backfill stores.

The same pass gives the food items of those plain foods on meals dated today or later
the numbers their food reads now (``nutrition.resnapshot_food_items``), the way a food
write does. A run that writes anything logs one warning line with the number of meal
items and recipes it changed, and one with the number of food items, and no names; a
run that writes nothing logs nothing. The first
run after the backfill is expected to write. A later run that writes points to a
write that changed what a recipe makes and did not re-snapshot its meals: it hides
nothing, so look for that write.

The fetch-memory sweep deletes the expired host refusals and 404 dead links, 500 rows
a statement, in one transaction, on the same schedule. Reads already ignore expired
rows, so it only keeps the tables small; a 410 is remembered for good.
"""

import logging
from datetime import timedelta

from foodable_api.core import clock
from foodable_api.core.actor import HouseholdActor, SystemActor
from foodable_api.core.db import run
from foodable_api.core.jobs import Job
from foodable_api.core.js_date import iso_string
from foodable_api.domains.nutrition import service as nutrition
from foodable_api.domains.recipes import repository as repo
from foodable_api.domains.recipes import service

logger = logging.getLogger("foodable.recipes")

DRAFT_SWEEP_EVERY = timedelta(days=1)
DRAFT_SWEEP_FIRST = timedelta(seconds=60)


async def sweep_expired_drafts() -> int:
    """How many drafts went."""
    async with run(SystemActor()) as tx:
        households = await repo.household_ids(tx)
    now = iso_string(clock.now_ms())
    deleted = 0
    for household_id in households:
        actor = HouseholdActor(household_id)
        async with run(actor) as tx:
            expired = await repo.list_expired_drafts(tx, household_id, now)
        for row in expired:
            recipe_id = str(row["id"])
            try:
                async with run(actor) as tx:
                    if await repo.delete_recipe(
                        tx, household_id, recipe_id, draft_only=True
                    ):
                        deleted += 1
            except Exception as err:
                logger.info("[draft-sweep] recipe %s: %s", recipe_id, err)
    return deleted


DRAFT_SWEEP_JOB = Job(
    "recipe-draft-sweep",
    every=DRAFT_SWEEP_EVERY,
    first_after=DRAFT_SWEEP_FIRST,
    run=sweep_expired_drafts,
)


FETCH_MEMORY_SWEEP_BATCH = 500


async def sweep_fetch_memory() -> int:
    """How many expired refusals and dead links went."""
    async with run(SystemActor()) as tx:
        return await repo.sweep_fetch_memory(
            tx, iso_string(clock.now_ms()), FETCH_MEMORY_SWEEP_BATCH
        )


FETCH_MEMORY_SWEEP_JOB = Job(
    "recipe-fetch-memory-sweep",
    every=DRAFT_SWEEP_EVERY,
    first_after=DRAFT_SWEEP_FIRST,
    run=sweep_fetch_memory,
)


RESNAPSHOT_EVERY = timedelta(days=1)
RESNAPSHOT_FIRST = timedelta(minutes=2)


async def resnapshot_stored_fallbacks() -> int:
    """How many plain foods holding a stored fallback it re-snapshot the recipes of.
    Writes one warning line, counts only, when it changed any meal item."""
    async with run(SystemActor()) as tx:
        households = await repo.household_ids(tx)
    named = 0
    counts: dict[str, int] = {}
    foods_moved = 0
    for household_id in households:
        try:
            async with run(SystemActor()) as tx:
                food_ids = await repo.plain_foods_with_stored_fallback(tx, household_id)
            if food_ids:
                await service.resnapshot_for_foods(
                    SystemActor(), household_id, food_ids, counts
                )
                foods_moved += await nutrition.resnapshot_food_items(
                    SystemActor(), household_id, food_ids
                )
            named += len(food_ids)
        except Exception:
            logger.exception("[fallback-resnapshot] household %s", household_id)
    items = 0
    for n in counts.values():
        items += n
    if items:
        logger.warning(
            "[fallback-resnapshot] changed %d meal items in %d recipes",
            items,
            sum(1 for n in counts.values() if n),
        )
    if foods_moved:
        logger.warning("[fallback-resnapshot] changed %d food items", foods_moved)
    return named


FALLBACK_RESNAPSHOT_JOB = Job(
    "recipe-fallback-resnapshot",
    every=RESNAPSHOT_EVERY,
    first_after=RESNAPSHOT_FIRST,
    run=resnapshot_stored_fallbacks,
)
