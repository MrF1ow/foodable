"""The settings service: ``notification_prefs`` rows read back across the two servers."""

from pathlib import Path

import pytest

from foodable_api.core.actor import UserActor
from foodable_api.domains.settings import service
from tests.core.conftest import (
    HOUSEHOLD_ID,
    OWNER_ID,
    RealDb,
    seed_household,
)
from tests.support.ts_server import run_ts, user_actor

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
PATH = "/api/v1/settings/notification-settings"


@pytest.fixture
def seeded(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    return real_db


# ---- across the two servers


async def test_a_choice_the_api_saves_reads_back_through_the_typescript_adapter(
    seeded: RealDb, tmp_path: Path
) -> None:
    await service.set_setting(
        OWNER, HOUSEHOLD_ID, (OWNER_ID, "owner"), "new_usuals", True
    )
    got = run_ts(
        seeded.owner_url,
        seeded.app_url,
        tmp_path,
        """
const { liveNotificationsStore } = await import(src + "/db/notifications.ts");
return await liveNotificationsStore().listPrefs(input.householdId, input.userId);
""",
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        userId=OWNER_ID,
    )
    assert [(p["userId"], p["kind"], p["enabled"]) for p in got] == [
        (OWNER_ID, "new_usuals", True)
    ]


async def test_a_choice_the_typescript_server_saves_reads_back_through_the_api(
    seeded: RealDb, tmp_path: Path
) -> None:
    run_ts(
        seeded.owner_url,
        seeded.app_url,
        tmp_path,
        """
const { liveNotificationSyncDeps } = await import(src + "/db/notifications.ts");
const { setPref } = await import(src + "/domain/notifications.ts");
await setPref(liveNotificationSyncDeps(), {
    householdId: input.householdId,
    actor: { userId: input.userId, role: "owner" },
    userId: input.userId,
    kind: "weigh_in_due",
    enabled: false,
    now: new Date(),
});
""",
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        userId=OWNER_ID,
    )
    settings = await service.settings_for(OWNER, HOUSEHOLD_ID, OWNER_ID)
    assert {s.kind: s.enabled for s in settings}["weigh_in_due"] is False
    assert service.setting_text(
        next(s for s in settings if s.kind == "weigh_in_due")
    ) == ("Weigh-in due is off.")
