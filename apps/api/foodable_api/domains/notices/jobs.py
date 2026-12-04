"""The notices domain's background job: the notification sweep
(``startNotificationSweep`` in ``db/notifications.ts``).

Event rows dismissed over 30 days ago and condition rows that cleared over 30 days
ago are deleted, as the system (the sweep reads and deletes across households). A
minute after boot, then hourly. Idempotent: a row deleted once is gone.
"""

import logging
from datetime import timedelta

from foodable_api.core.actor import SystemActor
from foodable_api.core.db import error_message
from foodable_api.core.jobs import Job
from foodable_api.domains.notices import service

logger = logging.getLogger("foodable.notices")

SWEEP_EVERY = timedelta(hours=1)
SWEEP_FIRST = timedelta(seconds=60)


async def sweep() -> int:
    try:
        removed = await service.sweep_notifications(SystemActor())
    except Exception as err:
        logger.error("[notifications] sweep failed: %s", error_message(err))
        raise
    if removed > 0:
        logger.info("[notifications] swept %s", removed)
    return removed


NOTIFICATION_SWEEP_JOB = Job(
    "notification-sweep", every=SWEEP_EVERY, first_after=SWEEP_FIRST, run=sweep
)
