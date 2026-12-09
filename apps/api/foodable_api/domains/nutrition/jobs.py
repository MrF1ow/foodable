"""The nutrition domain's background job: the export sweep (``startExportCleanup``
in ``domain/export.ts``).

Archives past their 60-minute link are deleted, as the system, so no archive
outlives its link by more than one interval, across restarts and for people who
never export again. Every ten minutes, the first ten minutes after boot (TS's
``setInterval`` has no first run). Idempotent: an archive deleted once is gone.
"""

import logging
from datetime import timedelta

from foodable_api.core.db import error_message
from foodable_api.core.jobs import Job
from foodable_api.domains.nutrition import service

logger = logging.getLogger("foodable.export")

SWEEP_EVERY = timedelta(minutes=10)


async def sweep() -> None:
    try:
        await service.sweep_expired_archives()
    except Exception as err:
        logger.error("[export] sweep failed: %s", error_message(err))
        raise


EXPORT_SWEEP_JOB = Job(
    "export-sweep", every=SWEEP_EVERY, first_after=SWEEP_EVERY, run=sweep
)
