"""The recipes domain's background jobs: the draft sweep (``sweepExpiredDrafts`` and
``startDraftSweep`` in ``domain/recipe-import.ts``) and the fetch-memory sweep
(``startFetchMemorySweep``).

An imported recipe is a draft until a person saves it, and it goes 7 days after the
import. Once shortly after boot, then daily, every household's expired drafts are
deleted, each in its own transaction through the delete a person's discard uses (the
align lock shared, the row, its dismissals), which leaves alone a draft saved since it
was listed. Silent: nobody is told. A draft that cannot be deleted is logged and left
for the next run. Idempotent per draft, as ``core.jobs`` asks.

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
from foodable_api.domains.recipes import repository as repo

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
