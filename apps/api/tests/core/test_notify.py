"""core/notify.py: event notifications, as ``db/notify.ts`` and ``fanOutEvent``.

The pure fan-out cases are ``domain/notifications.test.ts``'s ``fanOutEvent`` and
``kindEnabled`` tests; the household writes are ``db/notify.test.ts``'s, against real
Postgres instead of the memory store.
"""

import logging
from datetime import UTC, datetime

import pytest

from foodable_api.core.actor import UserActor
from foodable_api.core.notify import (
    Member,
    NotificationEvent,
    NotifyQueue,
    Pref,
    fan_out_event,
    kind_enabled,
    notifier_for,
    notify_household,
)
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    seed_household,
)

NOW = datetime(2026, 11, 30, 12, 0, 0, 123456, tzinfo=UTC)
MEMBERS = [
    Member(OWNER_ID, "owner"),
    Member(ADMIN_ID, "admin"),
    Member(MEMBER_ID, "member"),
]
EVENT = NotificationEvent(
    kind="recipe_changes",
    subject_kind="recipe",
    subject_id="r1",
    payload={"name": "Beef chili", "actorName": "Sarah"},
)
REMOVED = NotificationEvent(
    kind="recipe_changes", subject_kind="recipe", payload={"recipeName": "Beef chili"}
)


def on(user_id: str, kind: str = "recipe_changes", enabled: bool = True) -> Pref:
    return Pref(user_id, kind, enabled)


def test_one_household_row_per_member_sharing_one_event_key_and_the_actor() -> None:
    rows = fan_out_event(
        household_id=HOUSEHOLD_ID,
        event=EVENT,
        actor_user_id=OWNER_ID,
        members=MEMBERS,
        prefs=[on(ADMIN_ID), on(MEMBER_ID)],
        now=NOW,
    )
    assert sorted(r["recipient_user_id"] for r in rows) == sorted([ADMIN_ID, MEMBER_ID])
    keys = {r["notice_key"] for r in rows}
    assert len(keys) == 1
    assert next(iter(keys)).startswith("event:")
    for row in rows:
        assert row["kind"] == "recipe_changes"
        assert row["bucket"] == "household"
        assert row["source"] == "event"
        assert row["actor_user_id"] == OWNER_ID
        assert (row["subject_kind"], row["subject_id"]) == ("recipe", "r1")
        assert row["payload"] == {"name": "Beef chili", "actorName": "Sarah"}
        # Date.prototype.toISOString: milliseconds and Z.
        assert row["created_at"] == "2026-11-30T12:00:00.123Z"
        assert row["read_at"] is None
        assert row["dismissed_at"] is None
        assert row["resolved_at"] is None


def test_the_actor_is_excluded_even_with_the_kind_on() -> None:
    rows = fan_out_event(
        household_id=HOUSEHOLD_ID,
        event=EVENT,
        actor_user_id=MEMBER_ID,
        members=MEMBERS,
        prefs=[on(MEMBER_ID), on(ADMIN_ID), on(OWNER_ID)],
        now=NOW,
    )
    assert MEMBER_ID not in [r["recipient_user_id"] for r in rows]
    assert len(rows) == 2


def test_a_member_with_the_kind_off_is_excluded_and_an_event_kind_defaults_off() -> (
    None
):
    rows = fan_out_event(
        household_id=HOUSEHOLD_ID,
        event=EVENT,
        actor_user_id=OWNER_ID,
        members=MEMBERS,
        prefs=[on(ADMIN_ID), on(MEMBER_ID, enabled=False)],
        now=NOW,
    )
    assert [r["recipient_user_id"] for r in rows] == [ADMIN_ID]
    none = fan_out_event(
        household_id=HOUSEHOLD_ID,
        event=EVENT,
        actor_user_id=OWNER_ID,
        members=MEMBERS,
        prefs=[],
        now=NOW,
    )
    assert none == []


def test_a_condition_kind_is_not_an_event() -> None:
    with pytest.raises(ValueError, match="condition"):
        fan_out_event(
            household_id=HOUSEHOLD_ID,
            event=NotificationEvent(kind="food_expiring"),
            actor_user_id=None,
            members=MEMBERS,
            prefs=[],
            now=NOW,
        )


def test_a_given_event_id_is_the_key() -> None:
    rows = fan_out_event(
        household_id=HOUSEHOLD_ID,
        event=NotificationEvent(kind="new_usuals", event_id="abc"),
        actor_user_id=None,
        members=MEMBERS[:1],
        prefs=[on(OWNER_ID, "new_usuals")],
        now=NOW,
    )
    assert [r["notice_key"] for r in rows] == ["event:abc"]


def test_kind_enabled_is_the_registry_default_unless_the_person_has_a_row() -> None:
    assert kind_enabled([], "food_expiring") is True
    assert kind_enabled([], "recipe_changes") is False
    assert (
        kind_enabled([on(MEMBER_ID, "food_expiring", False)], "food_expiring") is False
    )
    assert (
        kind_enabled([on(MEMBER_ID, "recipe_changes", True)], "recipe_changes") is True
    )


def test_allergens_is_always_on_whatever_a_stored_row_says() -> None:
    assert kind_enabled([on(MEMBER_ID, "allergens", False)], "allergens") is True


# --- against Postgres ------------------------------------------------------------------

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)


def turn_on(real: RealDb, *users: str, kind: str = "recipe_changes") -> None:
    for user in users:
        real.execute(
            "insert into public.notification_prefs (household_id, user_id, kind, enabled) "
            "values (%s, %s, %s, true)",
            (HOUSEHOLD_ID, user, kind),
        )


def stored(real: RealDb) -> list[tuple[object, ...]]:
    return real.rows(
        "select recipient_user_id::text, actor_user_id::text, kind, source, subject_kind, "
        "payload, notice_key from public.notifications order by recipient_user_id"
    )


async def test_writes_one_row_per_member_with_the_kind_on_never_the_actor(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    turn_on(real_db, OWNER_ID, MEMBER_ID)
    rows = await notify_household(OWNER, HOUSEHOLD_ID, REMOVED, OWNER_ID)
    assert [r["recipient_user_id"] for r in rows] == [MEMBER_ID]
    [row] = stored(real_db)
    assert row[:6] == (
        MEMBER_ID,
        OWNER_ID,
        "recipe_changes",
        "event",
        "recipe",
        {"recipeName": "Beef chili"},
    )


async def test_a_kind_off_by_default_reaches_nobody_who_has_not_turned_it_on(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    assert await notify_household(OWNER, HOUSEHOLD_ID, REMOVED, OWNER_ID) == []
    assert stored(real_db) == []


async def test_one_event_shares_one_event_uuid_key_across_its_rows(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    turn_on(real_db, ADMIN_ID, MEMBER_ID)
    await notify_household(OWNER, HOUSEHOLD_ID, REMOVED, OWNER_ID)
    keys = [row[6] for row in stored(real_db)]
    assert len(keys) == 2
    assert keys[0] == keys[1]
    assert str(keys[0]).startswith("event:")
    assert len(str(keys[0])) == len("event:") + 36


async def test_a_null_actor_reaches_every_member_with_the_kind_on(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    turn_on(real_db, OWNER_ID, MEMBER_ID)
    rows = await notify_household(OWNER, HOUSEHOLD_ID, REMOVED, None)
    assert sorted(r["recipient_user_id"] for r in rows) == sorted([OWNER_ID, MEMBER_ID])


async def test_the_same_event_twice_writes_its_rows_once(real_db: RealDb) -> None:
    seed_household(real_db)
    turn_on(real_db, MEMBER_ID)
    event = NotificationEvent(
        kind="recipe_changes", event_id="11111111-2222-4333-8444-555555555555"
    )
    assert len(await notify_household(OWNER, HOUSEHOLD_ID, event, OWNER_ID)) == 1
    assert await notify_household(OWNER, HOUSEHOLD_ID, event, OWNER_ID) == []
    assert len(stored(real_db)) == 1


async def test_the_notifier_is_bound_to_a_household_and_the_person_who_acted(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    turn_on(real_db, MEMBER_ID)
    await notifier_for(OWNER, HOUSEHOLD_ID, OWNER_ID)(REMOVED)
    assert [row[1] for row in stored(real_db)] == [OWNER_ID]


async def test_a_notifier_failure_is_logged_and_never_raised(
    real_db: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    seed_household(real_db)
    with caplog.at_level(logging.ERROR, logger="foodable.notify"):
        # A condition kind cannot be sent as an event: the fan-out raises.
        await notifier_for(OWNER, HOUSEHOLD_ID, OWNER_ID)(
            NotificationEvent(kind="food_expiring")
        )
    assert "food_expiring event failed" in caplog.text
    assert "is a condition" in caplog.text


# --- the queue -------------------------------------------------------------------------


def named(name: str) -> NotificationEvent:
    return NotificationEvent(kind="recipe_changes", payload={"recipeName": name})


async def test_the_queue_holds_events_until_flush_then_delivers_them_in_order() -> None:
    seen: list[str] = []

    async def deliver(event: NotificationEvent) -> None:
        seen.append(str(event.payload["recipeName"]))

    queue = NotifyQueue(deliver)
    await queue.notify(named("One"))
    await queue.notify(named("Two"))
    assert seen == []
    assert len(queue.held) == 2
    await queue.flush()
    assert seen == ["One", "Two"]


async def test_a_second_flush_delivers_nothing_again() -> None:
    seen: list[NotificationEvent] = []

    async def deliver(event: NotificationEvent) -> None:
        seen.append(event)

    queue = NotifyQueue(deliver)
    await queue.notify(REMOVED)
    await queue.flush()
    await queue.flush()
    assert len(seen) == 1


async def test_discard_drops_what_is_held() -> None:
    seen: list[NotificationEvent] = []

    async def deliver(event: NotificationEvent) -> None:
        seen.append(event)

    queue = NotifyQueue(deliver)
    await queue.notify(REMOVED)
    queue.discard()
    await queue.flush()
    assert seen == []


async def test_a_delivery_that_raises_does_not_stop_the_rest_or_the_flush(
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen: list[str] = []

    async def deliver(event: NotificationEvent) -> None:
        if event.payload["recipeName"] == "Bad":
            raise RuntimeError("boom")
        seen.append(str(event.payload["recipeName"]))

    queue = NotifyQueue(deliver)
    await queue.notify(named("Bad"))
    await queue.notify(named("Good"))
    with caplog.at_level(logging.ERROR, logger="foodable.notify"):
        await queue.flush()
    assert seen == ["Good"]
    assert "boom" in caplog.text
