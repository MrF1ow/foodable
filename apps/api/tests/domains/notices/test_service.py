"""The notices domain against real Postgres and against TypeScript: the sync a
read runs, the notifications sweep, who may do what to a row, and the rows each
server writes reading back the same in the other (twin-database tests).

Milk in the fridge that expires in two days is a ``fridge.expiring`` condition: one
``food_expiring`` row for each member it reaches.
"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from foodable_api.core import dismissals, js_date
from foodable_api.core.actor import SystemActor, UserActor
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.clock import PARITY_NOW_ENV
from foodable_api.core.db import run
from foodable_api.core.dismissals import Dismissal, key_string
from foodable_api.core.errors import ApiError
from foodable_api.core.notify import Member, NotificationEvent, Pref, fan_out_event
from foodable_api.domains.kitchen import service as kitchen_service
from foodable_api.domains.kitchen.service import Item, Movement
from foodable_api.domains.notices import jobs, service
from foodable_api.domains.notices import repository as repo
from foodable_api.domains.notices.service import (
    Condition,
    NotificationActionError,
    NotificationRow,
    Person,
)
from foodable_api.domains.nutrition import service as nutrition
from foodable_api.domains.recipes import service as recipes
from foodable_api.domains.settings import service as settings
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OTHER_HOUSEHOLD_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    served,
)
from tests.domains.kitchen.conftest import EGGS, FLOUR, FRIDGE, MILK, ts

NOW = "2026-11-30T12:00:00.000Z"
INBOX = "/api/v1/notices/notifications"
FROZEN = """
process.env.BUN_ENV = "test";
process.env.FOODABLE_PARITY_NOW = input.now;
"""


@pytest.fixture
def expiring(kitchen: RealDb, monkeypatch: pytest.MonkeyPatch) -> RealDb:
    monkeypatch.setenv(PARITY_NOW_ENV, NOW)
    kitchen.execute(
        "insert into public.fridge_items (id, household_id, location_id, kind, "
        "display_name, amount, unit, food_id, expires_on) values "
        "('00000000-0000-4000-8000-0c0000000001', %s, %s, 'food', 'Milk', 500, 'ml', "
        "%s, '2026-12-02')",
        (HOUSEHOLD_ID, FRIDGE, MILK),
    )
    return kitchen


async def call(
    real: RealDb, user_id: str | None, method: str, path: str, body: Any = None
) -> Any:
    async with served(auth_app(real), real) as client:
        if user_id is not None:
            client.cookies.set("nm_session", await create_session(user_id, None, None))
        return await client.request(method, path, json=body)


def stored(real: RealDb) -> list[tuple[Any, ...]]:
    return real.rows(
        "select recipient_user_id::text, kind, source, notice_key, read_at, "
        "snoozed_until, snoozed_by::text, dismissed_at, dismissed_by::text, "
        "resolved_at from public.notifications order by recipient_user_id, notice_key"
    )


def row_id(real: RealDb, user_id: str) -> str:
    return str(
        real.scalar(
            "select id::text from public.notifications where recipient_user_id = %s",
            (user_id,),
        )
    )


TS_SYNC = (
    FROZEN
    + """
const { syncHouseholdNotifications, liveNotificationSyncDeps } = await import(
    src + "/db/notifications.ts"
);
await syncHouseholdNotifications(liveNotificationSyncDeps(), input.householdId);
return null;
"""
)


async def test_reading_the_inbox_syncs_the_conditions_as_typescript_does(
    expiring: RealDb, tmp_path: Path
) -> None:
    assert stored(expiring) == []
    res = await call(expiring, MEMBER_ID, "GET", INBOX)
    assert res.status_code == 200
    inbox = res.json()
    assert inbox["unread"] == 1
    (row,) = [*inbox["today"], *inbox["earlier"]]
    assert row["kind"] == "food_expiring"
    by_api = stored(expiring)
    assert {r[0] for r in by_api} == {OWNER_ID, ADMIN_ID, MEMBER_ID}
    expiring.execute("delete from public.notifications")
    ts(expiring, tmp_path, TS_SYNC, now=NOW)
    assert stored(expiring) == by_api


async def test_the_sweep_deletes_conditions_cleared_over_30_days_ago(
    expiring: RealDb,
) -> None:
    await call(expiring, MEMBER_ID, "GET", INBOX)
    owner, admin = row_id(expiring, OWNER_ID), row_id(expiring, ADMIN_ID)
    expiring.execute(
        "update public.notifications set resolved_at = %s::timestamptz - "
        "interval '31 days' where id = %s",
        (NOW, owner),
    )
    expiring.execute(
        "update public.notifications set resolved_at = %s::timestamptz - "
        "interval '29 days' where id = %s",
        (NOW, admin),
    )
    assert await jobs.sweep() == 1
    left = {r[0] for r in stored(expiring)}
    assert left == {ADMIN_ID, MEMBER_ID}
    assert await service.sweep_notifications(SystemActor()) == 0


async def test_who_may_read_and_act_on_a_row(expiring: RealDb) -> None:
    """A person acts on their own rows only; the owner and admins may dismiss or
    snooze a condition for everyone, a member only for themselves; no one outside
    the household reaches a row of it."""
    await call(expiring, MEMBER_ID, "GET", INBOX)
    owners = row_id(expiring, OWNER_ID)
    members = row_id(expiring, MEMBER_ID)
    assert (await call(expiring, None, "GET", INBOX)).status_code == 401
    assert (await call(expiring, LONER_ID, "GET", INBOX)).status_code == 403
    stranger = await call(expiring, OTHER_OWNER_ID, "GET", INBOX)
    assert stranger.status_code == 200
    assert stranger.json()["unread"] == 0
    for user_id in (OTHER_OWNER_ID, ADMIN_ID):
        res = await call(
            expiring,
            user_id,
            "POST",
            f"{INBOX}/{members}/dismiss",
            {"scope": "me"},
        )
        assert res.status_code in (403, 404), user_id
    everyone = await call(
        expiring, MEMBER_ID, "POST", f"{INBOX}/{members}/dismiss", {"scope": "everyone"}
    )
    assert everyone.status_code == 403
    read_other = await call(
        expiring, MEMBER_ID, "POST", f"{INBOX}/read", {"notification_ids": [owners]}
    )
    assert read_other.status_code == 403
    assert all(r[7] is None for r in stored(expiring))
    done = await call(
        expiring,
        ADMIN_ID,
        "POST",
        f"{INBOX}/{row_id(expiring, ADMIN_ID)}/dismiss",
        {"scope": "everyone"},
    )
    assert done.status_code == 200
    assert (await call(expiring, MEMBER_ID, "GET", INBOX)).json()["unread"] == 0


TS_READ = """
const { liveNotificationsStore } = await import(src + "/db/notifications.ts");
const { liveNoticeDismissalsStore } = await import(src + "/db/notice-dismissals.ts");
const rows = await liveNotificationsStore().listForRecipient(
    input.householdId, input.userId,
);
const prefs = await liveNotificationsStore().listPrefs(input.householdId, input.userId);
const dismissals = await liveNoticeDismissalsStore().listForHousehold(input.householdId);
const iso = (v) => (v == null ? null : new Date(v).toISOString());
return {
    rows: rows.map((r) => ({
        id: r.id, kind: r.kind, readAt: iso(r.readAt), snoozedUntil: iso(r.snoozedUntil),
        snoozedBy: r.snoozedBy, dismissedAt: iso(r.dismissedAt),
        dismissedBy: r.dismissedBy,
    })),
    prefs: prefs.map((p) => ({ kind: p.kind, enabled: p.enabled })),
    dismissals: dismissals.map((d) => ({ code: d.code, subjectId: d.subjectId })),
};
"""


async def api_view(user_id: str) -> dict[str, Any]:
    """The same read through the api's own adapters."""
    async with run(UserActor(user_id, HOUSEHOLD_ID)) as tx:
        rows = [
            service.row_from_db(r)
            for r in await repo.list_for_recipient(tx, HOUSEHOLD_ID, user_id)
        ]
        prefs = await settings.prefs_of(tx, HOUSEHOLD_ID, user_id)
        marks = await dismissals.list_for_household(tx, HOUSEHOLD_ID)
    return {
        "rows": [
            {
                "id": r.id,
                "kind": r.kind,
                "readAt": r.read_at,
                "snoozedUntil": r.snoozed_until,
                "snoozedBy": r.snoozed_by,
                "dismissedAt": r.dismissed_at,
                "dismissedBy": r.dismissed_by,
            }
            for r in rows
        ],
        "prefs": [{"kind": p.kind, "enabled": p.enabled} for p in prefs],
        "dismissals": [{"code": d.code, "subjectId": d.subject_id} for d in marks],
    }


async def test_what_the_api_writes_typescript_reads_back(
    expiring: RealDb, tmp_path: Path
) -> None:
    """A read mark, a snooze, a personal dismissal, a dismissal for everyone and a
    pref the api writes read back in TS as the api stored them."""
    await call(expiring, MEMBER_ID, "GET", INBOX)
    member, admin = row_id(expiring, MEMBER_ID), row_id(expiring, ADMIN_ID)
    assert (
        await call(
            expiring, MEMBER_ID, "POST", f"{INBOX}/read", {"notification_ids": [member]}
        )
    ).status_code == 200
    assert (
        await call(
            expiring, MEMBER_ID, "POST", f"{INBOX}/{member}/snooze", {"until": "week"}
        )
    ).status_code == 200
    assert (
        await call(
            expiring,
            ADMIN_ID,
            "POST",
            f"{INBOX}/{admin}/dismiss",
            {"scope": "everyone"},
        )
    ).status_code == 200
    assert (
        await call(
            expiring,
            MEMBER_ID,
            "PUT",
            "/api/v1/settings/notification-settings/running_low",
            {"enabled": False},
        )
    ).status_code == 200
    for user_id in (MEMBER_ID, ADMIN_ID):
        assert ts(expiring, tmp_path, TS_READ, user_id) == await api_view(user_id)
    view = await api_view(MEMBER_ID)
    assert view["prefs"] == [{"kind": "running_low", "enabled": False}]
    assert [d["code"] for d in view["dismissals"]] == ["fridge.expiring"]
    row = next(r for r in view["rows"] if r["id"] == member)
    assert row["readAt"] == NOW
    assert row["snoozedBy"] == MEMBER_ID
    # A dismissible condition dismissed for everyone is a household dismissal,
    # not a mark on each row.
    assert row["dismissedBy"] is None


TS_WRITE = (
    FROZEN
    + """
const { dismiss, snooze, markRead, setPref } = await import(
    src + "/domain/notifications.ts"
);
const { liveNotificationsStore } = await import(src + "/db/notifications.ts");
const { liveNoticeDismissalsStore } = await import(src + "/db/notice-dismissals.ts");
const deps = { store: liveNotificationsStore(), dismissals: liveNoticeDismissalsStore() };
const now = new Date(input.now);
const member = { userId: input.member, role: "member" };
await markRead(deps, { householdId: input.householdId, actor: member,
    ids: [input.memberRow], now });
await snooze(deps, { householdId: input.householdId, actor: member,
    id: input.memberRow, until: new Date(input.until), now });
await setPref(deps, { householdId: input.householdId, actor: member,
    userId: input.member, kind: "weigh_in_due", enabled: false, now });
await dismiss(deps, { householdId: input.householdId,
    actor: { userId: input.owner, role: "owner" }, id: input.ownerRow,
    scope: "everyone", now });
return null;
"""
)


async def test_what_typescript_writes_the_api_reads_back(
    expiring: RealDb, tmp_path: Path
) -> None:
    await call(expiring, MEMBER_ID, "GET", INBOX)
    member, owner = row_id(expiring, MEMBER_ID), row_id(expiring, OWNER_ID)
    until = "2026-12-07T05:00:00.000Z"
    ts(
        expiring,
        tmp_path,
        TS_WRITE,
        OWNER_ID,
        now=NOW,
        member=MEMBER_ID,
        owner=OWNER_ID,
        memberRow=member,
        ownerRow=owner,
        until=until,
    )
    view = await api_view(MEMBER_ID)
    assert view == ts(expiring, tmp_path, TS_READ, MEMBER_ID)
    row = next(r for r in view["rows"] if r["id"] == member)
    assert (row["readAt"], row["snoozedUntil"], row["snoozedBy"]) == (
        NOW,
        until,
        MEMBER_ID,
    )
    assert view["prefs"] == [{"kind": "weigh_in_due", "enabled": False}]
    assert [d["code"] for d in view["dismissals"]] == ["fridge.expiring"]
    # Dismissed for everyone: the api's inbox shows the member nothing.
    assert (await call(expiring, MEMBER_ID, "GET", INBOX)).json()["unread"] == 0
    weigh_in = await call(
        expiring, MEMBER_ID, "GET", "/api/v1/settings/notification-settings"
    )
    assert {s["kind"]: s["enabled"] for s in weigh_in.json()["settings"]}[
        "weigh_in_due"
    ] is False


# ---------------------------------------------------------------------------
# The household digest's own rules
#
# The household digest's own rules (``domain/household-digest.ts``), on rows built
# here: the week a ``week_of`` names, what counts as ran out, and how a day grades.
# The whole digest is held to the recordings by the parity goldens.

CARTON = "00000000-0000-4000-8000-0000000000c7"
WEEK = service.Week(start="2026-11-24", end="2026-11-30", today="2026-11-30")


def _item(amount: float, unit: str = "ml") -> Item:
    return Item(
        id=CARTON,
        household_id="h",
        location_id="l",
        kind="food",
        display_name="Milk",
        amount=amount,
        unit=unit,
        food_id=MILK,
    )


def _move(
    movement_id: str, delta: float, at: str, reason: str = "eat", unit: str = "ml"
) -> Movement:
    return Movement(
        id=movement_id,
        household_id="h",
        food_id=MILK,
        fridge_item_id=CARTON,
        delta=delta,
        unit=unit,
        reason=reason,
        grocery_line_id=None,
        recipe_id=None,
        meal_id=None,
        actor_user_id=None,
        created_at=at,
    )


def test_week_of_is_the_last_day_of_seven() -> None:
    week = service.parse_week_end(" 2026-03-01 ", "UTC")
    assert (week.start, week.end) == ("2026-02-23", "2026-03-01")


def test_a_week_of_in_the_future_is_the_week_ending_today(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The digest never reads days that have not happened."""
    monkeypatch.setenv(PARITY_NOW_ENV, "2026-12-12T15:00:00.000Z")
    week = service.parse_week_end("2027-03-01", "UTC")
    assert (week.start, week.end, week.today) == (
        "2026-12-06",
        "2026-12-12",
        "2026-12-12",
    )
    kept = service.parse_week_end("2026-12-12", "UTC")
    assert (kept.start, kept.end) == ("2026-12-06", "2026-12-12")


@pytest.mark.parametrize(
    ("week_of", "message"),
    [
        ("last-ish", "week_of must be YYYY-MM-DD."),
        ("2026-1-05", "week_of must be YYYY-MM-DD."),
        # Digits JS's \d does not read (full-width).
        ("\uff12\uff10\uff12\uff16-01-05", "week_of must be YYYY-MM-DD."),
        ("2026-02-30", "week_of must be a real calendar date."),
    ],
)
def test_a_week_of_that_is_not_a_date_is_refused(week_of: str, message: str) -> None:
    with pytest.raises(ApiError) as refused:
        service.parse_week_end(week_of, "UTC")
    assert str(refused.value) == message


def test_a_use_that_took_stock_to_zero_ran_it_out_despite_float_residue() -> None:
    """0.9 + 0.2 - 1.1 is not 0 in floats; stock is stored rounded, so it reads as 0."""
    moves = [
        _move("m2", -1.1, "2026-11-29T10:00:00.000Z", unit="l"),
        _move("m1", 0.2, "2026-11-28T10:00:00.000Z", reason="purchase", unit="l"),
    ]
    got = service.ran_out_in_window(
        moves, [_item(0.9 - 1.1 + 0.2, "l")], {}, WEEK, "UTC"
    )
    assert [(r["movement_id"], r["display_name"]) for r in got] == [("m2", MILK)]


def test_stock_left_in_another_unit_is_not_ran_out() -> None:
    moves = [_move("m1", -500, "2026-11-29T10:00:00.000Z")]
    assert service.ran_out_in_window(moves, [_item(2, "l")], {}, WEEK, "UTC") == []


def test_a_use_outside_the_week_in_its_timezone_is_left_out() -> None:
    # 03:00 UTC on the 24th is still the 23rd in New York.
    moves = [_move("m1", -500, "2026-11-24T03:00:00.000Z")]
    assert service.ran_out_in_window(moves, [], {}, WEEK, "America/New_York") == []
    assert len(service.ran_out_in_window(moves, [], {}, WEEK, "UTC")) == 1


@pytest.mark.parametrize(
    ("calories", "goal", "grade"),
    [
        (1800, 2000, "on_target"),
        (2200, 2000, "on_target"),
        (1799, 2000, "under"),
        (2201, 2000, "over"),
        (500, None, "no_goal"),
        (500, 0, "no_goal"),
    ],
)
def test_a_day_grades_against_its_own_goal_within_ten_percent(
    calories: float, goal: float | None, grade: str
) -> None:
    assert service.grade_calories_for_day(calories, goal) == grade


async def test_the_inbox_offers_dismiss_for_everyone_by_role_alone(
    expiring: RealDb,
) -> None:
    """TS's inbox page passes ``can(viewer, "notification.dismiss_everyone")``: the
    owner and admins see the control, a member does not, whatever the agent switches
    say (off by default here)."""
    seen: dict[str, set[bool]] = {}
    for user_id in (OWNER_ID, ADMIN_ID, MEMBER_ID):
        inbox = (await call(expiring, user_id, "GET", INBOX)).json()
        rows = inbox["today"] + inbox["earlier"] + inbox["snoozed"]
        assert rows, user_id
        seen[user_id] = {r["can_dismiss_for_everyone"] for r in rows}
    assert seen == {OWNER_ID: {True}, ADMIN_ID: {True}, MEMBER_ID: {False}}


async def test_an_id_with_a_trailing_newline_is_no_such_notification(
    expiring: RealDb,
) -> None:
    """JS's ``$`` does not match before a final newline: TS finds no row and answers
    not found, never an internal error."""
    await call(expiring, MEMBER_ID, "GET", INBOX)
    bad = row_id(expiring, MEMBER_ID) + "\n"
    in_path = bad.replace("\n", "%0A")
    answers = [
        await call(
            expiring, MEMBER_ID, "POST", f"{INBOX}/{in_path}/dismiss", {"scope": "me"}
        ),
        await call(
            expiring,
            MEMBER_ID,
            "POST",
            f"{INBOX}/{in_path}/snooze",
            {"until": "tomorrow"},
        ),
        await call(
            expiring, MEMBER_ID, "POST", f"{INBOX}/read", {"notification_ids": [bad]}
        ),
    ]
    assert [(a.status_code, a.json().get("detail")) for a in answers] == [
        (404, "No such notification.")
    ] * 3
    assert all(r[4] is None and r[7] is None for r in stored(expiring))


async def test_the_inbox_splits_today_from_earlier_in_the_household_s_timezone(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At 03:00Z on the 21st it is still the 20th in Los Angeles: a row from 20:00Z
    on the 20th is from today there (it would be yesterday in UTC)."""
    monkeypatch.setenv(PARITY_NOW_ENV, "2026-11-21T03:00:00.000Z")
    kitchen.execute(
        "update public.households set household_preferences = "
        "coalesce(household_preferences, '{}'::jsonb) || "
        """'{"timezone": "America/Los_Angeles"}'::jsonb where id = %s""",
        (HOUSEHOLD_ID,),
    )
    kitchen.execute(
        "insert into public.notification_prefs (household_id, user_id, kind, enabled) "
        "values (%s, %s, 'recipe_changes', true)",
        (HOUSEHOLD_ID, MEMBER_ID),
    )
    kitchen.execute(
        "insert into public.notifications (household_id, recipient_user_id, kind, "
        "bucket, source, notice_key, payload, created_at) values (%s, %s, "
        "'recipe_changes', 'household', 'event', 'event:evening', "
        """'{"name": "Chili"}'::jsonb, '2026-11-20T20:00:00Z')""",
        (HOUSEHOLD_ID, MEMBER_ID),
    )
    inbox = (await call(kitchen, MEMBER_ID, "GET", INBOX)).json()
    assert [r["kind"] for r in inbox["today"]] == ["recipe_changes"]
    assert [r["kind"] for r in inbox["earlier"]] == []


# ----------------------------------------------------------------------------
# The notification rules as pure functions: when a snooze ends, what a sync writes,
# what one person's inbox shows, and which rows the sweep deletes.
#
# Ported from d3bb0311's ``domain/notifications.test.ts`` (``resolveSnoozeUntil``,
# ``resolveSnoozeUntil at``, ``syncConditions``, ``inboxFor``, ``a row back from its
# snooze``, ``sweepable``, ``row mappers``): the expected values are that file's.
# ----------------------------------------------------------------------------


HOUSEHOLD = "00000000-0000-4000-8000-00000000aa01"
OLIVE = "00000000-0000-4000-8000-000000000001"
ADAM = "00000000-0000-4000-8000-000000000002"
MIA = "00000000-0000-4000-8000-000000000003"
MEMBERS = [OLIVE, ADAM, MIA]
NOON = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
NOON_ISO = "2026-11-21T12:00:00.000Z"
DAY = timedelta(days=1)


@pytest.mark.parametrize(
    (
        "kind",
        "bucket",
        "source",
        "enabled",
        "dismissed_by",
        "read_at",
        "snooze",
        "expected",
    ),
    [
        ("food_expiring", "household", "condition", None, None, None, None, True),
        ("food_expiring", "household", "condition", False, None, None, None, False),
        ("recipe_changes", "household", "event", None, None, None, None, False),
        ("recipe_changes", "household", "event", True, MEMBER_ID, None, None, True),
        ("food_expiring", "household", "condition", None, MEMBER_ID, None, None, False),
        ("weigh_in_due", "personal", "condition", True, MEMBER_ID, None, None, True),
        ("weigh_in_due", "personal", "condition", True, OWNER_ID, None, None, False),
        ("allergens", "household", "condition", False, OWNER_ID, None, None, True),
        ("food_expiring", "household", "condition", None, None, NOON_ISO, None, False),
        (
            "food_expiring",
            "household",
            "condition",
            None,
            None,
            None,
            "12:01:00",
            False,
        ),
        (
            "food_expiring",
            "household",
            "condition",
            None,
            None,
            "11:59:00",
            "12:00:00.000999",
            True,
        ),
        (
            "food_expiring",
            "household",
            "condition",
            None,
            None,
            "12:00:00",
            "12:00:00.000999",
            False,
        ),
    ],
)
async def test_unread_exists_matches_the_inbox(
    kitchen: RealDb,
    kind: str,
    bucket: str,
    source: str,
    enabled: bool | None,
    dismissed_by: str | None,
    read_at: str | None,
    snooze: str | None,
    expected: bool,
) -> None:
    actor = UserActor(OWNER_ID, HOUSEHOLD_ID)
    assert not await service.has_unread(actor, HOUSEHOLD_ID, OWNER_ID, NOON)
    if enabled is not None:
        kitchen.execute(
            "insert into public.notification_prefs "
            "(household_id, user_id, kind, enabled) values (%s, %s, %s, %s)",
            (HOUSEHOLD_ID, OWNER_ID, kind, enabled),
        )
    if dismissed_by is not None:
        kitchen.execute(
            "insert into public.notice_dismissals "
            "(household_id, code, subject_kind, subject_id, dismissed_by) "
            "values (%s, 'fridge.expiring', 'food', %s, %s)",
            (HOUSEHOLD_ID, MILK, dismissed_by),
        )
    if read_at is not None and "T" not in read_at:
        read_at = f"2026-11-21T{read_at}Z"
    kitchen.execute(
        "insert into public.notifications "
        "(household_id, recipient_user_id, kind, bucket, source, notice_key, "
        "created_at, read_at, snoozed_until) values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            HOUSEHOLD_ID,
            OWNER_ID,
            kind,
            bucket,
            source,
            f"fridge.expiring|food|{MILK}|",
            NOON_ISO,
            read_at,
            None if snooze is None else f"2026-11-21T{snooze}Z",
        ),
    )
    inbox = await service.load_inbox(
        actor, HOUSEHOLD_ID, OWNER_ID, now=NOON, timezone="UTC"
    )
    assert bool(inbox.unread) is expected
    assert await service.has_unread(actor, HOUSEHOLD_ID, OWNER_ID, NOON) is expected


@pytest.mark.parametrize("column", ["dismissed_at", "resolved_at"])
async def test_a_dismissed_or_resolved_row_is_not_unread(
    kitchen: RealDb, column: str
) -> None:
    actor = UserActor(OWNER_ID, HOUSEHOLD_ID)
    notification_id = kitchen.scalar(
        "insert into public.notifications (household_id, recipient_user_id, kind, "
        "bucket, source, notice_key) values "
        "(%s, %s, 'food_expiring', 'household', 'condition', %s) returning id",
        (HOUSEHOLD_ID, OWNER_ID, f"fridge.expiring|food|{MILK}|"),
    )
    assert await service.has_unread(actor, HOUSEHOLD_ID, OWNER_ID, NOON) is True
    kitchen.execute(
        "update public.notifications set dismissed_at = %s where id = %s"
        if column == "dismissed_at"
        else "update public.notifications set resolved_at = %s where id = %s",
        (NOON, notification_id),
    )
    assert await service.has_unread(actor, HOUSEHOLD_ID, OWNER_ID, NOON) is False


def _ids() -> Any:
    n = 0

    def new_id() -> str:
        nonlocal n
        n += 1
        return f"n{n}"

    return new_id


def notice(
    code: str,
    subject_id: str,
    subject_kind: str = "fridge_item",
    params: dict[str, Any] | None = None,
) -> Condition:
    return Condition(code, subject_kind, subject_id, dict(params or {}))


def expiring_notice(subject_id: str) -> Condition:
    return notice("fridge.expiring", subject_id)


def allergen_notice(subject_id: str) -> Condition:
    return notice("grocery.allergen", subject_id, "grocery_line")


def weigh_in_notice(user_id: str, last_on: str = "2026-11-10") -> Condition:
    return notice(
        "nutrition.weigh_in_due", user_id, "member", {"dismissScope": last_on}
    )


def notice_key_of(c: Condition) -> str:
    return key_string(service.dismissal_key(c))


_next_row = 0


def open_row(notice_key: str, **over: Any) -> NotificationRow:
    global _next_row
    _next_row += 1
    fields: dict[str, Any] = {
        "id": f"r{_next_row}",
        "household_id": HOUSEHOLD,
        "recipient_user_id": MIA,
        "kind": "food_expiring",
        "bucket": "household",
        "source": "condition",
        "notice_key": notice_key,
        "subject_kind": None,
        "subject_id": None,
        "actor_user_id": None,
        "payload": {},
        "created_at": "2026-11-20T08:00:00.000Z",
        "read_at": None,
        "snoozed_until": None,
        "snoozed_by": None,
        "dismissed_at": None,
        "dismissed_by": None,
        "resolved_at": None,
    }
    fields.update(over)
    return NotificationRow(**fields)


def as_row(inserted: dict[str, Any]) -> NotificationRow:
    return NotificationRow(**inserted)


def plan(
    conditions: list[Condition],
    rows: list[NotificationRow] | None = None,
    members: list[str] | None = None,
    now: datetime = NOON,
) -> service.SyncPlan:
    return service.sync_plan(
        household_id=HOUSEHOLD,
        conditions=conditions,
        rows=rows or [],
        members=MEMBERS if members is None else members,
        now=now,
        new_id=_ids(),
    )


def dismissal(c: Condition, by: str | None) -> Dismissal:
    k = service.dismissal_key(c)
    return Dismissal(
        "d1",
        HOUSEHOLD,
        k.code,
        k.subject_kind,
        k.subject_id,
        k.related_key,
        by,
        NOON_ISO,
    )


def view(
    rows: list[NotificationRow],
    *,
    prefs: list[Pref] | None = None,
    now: datetime = NOON,
    timezone: str = "UTC",
    dismissals: list[Dismissal] | None = None,
    bucket: str = "all",
) -> service.Inbox:
    return service.inbox_for(
        rows=rows,
        prefs=prefs or [],
        now=now,
        household_dismissals=dismissals or [],
        timezone=timezone,
        bucket=bucket,
    )


def shown(inbox: service.Inbox) -> list[NotificationRow]:
    return [*inbox.today, *inbox.earlier]


def snooze_iso(choice: str | None, tz: str, now: datetime = NOON) -> str:
    return js_date.iso_string(service.resolve_snooze_until(choice, now, tz))


def refused(choice: str | None, tz: str = "UTC", now: datetime = NOON) -> str:
    with pytest.raises(NotificationActionError) as error:
        service.resolve_snooze_until(choice, now, tz)
    return error.value.action_code


# ---------------------------------------------------------------------------
# resolveSnoozeUntil


def test_tomorrow_is_9_00_local_in_the_household_zone() -> None:
    # 07:00 on the 21st in New York (UTC-5): tomorrow 09:00 EST = 14:00Z.
    assert snooze_iso("tomorrow", "America/New_York") == "2026-11-22T14:00:00.000Z"
    assert snooze_iso("tomorrow", "UTC") == "2026-11-22T09:00:00.000Z"
    # 03:00Z on the 21st is still the 20th in Los Angeles: tomorrow is the 21st.
    early = datetime(2026, 11, 21, 3, 0, tzinfo=UTC)
    assert (
        snooze_iso("tomorrow", "America/Los_Angeles", early)
        == "2026-11-21T17:00:00.000Z"
    )


@pytest.mark.parametrize("choice", ["next-month", "", None, "Tomorrow", "WEEK"])
def test_a_choice_that_is_not_tomorrow_week_or_a_time_is_invalid(
    choice: str | None,
) -> None:
    assert refused(choice) == "invalid"


def test_an_exact_time_more_than_a_year_away_is_invalid_one_inside_the_year_is_fine() -> (
    None
):
    assert refused("2027-11-21T12:00:01Z") == "invalid"
    assert snooze_iso("2027-11-21T12:00:00Z", "UTC") == "2027-11-21T12:00:00.000Z"


def test_week_is_seven_days_on_and_an_exact_time_must_be_a_future_instant() -> None:
    assert snooze_iso("week", "UTC") == "2026-11-28T12:00:00.000Z"
    assert snooze_iso("2026-12-01T08:30:00.000Z", "UTC") == "2026-12-01T08:30:00.000Z"
    assert refused("2026-11-20T00:00:00.000Z") == "invalid"
    assert refused("soon") == "invalid"


# ---------------------------------------------------------------------------
# resolveSnoozeUntil at


def test_an_offset_less_local_time_is_read_in_the_household_zone() -> None:
    assert (
        snooze_iso("2026-12-01T08:30", "America/New_York") == "2026-12-01T13:30:00.000Z"
    )
    assert snooze_iso("2026-12-01T08:30:15", "Europe/Kyiv") == (
        "2026-12-01T06:30:15.000Z"
    )


def test_a_daylight_saving_day_resolves_with_the_offset_in_force_at_that_wall_time() -> (
    None
):
    before = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)
    # New York leaves daylight time on 2026-11-01: 09:00 the day before is UTC-4,
    # 09:00 that day is UTC-5.
    ny = "America/New_York"
    assert snooze_iso("2026-10-31T09:00", ny, before) == "2026-10-31T13:00:00.000Z"
    assert snooze_iso("2026-11-01T09:00", ny, before) == "2026-11-01T14:00:00.000Z"
    # Kyiv leaves daylight time on 2026-10-25: UTC+3 before, UTC+2 on.
    kyiv = "Europe/Kyiv"
    assert snooze_iso("2026-10-24T12:00", kyiv, before) == "2026-10-24T09:00:00.000Z"
    assert snooze_iso("2026-10-25T12:00", kyiv, before) == "2026-10-25T10:00:00.000Z"
    # "tomorrow" on the eve of the change is 09:00 at the new offset.
    eve = datetime(2026, 10, 31, 16, 0, tzinfo=UTC)
    assert snooze_iso("tomorrow", ny, eve) == "2026-11-01T14:00:00.000Z"


def test_a_full_iso_timestamp_with_an_offset_is_the_instant_it_names() -> None:
    assert (
        snooze_iso("2026-12-01T08:30:00+02:00", "America/New_York")
        == "2026-12-01T06:30:00.000Z"
    )
    assert (
        snooze_iso("2026-12-01T08:30:00.000Z", "Europe/Kyiv")
        == "2026-12-01T08:30:00.000Z"
    )


@pytest.mark.parametrize(
    "at",
    [
        "2026-12-01",
        "2027",
        "soon",
        "",
        "2026-12-01 08:30",
        "2026-02-30T08:30",
        "2026-12-01T25:00",
    ],
)
def test_a_date_alone_a_bare_year_a_non_date_and_a_date_that_does_not_exist_are_invalid(
    at: str,
) -> None:
    assert refused(at, "America/New_York") == "invalid"


def test_a_local_time_already_past_in_the_household_zone_is_refused() -> None:
    # 2026-11-21T12:00Z is 07:00 in New York.
    assert refused("2026-11-21T06:00", "America/New_York") == "invalid"
    assert (
        snooze_iso("2026-11-21T08:00", "America/New_York") == "2026-11-21T13:00:00.000Z"
    )


def test_the_year_cap_follows_the_calendar_year_from_now() -> None:
    """``setUTCFullYear(+1)``: a year from 2028-02-29 is 2029-03-01, not 2029-02-28."""
    leap = datetime(2028, 2, 29, 12, 0, tzinfo=UTC)
    assert snooze_iso("2029-03-01T12:00:00Z", "UTC", leap) == "2029-03-01T12:00:00.000Z"
    assert refused("2029-03-01T12:00:01Z", "UTC", leap) == "invalid"


# ---------------------------------------------------------------------------
# syncConditions


def test_inserts_one_row_per_member_for_a_household_condition_keyed_by_its_dismissal_key() -> (
    None
):
    n = expiring_notice("f1")
    got = plan([n])
    assert got.resolve == []
    assert sorted(r["recipient_user_id"] for r in got.insert) == sorted(MEMBERS)
    for row in got.insert:
        assert {k: row[k] for k in _SHAPE} == {
            "household_id": HOUSEHOLD,
            "kind": "food_expiring",
            "bucket": "household",
            "source": "condition",
            "notice_key": notice_key_of(n),
            "subject_kind": "fridge_item",
            "subject_id": "f1",
            "created_at": NOON_ISO,
            "read_at": None,
            "dismissed_at": None,
            "resolved_at": None,
        }
        assert row["payload"]["code"] == "fridge.expiring"


_SHAPE = (
    "household_id",
    "kind",
    "bucket",
    "source",
    "notice_key",
    "subject_kind",
    "subject_id",
    "created_at",
    "read_at",
    "dismissed_at",
    "resolved_at",
)


def test_two_notices_with_the_same_key_give_each_member_one_row() -> None:
    got = plan([expiring_notice("f1"), expiring_notice("f1")])
    assert len(got.insert) == len(MEMBERS)
    assert len({r["recipient_user_id"] for r in got.insert}) == len(MEMBERS)


def test_a_personal_condition_goes_only_to_the_member_it_names() -> None:
    got = plan([weigh_in_notice(MIA)])
    assert [r["recipient_user_id"] for r in got.insert] == [MIA]
    assert (got.insert[0]["kind"], got.insert[0]["bucket"]) == (
        "weigh_in_due",
        "personal",
    )


def test_a_personal_condition_naming_someone_outside_the_household_inserts_nothing() -> (
    None
):
    assert plan([weigh_in_notice("00000000-0000-4000-8000-0000000000ff")]).insert == []


def test_notices_that_are_not_notifications_insert_nothing() -> None:
    got = plan(
        [
            notice("recipe.no_food", "r1", "recipe"),
            notice("grocery.restocked", "g1", "grocery_line"),
            notice("plan.missing_ingredient", "r1", "recipe"),
        ]
    )
    assert got.insert == []


def test_a_second_sync_with_the_same_notices_inserts_and_resolves_nothing() -> None:
    conditions = [expiring_notice("f1"), weigh_in_notice(MIA)]
    first = plan(conditions)
    second = plan(conditions, [as_row(r) for r in first.insert])
    assert (second.insert, second.resolve, second.update) == ([], [], [])


def test_a_condition_that_is_gone_resolves_its_open_rows_and_leaves_event_rows() -> (
    None
):
    key = notice_key_of(expiring_notice("f1"))
    keep = open_row("event:abc", source="event", kind="recipe_changes")
    rows = [
        open_row(key, recipient_user_id=OLIVE),
        open_row(key, recipient_user_id=MIA),
        keep,
    ]
    got = plan([], rows)
    assert got.insert == []
    assert sorted(got.resolve) == sorted([rows[0].id, rows[1].id])


def test_a_resolved_row_is_not_reopened_a_condition_that_comes_back_starts_fresh() -> (
    None
):
    n = expiring_notice("f1")
    resolved = open_row(
        notice_key_of(n), recipient_user_id=MIA, resolved_at="2026-11-19T00:00:00.000Z"
    )
    got = plan([n], [resolved], [MIA])
    assert got.resolve == []
    assert len(got.insert) == 1
    assert got.insert[0]["id"] != resolved.id


def test_a_member_who_joins_later_gets_rows_for_the_conditions_already_open() -> None:
    n = expiring_notice("f1")
    rows = [
        open_row(notice_key_of(n), recipient_user_id=OLIVE),
        open_row(notice_key_of(n), recipient_user_id=ADAM),
    ]
    assert [r["recipient_user_id"] for r in plan([n], rows).insert] == [MIA]


def test_a_new_row_under_a_household_dismissal_starts_undismissed_and_is_hidden() -> (
    None
):
    n = expiring_notice("f1")
    old = dismissal(n, ADAM)
    got = plan([n, expiring_notice("f2")])
    assert len(got.insert) == 6
    assert all(
        r["dismissed_at"] is None and r["dismissed_by"] is None for r in got.insert
    )
    for member in MEMBERS:
        mine = [as_row(r) for r in got.insert if r["recipient_user_id"] == member]
        out = view(mine, dismissals=[old])
        assert [r.subject_id for r in shown(out)] == ["f2"]


def test_an_open_condition_s_payload_follows_the_live_notice_only_when_it_differs() -> (
    None
):
    first = plan(
        [notice("fridge.expiring", "f1", params={"daysLeft": 3, "names": ["a", "b"]})]
    )
    rows = [as_row(r) for r in first.insert]
    # The same params with the keys in another order (what jsonb hands back) are
    # not a change.
    same = plan(
        [notice("fridge.expiring", "f1", params={"names": ["a", "b"], "daysLeft": 3})],
        rows,
    )
    assert same.update == []
    changed = plan(
        [notice("fridge.expiring", "f1", params={"daysLeft": 1, "names": ["a", "b"]})],
        rows,
    )
    assert (changed.insert, changed.resolve) == ([], [])
    assert sorted(i for i, _ in changed.update) == sorted(r.id for r in rows)
    for _, payload in changed.update:
        assert payload == {
            "code": "fridge.expiring",
            "params": {"daysLeft": 1, "names": ["a", "b"]},
            "related": [],
        }


def test_an_event_row_keeps_its_frozen_payload_through_a_sync() -> None:
    event = open_row(
        "event:e1", source="event", kind="recipe_changes", payload={"name": "Chili"}
    )
    got = plan([], [event])
    assert (got.insert, got.resolve, got.update) == ([], [], [])


# ---------------------------------------------------------------------------
# inboxFor


def mine(notice_key: str, **over: Any) -> NotificationRow:
    return open_row(notice_key, recipient_user_id=MIA, **over)


def test_splits_today_from_earlier_newest_first_and_counts_unread() -> None:
    a = mine("a", created_at="2026-11-21T09:00:00.000Z")
    b = mine("b", created_at="2026-11-21T10:00:00.000Z")
    c = mine(
        "c", created_at="2026-11-20T10:00:00.000Z", read_at="2026-11-20T11:00:00.000Z"
    )
    out = view([a, c, b])
    assert [r.notice_key for r in out.today] == ["b", "a"]
    assert [r.notice_key for r in out.earlier] == ["c"]
    assert out.snoozed == []
    assert out.unread == 2


def test_today_is_the_local_day_in_the_given_timezone() -> None:
    row = mine("a", created_at="2026-11-21T03:00:00.000Z")
    assert len(view([row], timezone="UTC").today) == 1
    # 03:00Z is still the 20th in Los Angeles; now (12:00Z) is the 21st.
    la = view([row], timezone="America/Los_Angeles")
    assert la.today == []
    assert len(la.earlier) == 1
    # 23:00Z on the 20th is already the 21st in Kyiv.
    late = mine("b", created_at="2026-11-20T23:00:00.000Z")
    assert len(view([late], timezone="Europe/Kyiv").today) == 1
    assert view([late], timezone="UTC").today == []
    # At 03:00Z on the 21st it is still the 20th in Los Angeles: a row from 20:00Z
    # on the 20th is from today there, from yesterday in UTC.
    small_hours = datetime(2026, 11, 21, 3, 0, tzinfo=UTC)
    evening = mine("c", created_at="2026-11-20T20:00:00.000Z")
    la_night = view([evening], now=small_hours, timezone="America/Los_Angeles")
    assert ([r.id for r in la_night.today], la_night.earlier) == ([evening.id], [])
    utc_night = view([evening], now=small_hours, timezone="UTC")
    assert (utc_night.today, [r.id for r in utc_night.earlier]) == ([], [evening.id])


def test_a_snoozed_row_waits_in_snoozed_and_is_back_once_its_time_comes() -> None:
    row = mine("a", snoozed_until="2026-11-21T18:00:00.000Z")
    during = view([row])
    assert [r.id for r in during.snoozed] == [row.id]
    assert (during.today, during.earlier, during.unread) == ([], [], 0)
    # At the very instant the snooze ends, the row is back.
    after = view([row], now=datetime(2026, 11, 21, 18, 0, tzinfo=UTC))
    assert after.snoozed == []
    assert len(after.earlier) == 1
    assert after.unread == 1
    just_before = view([row], now=datetime(2026, 11, 21, 17, 59, 59, tzinfo=UTC))
    assert [r.id for r in just_before.snoozed] == [row.id]


def test_dismissed_resolved_and_kind_off_rows_are_not_shown() -> None:
    rows = [
        mine("dismissed", dismissed_at=NOON_ISO),
        mine("resolved", resolved_at=NOON_ISO),
        mine("off", kind="running_low"),
        mine("shown"),
    ]
    out = view(rows, prefs=[Pref(MIA, "running_low", False)])
    assert [r.notice_key for r in shown(out)] == ["shown"]
    assert out.unread == 1


def test_an_allergens_row_is_shown_even_if_a_preference_row_says_off() -> None:
    row = mine("a", kind="allergens")
    assert len(view([row], prefs=[Pref(MIA, "allergens", False)]).earlier) == 1


def test_bucket_filters_personal_from_household() -> None:
    rows = [mine("h"), mine("p", kind="weigh_in_due", bucket="personal")]
    assert [r.notice_key for r in view(rows, bucket="personal").earlier] == ["p"]
    assert [r.notice_key for r in view(rows, bucket="household").earlier] == ["h"]
    assert len(view(rows, bucket="all").earlier) == 2
    assert len(view(rows).earlier) == 2


def test_a_condition_dismissed_household_wide_is_hidden_before_its_row_says_so() -> (
    None
):
    n = expiring_notice("f1")
    row = mine(notice_key_of(n))
    other = mine(notice_key_of(expiring_notice("f2")))
    out = view([row, other], dismissals=[dismissal(n, ADAM)])
    assert [r.id for r in out.earlier] == [other.id]


def test_a_personal_row_honours_a_household_dismissal_only_when_its_person_made_it() -> (
    None
):
    n = weigh_in_notice(MIA)
    row = mine(notice_key_of(n), kind="weigh_in_due", bucket="personal")
    assert len(view([row], dismissals=[dismissal(n, ADAM)]).earlier) == 1
    assert len(view([row], dismissals=[dismissal(n, MIA)]).earlier) == 0


def test_an_allergens_row_ignores_a_household_dismissal() -> None:
    n = allergen_notice("g1")
    row = mine(notice_key_of(n), kind="allergens")
    assert len(view([row], dismissals=[dismissal(n, ADAM)]).earlier) == 1


def test_an_event_row_ignores_a_household_dismissal_of_its_key() -> None:
    row = mine("event:e1", source="event", kind="recipe_changes")
    stray = Dismissal("d1", HOUSEHOLD, "event:e1", "", "", "", ADAM, NOON_ISO)
    prefs = [Pref(MIA, "recipe_changes", True)]
    assert len(view([row], prefs=prefs, dismissals=[stray]).earlier) == 1


# ---------------------------------------------------------------------------
# a row back from its snooze (isNewNotification)

READ_AT = "2026-11-20T09:00:00.000Z"
SNOOZED_UNTIL = "2026-11-21T09:00:00.000Z"


def test_a_row_back_from_its_snooze_is_new_and_the_inbox_counts_it_unread() -> None:
    back = open_row("event:back", read_at=READ_AT, snoozed_until=SNOOZED_UNTIL)
    plain_read = open_row("event:read", read_at=READ_AT)
    assert service.is_new(back, NOON_ISO) is True
    assert service.is_new(plain_read, NOON_ISO) is False
    # Still waiting: not back yet, so not new.
    assert service.is_new(back, "2026-11-21T08:00:00.000Z") is False
    # Back at the very instant the snooze ends.
    assert service.is_new(back, SNOOZED_UNTIL) is True
    assert view([back, plain_read]).unread == 1


# ---------------------------------------------------------------------------
# sweepable


def ago(days: float) -> str:
    return js_date.iso_string((NOON - timedelta(days=days)).timestamp() * 1000)


def test_selects_events_dismissed_and_conditions_resolved_over_30_days_ago() -> None:
    old_event = open_row(
        "event:1", source="event", kind="recipe_changes", dismissed_at=ago(31)
    )
    fresh_event = open_row(
        "event:2", source="event", kind="recipe_changes", dismissed_at=ago(29)
    )
    unseen_event = open_row("event:3", source="event", kind="recipe_changes")
    old_resolved = open_row("k1", resolved_at=ago(31))
    fresh_resolved = open_row("k2", resolved_at=ago(29))
    rows = [old_event, fresh_event, unseen_event, old_resolved, fresh_resolved]
    assert sorted(r.id for r in service.sweepable(rows, NOON)) == sorted(
        [old_event.id, old_resolved.id]
    )


def test_the_sweep_line_is_thirty_days_to_the_millisecond() -> None:
    """Thirty days, not twenty-nine: a row cleared 29.5 days ago stays, one cleared
    30 days and a millisecond ago goes, and one cleared exactly 30 days ago stays
    (the cutoff is strict)."""
    edge = js_date.iso_string((NOON - 30 * DAY).timestamp() * 1000)
    past = js_date.iso_string((NOON - 30 * DAY).timestamp() * 1000 - 1)
    for source, column in (("event", "dismissed_at"), ("condition", "resolved_at")):
        kind = "recipe_changes" if source == "event" else "food_expiring"
        half = open_row("a", source=source, kind=kind, **{column: ago(29.5)})
        exact = open_row("b", source=source, kind=kind, **{column: edge})
        over = open_row("c", source=source, kind=kind, **{column: past})
        assert [r.id for r in service.sweepable([half, exact, over], NOON)] == [
            over.id
        ], source


def test_a_dismissed_condition_that_is_still_open_is_never_selected() -> None:
    still_true = open_row("k1", dismissed_at=ago(400))
    assert service.sweepable([still_true], NOON) == []


def test_a_dismissed_condition_is_selected_once_it_has_cleared_30_days_ago() -> None:
    cleared = open_row("k1", dismissed_at=ago(400), resolved_at=ago(40))
    just_cleared = open_row("k2", dismissed_at=ago(400), resolved_at=ago(2))
    assert service.sweepable([cleared, just_cleared], NOON) == [cleared]


# ---------------------------------------------------------------------------
# row mappers


def test_a_stored_row_maps_from_the_database_shape() -> None:
    db: dict[str, Any] = {
        "id": "00000000-0000-4000-8000-0000000000e1",
        "household_id": HOUSEHOLD,
        "recipient_user_id": MIA,
        "kind": "recipe_changes",
        "bucket": "household",
        "source": "event",
        "notice_key": "event:1",
        "subject_kind": "recipe",
        "subject_id": "r1",
        "actor_user_id": OLIVE,
        "payload": {"name": "Chili", "n": 2},
        # Postgres hands back datetimes for timestamptz; a string reads the same.
        "created_at": datetime(2026, 11, 20, 8, 0, tzinfo=UTC),
        "read_at": "2026-11-20T09:00:00.000Z",
        "snoozed_until": datetime(2026, 11, 22, 9, 0, 0, 123000, tzinfo=UTC),
        "snoozed_by": MIA,
        "dismissed_at": None,
        "dismissed_by": None,
        "resolved_at": None,
    }
    row = service.row_from_db(db)
    assert row == NotificationRow(
        id="00000000-0000-4000-8000-0000000000e1",
        household_id=HOUSEHOLD,
        recipient_user_id=MIA,
        kind="recipe_changes",
        bucket="household",
        source="event",
        notice_key="event:1",
        subject_kind="recipe",
        subject_id="r1",
        actor_user_id=OLIVE,
        payload={"name": "Chili", "n": 2},
        created_at="2026-11-20T08:00:00.000Z",
        read_at="2026-11-20T09:00:00.000Z",
        snoozed_until="2026-11-22T09:00:00.123Z",
        snoozed_by=MIA,
        dismissed_at=None,
        dismissed_by=None,
        resolved_at=None,
    )
    assert service.row_from_db({**db, "payload": None}).payload == {}


# ----------------------------------------------------------------------------
# What a person does to their notification rows, against real Postgres: dismiss
# (for me, for everyone), snooze, mark read, and the store's sweep and sync.
#
# Ported from d3bb0311's ``domain/notifications.test.ts`` (``dismiss and snooze``,
# ``markRead``, ``a row back from its snooze``, ``markRead of a resolved row``,
# ``markRead all``, ``sweepable``, ``listOpenConditions`` and the store half of
# ``syncConditions``). TS ran these on its memory store; here they run on the
# household of ``tests/core/conftest.py``: the owner (Olive in TS), an admin (Adam)
# and a member (Mia).
# ----------------------------------------------------------------------------


F1 = "00000000-0000-4000-8000-0f0000000001"
F2 = "00000000-0000-4000-8000-0f0000000002"
F3 = "00000000-0000-4000-8000-0f0000000003"
G1 = "00000000-0000-4000-8000-0f00000000a1"
MEMBER_IDS = (OWNER_ID, ADMIN_ID, MEMBER_ID)
OWNER = Person(OWNER_ID, "owner")
ADMIN = Person(ADMIN_ID, "admin")
MEMBER = Person(MEMBER_ID, "member")
BY_ROLE = {"member": MEMBER, "admin": ADMIN, "owner": OWNER}


def expiring_item(subject_id: str, **params: Any) -> Condition:
    return Condition("fridge.expiring", "fridge_item", subject_id, dict(params))


def expired(subject_id: str) -> Condition:
    return Condition("fridge.expired", "fridge_item", subject_id, {})


def allergen(subject_id: str) -> Condition:
    return Condition("grocery.allergen", "grocery_line", subject_id, {})


def running_low(subject_id: str) -> Condition:
    return Condition("grocery.running_low", "grocery_line", subject_id, {})


def weigh_in(user_id: str) -> Condition:
    return Condition(
        "nutrition.weigh_in_due", "member", user_id, {"dismissScope": "2026-11-10"}
    )


def iso(at: datetime) -> str:
    return js_date.iso_string(at.timestamp() * 1000)


def ms(at: datetime) -> float:
    return at.timestamp() * 1000


@pytest.fixture
def house(kitchen: RealDb) -> RealDb:
    return kitchen


async def sync(conditions: Sequence[Condition], at: datetime = NOON) -> Any:
    return await service.sync_household(
        SystemActor(), HOUSEHOLD_ID, now=at, conditions=conditions
    )


async def all_rows(household_id: str = HOUSEHOLD_ID) -> list[NotificationRow]:
    async with run(SystemActor()) as tx:
        found = await repo.list_for_household(tx, household_id)
    return [service.row_from_db(r) for r in found]


async def row_of(user_id: str, notice_key: str | None = None) -> NotificationRow:
    return next(
        r
        for r in await all_rows()
        if r.recipient_user_id == user_id
        and (notice_key is None or r.notice_key == notice_key)
    )


async def get(row_id: str) -> NotificationRow:
    return next(r for r in await all_rows() if r.id == row_id)


async def seeded(c: Condition) -> dict[str, str]:
    """The condition synced to every member it reaches: their row ids."""
    await sync([c])
    return {r.recipient_user_id: r.id for r in await all_rows()}


async def household_marks() -> list[dismissals.Dismissal]:
    async with run(SystemActor()) as tx:
        return list(await dismissals.list_for_household(tx, HOUSEHOLD_ID))


async def dismiss(
    person: Person, row_id: str, scope: str, now: datetime = NOON
) -> list[NotificationRow]:
    async with run(UserActor(person.user_id, HOUSEHOLD_ID)) as tx:
        return await service.dismiss(tx, HOUSEHOLD_ID, person, row_id, scope, now)


async def snooze(
    person: Person, row_id: str, until: datetime | float, now: datetime = NOON
) -> list[NotificationRow]:
    until_ms = ms(until) if isinstance(until, datetime) else float(until)
    async with run(UserActor(person.user_id, HOUSEHOLD_ID)) as tx:
        return await service.snooze(tx, HOUSEHOLD_ID, person, row_id, until_ms, now)


async def mark_read(
    person: Person, ids: Sequence[str] | str, now: datetime = NOON
) -> list[NotificationRow]:
    wanted: Any = "all" if ids == "all" else list(ids)
    return await service.mark_read(
        UserActor(person.user_id, HOUSEHOLD_ID), HOUSEHOLD_ID, person, wanted, now
    )


async def refusal(action: Any) -> str:
    with pytest.raises(NotificationActionError) as error:
        await action
    return error.value.action_code


def key_of(c: Condition) -> str:
    return dismissals.key_string(service.dismissal_key(c))


async def inbox(user_id: str, now: datetime = NOON) -> service.Inbox:
    return await service.load_inbox(
        UserActor(user_id, HOUSEHOLD_ID),
        HOUSEHOLD_ID,
        user_id,
        now=now,
        timezone="UTC",
    )


async def shown_subjects(user_id: str) -> list[str | None]:
    out = await inbox(user_id)
    return [r.subject_id for r in [*out.today, *out.earlier]]


def set_pref(real: RealDb, user_id: str, kind: str, enabled: bool) -> None:
    real.execute(
        "insert into public.notification_prefs (household_id, user_id, kind, enabled) "
        "values (%s, %s, %s, %s)",
        (HOUSEHOLD_ID, user_id, kind, enabled),
    )


# ---------------------------------------------------------------------------
# dismiss and snooze


@pytest.mark.parametrize("role", ["member", "admin", "owner"])
async def test_dismiss_for_me_works_on_a_household_and_a_personal_row_touching_only_theirs(
    house: RealDb, role: str
) -> None:
    person = BY_ROLE[role]
    ids = await seeded(expiring_item(F1))
    hit = await dismiss(person, ids[person.user_id], "me")
    assert [r.recipient_user_id for r in hit] == [person.user_id]
    assert len([r for r in await all_rows() if r.dismissed_at is not None]) == 1
    assert await household_marks() == []

    await sync([expiring_item(F1), weigh_in(person.user_id)])
    personal = await row_of(person.user_id, key_of(weigh_in(person.user_id)))
    own = await dismiss(person, personal.id, "me")
    assert own[0].dismissed_by == person.user_id


async def test_a_personal_row_can_be_dismissed_or_snoozed_only_by_its_person(
    house: RealDb,
) -> None:
    ids = await seeded(weigh_in(MEMBER_ID))
    for person in (OWNER, ADMIN):
        for scope in ("me", "everyone"):
            got = await refusal(dismiss(person, ids[MEMBER_ID], scope))
            assert got == "forbidden"
        until = datetime(2026, 11, 22, 9, 0, tzinfo=UTC)
        assert await refusal(snooze(person, ids[MEMBER_ID], until)) == "forbidden"
    row = await get(ids[MEMBER_ID])
    assert (row.dismissed_at, row.snoozed_until) == (None, None)


async def test_a_member_s_dismiss_for_everyone_is_refused_with_can_s_reason(
    house: RealDb,
) -> None:
    ids = await seeded(expiring_item(F1))
    with pytest.raises(NotificationActionError) as error:
        await dismiss(MEMBER, ids[MEMBER_ID], "everyone")
    assert error.value.reason == "Only the household owner or an admin can do that."
    assert all(r.dismissed_at is None for r in await all_rows())
    assert await household_marks() == []


@pytest.mark.parametrize("role", ["admin", "owner"])
async def test_dismiss_for_everyone_of_a_condition_writes_a_household_dismissal_only(
    house: RealDb, role: str
) -> None:
    person = BY_ROLE[role]
    ids = await seeded(expiring_item(F1))
    assert await dismiss(person, ids[person.user_id], "everyone") == []
    for row in await all_rows():
        # Still open: the condition is true, so the sync keeps it.
        assert (row.dismissed_at, row.dismissed_by, row.resolved_at) == (
            None,
            None,
            None,
        )
    (mark,) = await household_marks()
    assert (
        mark.code,
        mark.subject_kind,
        mark.subject_id,
        mark.related_key,
        mark.dismissed_by,
    ) == ("fridge.expiring", "fridge_item", F1, "", person.user_id)
    for member in MEMBER_IDS:
        assert await shown_subjects(member) == []


async def test_undo_deleting_the_household_dismissal_shows_the_condition_again(
    house: RealDb,
) -> None:
    ids = await seeded(expiring_item(F1))
    await dismiss(ADMIN, ids[ADMIN_ID], "everyone")
    (mark,) = await household_marks()
    async with run(SystemActor()) as tx:
        await dismissals.delete(tx, HOUSEHOLD_ID, mark.key)
    assert await household_marks() == []
    for member in MEMBER_IDS:
        assert await shown_subjects(member) == [F1]


async def _event_rows() -> list[dict[str, Any]]:
    rows = fan_out_event(
        household_id=HOUSEHOLD_ID,
        event=NotificationEvent("recipe_changes", {"name": "Chili"}),
        actor_user_id=None,
        members=[
            Member(OWNER_ID, "owner"),
            Member(ADMIN_ID, "admin"),
            Member(MEMBER_ID, "member"),
        ],
        prefs=[Pref(m, "recipe_changes", True) for m in MEMBER_IDS],
        now=NOON,
    )
    async with run(SystemActor()) as tx:
        await repo.insert_many(tx, rows)
    return rows


async def test_dismiss_for_everyone_on_an_event_dismisses_every_open_row_of_it(
    house: RealDb,
) -> None:
    rows = await _event_rows()
    adams = next(r for r in rows if r["recipient_user_id"] == ADMIN_ID)
    await dismiss(ADMIN, adams["id"], "everyone")
    after = await all_rows()
    assert len(after) == 3
    assert all(r.dismissed_at is not None for r in after)
    assert await household_marks() == []


async def test_an_admin_s_dismiss_for_me_leaves_everyone_else_s_row_open(
    house: RealDb,
) -> None:
    ids = await seeded(expiring_item(F1))
    await dismiss(ADMIN, ids[ADMIN_ID], "me")
    assert len([r for r in await all_rows() if r.dismissed_at is None]) == 2


async def test_dismiss_and_snooze_refuse_an_allergens_row_whoever_asks(
    house: RealDb,
) -> None:
    ids = await seeded(allergen(G1))
    for person in (MEMBER, OWNER):
        for scope in ("me", "everyone"):
            assert await refusal(dismiss(person, ids[person.user_id], scope)) == (
                "locked"
            )
        until = datetime(2026, 11, 22, 9, 0, tzinfo=UTC)
        assert await refusal(snooze(person, ids[person.user_id], until)) == "locked"
    rows = await all_rows()
    assert len(rows) == 3
    assert all(r.dismissed_at is None and r.snoozed_until is None for r in rows)


async def test_dismiss_for_everyone_on_a_code_that_is_not_dismissible_stamps_every_row(
    house: RealDb,
) -> None:
    assert "fridge.expired" not in service.DISMISSIBLE_CODES
    ids = await seeded(expired(F1))
    hit = await dismiss(ADMIN, ids[ADMIN_ID], "everyone")
    assert len(hit) == 3
    assert all(r.dismissed_at is not None for r in await all_rows())
    assert await household_marks() == []


async def test_dismissing_an_already_dismissed_own_row_keeps_the_first_time(
    house: RealDb,
) -> None:
    ids = await seeded(expiring_item(F1))
    first = datetime(2026, 11, 21, 10, 0, tzinfo=UTC)
    await dismiss(MEMBER, ids[MEMBER_ID], "me", first)
    assert await dismiss(MEMBER, ids[MEMBER_ID], "me") == []
    row = await get(ids[MEMBER_ID])
    assert (row.dismissed_at, row.dismissed_by) == (iso(first), MEMBER_ID)


async def test_dismiss_for_everyone_does_not_overwrite_a_member_s_earlier_dismissal(
    house: RealDb,
) -> None:
    ids = await seeded(expired(F1))
    first = datetime(2026, 11, 21, 10, 0, tzinfo=UTC)
    await dismiss(MEMBER, ids[MEMBER_ID], "me", first)
    hit = await dismiss(OWNER, ids[OWNER_ID], "everyone")
    assert sorted(r.recipient_user_id for r in hit) == sorted([OWNER_ID, ADMIN_ID])
    mia = await get(ids[MEMBER_ID])
    assert (mia.dismissed_at, mia.dismissed_by) == (iso(first), MEMBER_ID)
    adam = await get(ids[ADMIN_ID])
    assert (adam.dismissed_at, adam.dismissed_by) == (NOON_ISO, OWNER_ID)


async def test_a_row_that_is_already_resolved_or_missing_is_not_found(
    house: RealDb,
) -> None:
    ids = await seeded(expiring_item(F1))
    async with run(SystemActor()) as tx:
        await repo.update(tx, HOUSEHOLD_ID, [ids[MEMBER_ID]], {"resolved_at": NOON_ISO})
    assert await refusal(dismiss(MEMBER, ids[MEMBER_ID], "me")) == "not_found"
    assert await refusal(dismiss(MEMBER, "missing", "me")) == "not_found"


async def test_a_member_s_snooze_is_theirs_alone_even_on_a_household_row(
    house: RealDb,
) -> None:
    until = datetime(2026, 11, 22, 14, 0, tzinfo=UTC)
    ids = await seeded(expiring_item(F1))
    mine = await snooze(MEMBER, ids[MEMBER_ID], until)
    assert [(r.recipient_user_id, r.snoozed_until, r.snoozed_by) for r in mine] == [
        (MEMBER_ID, iso(until), MEMBER_ID)
    ]
    assert len([r for r in await all_rows() if r.snoozed_until is not None]) == 1


@pytest.mark.parametrize("role", ["admin", "owner"])
async def test_a_snooze_on_a_household_row_reaches_everyone_s_row(
    house: RealDb, role: str
) -> None:
    person = BY_ROLE[role]
    until = datetime(2026, 11, 22, 14, 0, tzinfo=UTC)
    ids = await seeded(expiring_item(F1))
    hit = await snooze(person, ids[person.user_id], until)
    assert len(hit) == 3
    for row in await all_rows():
        assert (row.snoozed_until, row.snoozed_by) == (iso(until), person.user_id)


@pytest.mark.parametrize("role", ["admin", "owner"])
async def test_a_snooze_on_their_own_personal_row_stays_theirs(
    house: RealDb, role: str
) -> None:
    person = BY_ROLE[role]
    until = datetime(2026, 11, 22, 14, 0, tzinfo=UTC)
    ids = await seeded(weigh_in(person.user_id))
    hit = await snooze(person, ids[person.user_id], until)
    assert [r.recipient_user_id for r in hit] == [person.user_id]
    assert len([r for r in await all_rows() if r.snoozed_until is not None]) == 1


async def test_a_snooze_for_everyone_cannot_shorten_the_recipient_s_own_later_snooze(
    house: RealDb,
) -> None:
    ids = await seeded(expiring_item(F1))
    later = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)
    sooner = datetime(2026, 11, 22, 14, 0, tzinfo=UTC)
    # The owner snoozes for everyone to a late date: all three rows.
    await snooze(OWNER, ids[OWNER_ID], later)
    hit = await snooze(ADMIN, ids[ADMIN_ID], sooner)
    # The owner set her own row's snooze, so it is hers to keep.
    olive = await get(ids[OWNER_ID])
    assert (olive.snoozed_until, olive.snoozed_by) == (iso(later), OWNER_ID)
    assert (await get(ids[MEMBER_ID])).snoozed_until == iso(sooner)
    adam = await get(ids[ADMIN_ID])
    assert (adam.snoozed_until, adam.snoozed_by) == (iso(sooner), ADMIN_ID)
    assert sorted(r.recipient_user_id for r in hit) == sorted([ADMIN_ID, MEMBER_ID])


async def test_an_admin_can_shorten_their_own_earlier_snooze_for_everyone(
    house: RealDb,
) -> None:
    ids = await seeded(expiring_item(F1))
    week = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    tomorrow = datetime(2026, 11, 22, 9, 0, tzinfo=UTC)
    own = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
    await snooze(MEMBER, ids[MEMBER_ID], own)
    await snooze(ADMIN, ids[ADMIN_ID], week)
    await snooze(ADMIN, ids[ADMIN_ID], tomorrow)
    # The member's own later snooze was never replaced by the week-long one.
    assert (await get(ids[MEMBER_ID])).snoozed_until == iso(own)
    assert (await get(ids[ADMIN_ID])).snoozed_until == iso(tomorrow)
    assert (await get(ids[OWNER_ID])).snoozed_until == iso(tomorrow)


async def test_an_admin_s_week_long_snooze_then_tomorrow_leaves_every_row_on_tomorrow(
    house: RealDb,
) -> None:
    ids = await seeded(expiring_item(F1))
    tomorrow = datetime(2026, 11, 22, 9, 0, tzinfo=UTC)
    for until in (datetime(2026, 11, 28, 12, 0, tzinfo=UTC), tomorrow):
        await snooze(ADMIN, ids[ADMIN_ID], until)
    assert {r.snoozed_until for r in await all_rows()} == {iso(tomorrow)}


async def test_snooze_refuses_an_instant_that_is_not_a_time(house: RealDb) -> None:
    ids = await seeded(expiring_item(F1))
    assert await refusal(snooze(MEMBER, ids[MEMBER_ID], float("nan"))) == "invalid"


async def test_snooze_refuses_an_end_more_than_a_year_away_however_it_is_given(
    house: RealDb,
) -> None:
    ids = await seeded(expiring_item(F1))
    for until in (ms(NOON + 367 * DAY), 8.64e15):
        assert await refusal(snooze(MEMBER, ids[MEMBER_ID], until)) == "invalid"
    assert (await get(ids[MEMBER_ID])).snoozed_until is None


async def test_a_snooze_for_everyone_leaves_a_member_s_own_later_snooze_alone(
    house: RealDb,
) -> None:
    ids = await seeded(expiring_item(F1))
    later = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
    sooner = datetime(2026, 11, 22, 14, 0, tzinfo=UTC)
    await snooze(MEMBER, ids[MEMBER_ID], later)
    await snooze(ADMIN, ids[ADMIN_ID], sooner)
    mia = await get(ids[MEMBER_ID])
    assert (mia.snoozed_until, mia.snoozed_by) == (iso(later), MEMBER_ID)
    assert (await get(ids[ADMIN_ID])).snoozed_until == iso(sooner)
    assert (await get(ids[OWNER_ID])).snoozed_until == iso(sooner)


async def test_a_snooze_for_everyone_does_replace_an_earlier_shorter_snooze(
    house: RealDb,
) -> None:
    ids = await seeded(expiring_item(F1))
    await snooze(MEMBER, ids[MEMBER_ID], datetime(2026, 11, 22, 10, 0, tzinfo=UTC))
    until = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)
    await snooze(OWNER, ids[OWNER_ID], until)
    assert {r.snoozed_until for r in await all_rows()} == {iso(until)}


@pytest.mark.parametrize("scope", ["all", "", "ME"])
async def test_dismiss_refuses_a_scope_that_is_neither_me_nor_everyone(
    house: RealDb, scope: str
) -> None:
    ids = await seeded(expiring_item(F1))
    assert await refusal(dismiss(OWNER, ids[OWNER_ID], scope)) == "invalid"
    assert all(r.dismissed_at is None for r in await all_rows())


async def test_snooze_return_the_row_is_out_of_the_inbox_until_its_time_then_back(
    house: RealDb,
) -> None:
    ids = await seeded(expiring_item(F1))
    until = datetime(2026, 11, 22, 14, 0, tzinfo=UTC)
    await snooze(MEMBER, ids[MEMBER_ID], until)
    during = await inbox(MEMBER_ID)
    assert (len(during.snoozed), during.unread) == (1, 0)
    after = await inbox(MEMBER_ID, until + timedelta(seconds=1))
    assert after.snoozed == []
    assert len(after.today) + len(after.earlier) == 1
    assert after.unread == 1


async def test_a_snooze_must_end_in_the_future(house: RealDb) -> None:
    ids = await seeded(expiring_item(F1))
    just_past = ms(NOON) - 1
    assert await refusal(snooze(MEMBER, ids[MEMBER_ID], just_past)) == "invalid"
    assert await refusal(snooze(MEMBER, ids[MEMBER_ID], ms(NOON))) == "invalid"


# ---------------------------------------------------------------------------
# markRead


async def test_mark_read_marks_the_person_s_own_unread_rows_and_refuses_someone_else_s(
    house: RealDb,
) -> None:
    await sync([expiring_item(F1), expiring_item(F2)])
    mias = [r for r in await all_rows() if r.recipient_user_id == MEMBER_ID]
    one = await mark_read(MEMBER, [mias[0].id])
    assert [r.read_at for r in one] == [NOON_ISO]
    olive = await row_of(OWNER_ID)
    assert await refusal(mark_read(MEMBER, [olive.id])) == "forbidden"
    assert (await get(olive.id)).read_at is None
    later = NOON + timedelta(minutes=1)
    rest = await mark_read(MEMBER, "all", later)
    assert [r.read_at for r in rest] == [iso(later)]
    # The owner's rows are untouched, and the first read time is kept.
    owners = [r for r in await all_rows() if r.recipient_user_id == OWNER_ID]
    assert all(r.read_at is None for r in owners)
    assert (await get(mias[0].id)).read_at == NOON_ISO


@pytest.mark.parametrize("ids", ["by_id", "all"])
async def test_mark_read_stamps_a_row_back_from_its_snooze_again(
    house: RealDb, ids: str
) -> None:
    read_at = "2026-11-20T09:00:00.000Z"
    rows = await _event_rows()
    mia = next(r for r in rows if r["recipient_user_id"] == MEMBER_ID)
    async with run(SystemActor()) as tx:
        await repo.update(
            tx,
            HOUSEHOLD_ID,
            [mia["id"]],
            {"read_at": read_at, "snoozed_until": "2026-11-21T09:00:00.000Z"},
        )
    house.execute(
        "insert into public.notification_prefs (household_id, user_id, kind, enabled) "
        "values (%s, %s, 'recipe_changes', true)",
        (HOUSEHOLD_ID, MEMBER_ID),
    )
    assert (await inbox(MEMBER_ID)).unread == 1
    changed = await mark_read(MEMBER, "all" if ids == "all" else [mia["id"]])
    assert [r.id for r in changed] == [mia["id"]]
    after = await get(mia["id"])
    assert after.read_at == NOON_ISO
    assert service.is_new(after, NOON_ISO) is False
    assert (await inbox(MEMBER_ID)).unread == 0


async def test_a_row_whose_condition_cleared_is_not_marked_read_by_id(
    house: RealDb,
) -> None:
    await sync([expiring_item(F1)])
    row = await row_of(MEMBER_ID)
    await sync([])
    assert (await get(row.id)).resolved_at is not None
    assert await mark_read(MEMBER, [row.id]) == []
    assert (await get(row.id)).read_at is None


async def test_mark_read_all_marks_only_what_the_inbox_shows(house: RealDb) -> None:
    low = running_low(G1)
    await sync([expiring_item(F1), expiring_item(F2), expiring_item(F3), low])
    snoozed = await row_of(MEMBER_ID, key_of(expiring_item(F1)))
    dismissed = await row_of(MEMBER_ID, key_of(expiring_item(F2)))
    shown = await row_of(MEMBER_ID, key_of(expiring_item(F3)))
    kind_off = await row_of(MEMBER_ID, key_of(low))
    async with run(SystemActor()) as tx:
        await repo.update(
            tx, HOUSEHOLD_ID, [snoozed.id], {"snoozed_until": iso(NOON + DAY)}
        )
        await repo.update(tx, HOUSEHOLD_ID, [dismissed.id], {"dismissed_at": NOON_ISO})
    set_pref(house, MEMBER_ID, "running_low", False)
    changed = await mark_read(MEMBER, "all")
    assert [r.id for r in changed] == [shown.id]
    # The snooze ends and the preference comes back: both are still unread.
    assert (await get(snoozed.id)).read_at is None
    assert (await get(kind_off.id)).read_at is None


async def test_mark_read_all_skips_a_household_dismissal_named_ids_still_mark(
    house: RealDb,
) -> None:
    await sync([expiring_item(F1), expiring_item(F2)])
    key1 = service.dismissal_key(expiring_item(F1))
    async with run(SystemActor()) as tx:
        await dismissals.insert(tx, HOUSEHOLD_ID, key1, OWNER_ID)
    hidden = await row_of(MEMBER_ID, dismissals.key_string(key1))
    visible = await row_of(MEMBER_ID, key_of(expiring_item(F2)))
    assert [r.id for r in await mark_read(MEMBER, "all")] == [visible.id]
    assert [r.id for r in await mark_read(MEMBER, [hidden.id])] == [hidden.id]


# ---------------------------------------------------------------------------
# The store's sweep and sync


async def test_a_dismissed_open_condition_survives_the_store_sweep_and_the_next_sync(
    house: RealDb,
) -> None:
    n = expiring_item(F1)
    await sync([n], NOON - 90 * DAY)
    row = await row_of(MEMBER_ID)
    await dismiss(MEMBER, row.id, "me", NOON - 60 * DAY)
    assert await service.sweep_notifications(SystemActor(), NOON) == 0
    plan = await sync([n])
    assert (plan.insert, plan.resolve, plan.update) == ([], [], [])
    after = await get(row.id)
    assert after.dismissed_at is not None
    assert after.resolved_at is None


async def test_the_store_sweep_deletes_old_dismissed_events_and_keeps_recent_ones(
    house: RealDb,
) -> None:
    rows = await _event_rows()
    old, recent, unseen = (r["id"] for r in rows)
    async with run(SystemActor()) as tx:
        await repo.update(
            tx, HOUSEHOLD_ID, [old], {"dismissed_at": iso(NOON - 31 * DAY)}
        )
        await repo.update(
            tx, HOUSEHOLD_ID, [recent], {"dismissed_at": iso(NOON - 29 * DAY)}
        )
    assert await service.sweep_notifications(SystemActor(), NOON) == 1
    assert sorted(r.id for r in await all_rows()) == sorted([recent, unseen])


async def test_list_open_conditions_returns_only_unresolved_condition_rows(
    house: RealDb,
) -> None:
    await sync([expiring_item(F1), expiring_item(F2)])
    await _event_rows()
    resolved = [r.id for r in await all_rows() if r.subject_id == F2]
    async with run(SystemActor()) as tx:
        await repo.update(tx, HOUSEHOLD_ID, resolved, {"resolved_at": NOON_ISO})
    other = service.sync_plan(
        household_id=OTHER_HOUSEHOLD_ID,
        conditions=[expiring_item(F3)],
        rows=[],
        members=[OTHER_OWNER_ID],
        now=NOON,
    )
    async with run(SystemActor()) as tx:
        await repo.insert_many(tx, other.insert)
        open_rows = await repo.list_open_conditions(tx, HOUSEHOLD_ID)
    want = {
        r.id for r in await all_rows() if r.source == "condition" and r.subject_id == F1
    }
    assert {str(r["id"]) for r in open_rows} == want
    assert len(want) == 3


async def test_a_household_dismissed_condition_stays_open_across_syncs(
    house: RealDb,
) -> None:
    n = expiring_item(F1)
    async with run(SystemActor()) as tx:
        await dismissals.insert(tx, HOUSEHOLD_ID, service.dismissal_key(n), ADMIN_ID)
    # The caller passes the household-dismissed notice too, so the condition is
    # still seen as true.
    for i in range(4):
        await sync([n], NOON + timedelta(minutes=i))
    rows = await all_rows()
    assert len(rows) == 3
    for row in rows:
        assert (row.resolved_at, row.dismissed_at) == (None, None)
    for member in MEMBER_IDS:
        assert await shown_subjects(member) == []


async def test_a_sync_writes_a_changed_payload_once_and_nothing_on_the_next(
    house: RealDb,
) -> None:
    await sync([expiring_item(F1, daysLeft=3)])
    changed = await sync([expiring_item(F1, daysLeft=1)])
    assert (changed.insert, changed.resolve, len(changed.update)) == ([], [], 3)
    assert all(r.payload["params"] == {"daysLeft": 1} for r in await all_rows())
    again = await sync([expiring_item(F1, daysLeft=1)])
    assert (again.insert, again.resolve, again.update) == ([], [], [])


async def test_a_sync_inserts_then_resolves_through_the_store(house: RealDb) -> None:
    await sync([expiring_item(F1)])
    assert len(await all_rows()) == 3
    later = NOON + timedelta(hours=1)
    await sync([], later)
    rows = await all_rows()
    assert len(rows) == 3
    assert {r.resolved_at for r in rows} == {iso(later)}


# ----------------------------------------------------------------------------
# What a notification row says and where it opens, ported from d3bb0311's
# copy/notifications.test.ts "eventSentence" and notification-open-path.test.ts
# (the sentences and paths moved to the api with the inbox).
# ----------------------------------------------------------------------------


def row(kind: str, payload: dict[str, Any], **over: Any) -> NotificationRow:
    fields: dict[str, Any] = {
        "id": "n1",
        "household_id": "hh",
        "recipient_user_id": "u1",
        "kind": kind,
        "bucket": "household",
        "source": "event",
        "notice_key": "event:e1",
        "subject_kind": None,
        "subject_id": None,
        "actor_user_id": "u2",
        "payload": payload,
        "created_at": "2026-12-01T12:00:00.000Z",
        "read_at": None,
        "snoozed_until": None,
        "snoozed_by": None,
        "dismissed_at": None,
        "dismissed_by": None,
        "resolved_at": None,
    }
    fields.update(over)
    return NotificationRow(**fields)


def test_a_removed_recipe_names_who_removed_it_and_keeps_the_frozen_name() -> None:
    assert (
        service.event_sentence(
            row("recipe_changes", {"recipeName": "Beef chili"}), "Sarah"
        )
        == "Sarah removed Beef chili."
    )


def test_a_new_usual_names_the_food_and_when_there_is_one_the_product() -> None:
    assert service.event_sentence(
        row("new_usuals", {"foodName": "Eggs", "productName": "Kirkland Large Eggs"}),
        "Sarah",
    ) == ("Sarah added Eggs to the usuals with Kirkland Large Eggs.")
    assert (
        service.event_sentence(
            row("new_usuals", {"foodName": "Eggs", "productName": None}), "Sarah"
        )
        == "Sarah added Eggs to the usuals."
    )


def test_a_kind_that_is_not_an_event_is_refused_rather_than_guessed() -> None:
    with pytest.raises(Exception, match="food_expiring is not an event"):
        service.event_sentence(row("food_expiring", {}), "Sarah")


# d3bb0311 copy/notifications.test.ts "notificationSentence".

_EXPIRING: dict[str, Any] = {
    "code": "fridge.expiring",
    "params": {"name": "Milk", "daysLeft": 2},
    "related": [],
}


def _expiring_row() -> NotificationRow:
    return row(
        "food_expiring",
        _EXPIRING,
        source="condition",
        notice_key="fridge.expiring|fridge_item|fi-1|",
        subject_kind="fridge_item",
        subject_id="fi-1",
        actor_user_id=None,
    )


_PAT = [{"kind": "member", "id": "m1", "name": "Pat"}]


def _allergen(
    code: str,
    subject_kind: str,
    params: dict[str, Any],
    related: list[dict[str, str]] | None = None,
) -> NotificationRow:
    return row(
        "allergens",
        {"code": code, "params": params, "related": related or _PAT},
        source="condition",
        notice_key=f"{code}|{subject_kind}|s1|",
        subject_kind=subject_kind,
        subject_id="s1",
        actor_user_id=None,
    )


def test_a_condition_row_reads_as_its_notice_does_everywhere_else() -> None:
    sentence = service.notification_sentence(_expiring_row(), "Someone")
    assert "Milk" in sentence
    assert sentence == service.notice_sentence(
        "fridge.expiring", {"name": "Milk", "daysLeft": 2}, []
    )


def test_an_allergens_row_leads_with_its_grocery_line_recipe_or_fridge_item() -> None:
    assert (
        service.notification_sentence(
            _allergen(
                "grocery.allergen",
                "grocery_line",
                {"allergens": ["peanut"], "name": "Peanut butter"},
            ),
            "Someone",
        )
        == "Peanut butter contains peanut — Pat."
    )
    assert (
        service.notification_sentence(
            _allergen(
                "recipe.allergen",
                "recipe",
                {
                    "allergens": ["peanut", "milk"],
                    "name": "Pad thai",
                    "recipeName": "Pad thai",
                },
            ),
            "Someone",
        )
        == "Pad thai contains peanut and milk — Pat."
    )
    assert (
        service.notification_sentence(
            _allergen(
                "food.product_allergen",
                "fridge_item",
                {"allergens": ["milk"], "name": "Greek yogurt"},
                [*_PAT, {"kind": "member", "id": "m2", "name": "Sam"}],
            ),
            "Someone",
        )
        == "Greek yogurt contains milk — Pat, Sam."
    )


def test_an_allergens_row_stored_without_a_name_keeps_the_notice_s_own_sentence() -> (
    None
):
    for params in ({"allergens": ["peanut"]}, {"allergens": ["peanut"], "name": "  "}):
        assert (
            service.notification_sentence(
                _allergen("grocery.allergen", "grocery_line", params), "Someone"
            )
            == "Contains peanut — Pat."
        )


def test_only_an_allergens_row_is_rewritten_the_notice_sentence_is_unchanged() -> None:
    assert (
        service.notice_sentence(
            "grocery.allergen", {"allergens": ["peanut"], "name": "Peanut butter"}, _PAT
        )
        == "Contains peanut — Pat."
    )
    assert service.notification_sentence(
        _expiring_row(), "Someone"
    ) == service.notice_sentence("fridge.expiring", {"name": "Milk", "daysLeft": 2}, [])


def test_an_event_row_uses_the_actor_s_name() -> None:
    assert (
        service.notification_sentence(
            row("recipe_changes", {"recipeName": "Beef chili"}), "Sarah"
        )
        == "Sarah removed Beef chili."
    )


@pytest.mark.parametrize(
    ("over", "path"),
    [
        ({"kind": "food_expiring"}, "/kitchen/fridge"),
        ({"kind": "running_low"}, "/kitchen/groceries"),
        ({"kind": "weigh_in_due"}, "/"),
        ({"kind": "recipe_changes"}, "/recipes"),
        ({"kind": "new_usuals"}, "/kitchen/usuals"),
        (
            {"kind": "allergens", "subject_kind": "recipe", "subject_id": "r1"},
            "/recipes/r1",
        ),
        ({"kind": "allergens", "subject_kind": "recipe"}, "/recipes"),
        ({"kind": "allergens", "subject_kind": "fridge_item"}, "/kitchen/fridge"),
        (
            {"kind": "allergens", "subject_kind": "food", "subject_id": "f1"},
            "/foods/f1",
        ),
        ({"kind": "allergens", "subject_kind": "food"}, "/kitchen/groceries"),
        ({"kind": "allergens", "subject_kind": "grocery_line"}, "/kitchen/groceries"),
    ],
)
def test_each_notification_opens_its_page_in_the_household_app(
    over: dict[str, Any], path: str
) -> None:
    fields: dict[str, Any] = {
        "source": "condition",
        "notice_key": "k",
        "actor_user_id": None,
        **over,
    }
    kind = fields.pop("kind")
    assert service.open_path(row(kind, {}, **fields)) == path


# ---- the notices a pre-logged recipe meal raises (planning ahead is logging ahead)

THURSDAY = "2026-11-12T12:00:00.000Z"
TODAY = "2026-11-12"
THIS_MONDAY = "2026-11-09"
NEXT_MONDAY = "2026-11-16"
ACTOR = UserActor(OWNER_ID, HOUSEHOLD_ID)


@pytest.fixture
def thursday(kitchen: RealDb, monkeypatch: pytest.MonkeyPatch) -> RealDb:
    """The kitchen on a Thursday, its week starting Monday the 9th."""
    monkeypatch.setenv(PARITY_NOW_ENV, THURSDAY)
    return kitchen


async def _recipe(name: str, *lines: tuple[str, float, str]) -> str:
    db = recipes.Db(ACTOR)
    made = await recipes.create_recipe(
        db, household_id=HOUSEHOLD_ID, creator_id=OWNER_ID, name=name, yield_portions=2
    )
    for food, amount, unit in lines:
        await recipes.add_ingredient_by_id(
            db, HOUSEHOLD_ID, made.id, food, amount=amount, unit=unit
        )
    return made.id


async def _pre_log(
    recipe_id: str,
    day: str,
    *people: tuple[str, float],
    meal_type: str = "dinner",
) -> list[str]:
    """Pre-log the recipe for the people (user id, portions) on ``day``, at dinner
    unless ``meal_type`` says another."""
    logged = await recipes.log_recipe_for_people(
        ACTOR,
        HOUSEHOLD_ID,
        recipe_id,
        [recipes.MemberPortion(user, portions) for user, portions in people],
        day=day,
        meal_type=meal_type,
    )
    return logged.meal_ids


async def _notices(
    code: str, today: str = TODAY, zone: str = "UTC"
) -> list[dict[str, Any]]:
    page = await service.page_notices(
        ACTOR, HOUSEHOLD_ID, service.HouseholdClock(today, zone)
    )
    return [n for n in page.notices if n["code"] == code]


async def test_pre_logged_recipe_meals_raise_one_missing_notice_per_food(
    thursday: RealDb,
) -> None:
    """Meals today and the day after next need the flour and the eggs (a recipe of
    200 g and 4 eggs for two): the owner's portion, then two more portions; a meal
    of another recipe on the fourth day is outside the next three days."""
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    pasta = await _recipe("Pasta", (MILK, 500, "ml"))
    await _pre_log(pancakes, TODAY, (OWNER_ID, 1))
    await _pre_log(pancakes, "2026-11-14", (MEMBER_ID, 1), (ADMIN_ID, 1))
    await _pre_log(pasta, "2026-11-15", (OWNER_ID, 2))
    found = await _notices("plan.missing_ingredient")
    assert {n["subject"]["id"]: n["params"] for n in found} == {
        EGGS: {
            "name": "Eggs",
            "foodId": EGGS,
            "unknown": "no",
            "recipeName": "Pancakes",
            "recipeCount": 1,
            "plannedOn": TODAY,
            "daysLeft": 0,
            "dismissScope": f"week:{THIS_MONDAY}",
            "amounts": "6 each",
        },
        FLOUR: {
            "name": "Flour",
            "foodId": FLOUR,
            "unknown": "no",
            "recipeName": "Pancakes",
            "recipeCount": 1,
            "plannedOn": TODAY,
            "daysLeft": 0,
            "dismissScope": f"week:{THIS_MONDAY}",
            "amounts": "300 g",
        },
    }


async def test_a_meal_that_is_not_a_recipe_raises_no_missing_notice(
    thursday: RealDb,
) -> None:
    thursday.execute(
        "insert into public.meals (user_id, description, logged_at, calories) "
        "values (%s, 'Eggs and flour pie', %s, 500)",
        (MEMBER_ID, f"{TODAY}T18:00:00Z"),
    )
    assert await _notices("plan.missing_ingredient") == []


async def test_deleting_the_meals_clears_the_missing_notice(thursday: RealDb) -> None:
    """The notice is read from the meals as they are now: nothing is stored."""
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"))
    meals = await _pre_log(pancakes, TODAY, (OWNER_ID, 1))
    assert [n["subject"]["id"] for n in await _notices("plan.missing_ingredient")] == [
        FLOUR
    ]
    thursday.execute("delete from public.meals where id = any(%s::uuid[])", (meals,))
    assert await _notices("plan.missing_ingredient") == []


async def test_a_dismissed_missing_notice_stays_dismissed_for_the_week_per_food(
    thursday: RealDb,
) -> None:
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    await _pre_log(pancakes, TODAY, (OWNER_ID, 1))
    await _pre_log(pancakes, NEXT_MONDAY, (OWNER_ID, 1))
    await service.dismiss_mark(
        ACTOR,
        HOUSEHOLD_ID,
        OWNER_ID,
        code="plan.missing_ingredient",
        subject_kind="food",
        subject_id=FLOUR,
        related_id=f"week:{THIS_MONDAY}",
    )
    assert [n["subject"]["id"] for n in await _notices("plan.missing_ingredient")] == [
        EGGS
    ]
    # Saturday is the same week: still dismissed (the Saturday's meals are the ones
    # of Sunday, Monday and Tuesday).
    assert [
        n["subject"]["id"]
        for n in await _notices("plan.missing_ingredient", "2026-11-14")
    ] == [EGGS]
    # Monday starts the next week: the notice is back under that week.
    monday = await _notices("plan.missing_ingredient", NEXT_MONDAY)
    assert sorted(n["subject"]["id"] for n in monday) == sorted([EGGS, FLOUR])
    assert {n["params"]["dismissScope"] for n in monday} == {f"week:{NEXT_MONDAY}"}


async def test_an_old_plan_id_key_is_refused_and_the_old_row_is_left_alone(
    thursday: RealDb,
) -> None:
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"))
    await _pre_log(pancakes, TODAY, (OWNER_ID, 1))
    old_key = f"11111111-1111-4111-8111-111111111111:{THIS_MONDAY}"
    thursday.execute(
        "insert into public.notice_dismissals (household_id, code, subject_kind, "
        "subject_id, related_key, dismissed_by) values (%s, %s, 'food', %s, %s, %s)",
        (HOUSEHOLD_ID, "plan.missing_ingredient", FLOUR, old_key, OWNER_ID),
    )
    with pytest.raises(service.NoticeDismissError):
        await service.dismiss_mark(
            ACTOR,
            HOUSEHOLD_ID,
            OWNER_ID,
            code="plan.missing_ingredient",
            subject_kind="food",
            subject_id=FLOUR,
            related_id=old_key,
        )
    # The old row hides nothing and nothing removed it.
    assert [n["subject"]["id"] for n in await _notices("plan.missing_ingredient")] == [
        FLOUR
    ]
    assert thursday.rows(
        "select related_key from public.notice_dismissals order by related_key"
    ) == [(old_key,)]


async def test_stock_that_cannot_be_counted_makes_the_missing_notice_unknown(
    thursday: RealDb,
) -> None:
    pancakes = await _recipe("Pancakes", (EGGS, 4, "each"))
    await _pre_log(pancakes, TODAY, (OWNER_ID, 1))
    [counted] = await _notices("plan.missing_ingredient")
    assert counted["params"]["unknown"] == "no"
    # 200 ml of eggs: eggs have no density, so the ml cannot be held against each.
    await kitchen_service.apply_movement(
        ACTOR,
        kitchen_service.MovementInput(
            household_id=HOUSEHOLD_ID,
            food_id=EGGS,
            delta=200,
            unit="ml",
            reason="adjust",
            location_id=FRIDGE,
        ),
    )
    [unknown] = await _notices("plan.missing_ingredient")
    assert unknown["params"]["unknown"] == "yes"
    [open_one] = await recipes.open_plan_notices(ACTOR, HOUSEHOLD_ID, TODAY, "UTC")
    assert recipes.plan_missing_sentence(open_one).startswith(
        "Eggs: can't tell how much you have"
    )


ADA, MAX, OLLIE = ADMIN_ID, MEMBER_ID, OWNER_ID  # the admin, the member, the owner


def _allergies(real: RealDb) -> None:
    """Ada can't have eggs, Max can't have milk; the foods carry their allergens."""
    for user, allergen in ((ADA, "egg"), (MAX, "milk")):
        real.execute(
            "insert into public.member_allergens (household_id, user_id, allergen) "
            "values (%s, %s, %s)",
            (HOUSEHOLD_ID, user, allergen),
        )
    real.execute(
        "update public.foods set allergens = %s where id = %s", (["egg"], EGGS)
    )
    real.execute(
        "update public.foods set allergens = %s where id = %s", (["milk"], MILK)
    )


async def _allergen_notices(today: str = TODAY, zone: str = "UTC") -> list[Condition]:
    found = await service.household_conditions(
        ACTOR, HOUSEHOLD_ID, service.HouseholdClock(today, zone)
    )
    return [c for c in found if c.code == "recipe.allergen"]


def _who(c: Condition) -> list[str]:
    return [str(r["name"]) for r in c.related]


async def test_a_pre_logged_recipe_meal_for_an_allergic_member_raises_the_allergen_notice(
    thursday: RealDb,
) -> None:
    _allergies(thursday)
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    # Nobody eats it yet; then only Olive, who has no allergy.
    assert await _allergen_notices() == []
    await _pre_log(pancakes, "2026-11-13", (OLLIE, 1))
    assert await _allergen_notices() == []
    await _pre_log(pancakes, "2026-11-14", (ADA, 1))
    [notice] = await _allergen_notices()
    assert (notice.subject_kind, notice.subject_id) == ("recipe", pancakes)
    assert notice.params == {
        "allergens": ["egg"],
        "name": "Pancakes",
        "recipeName": "Pancakes",
        "plannedOn": "2026-11-14",
    }
    assert _who(notice) == ["Ada"]


async def test_an_allergen_notice_looks_a_week_ahead_and_no_further(
    thursday: RealDb,
) -> None:
    _allergies(thursday)
    pancakes = await _recipe("Pancakes", (EGGS, 4, "each"))
    await _pre_log(pancakes, "2026-11-19", (ADA, 1))  # the eighth day
    assert await _allergen_notices() == []
    await _pre_log(pancakes, "2026-11-18", (ADA, 1))  # the seventh
    assert [c.params["plannedOn"] for c in await _allergen_notices()] == ["2026-11-18"]


def _ada_in_honolulu(real: RealDb) -> None:
    """Ada lives ten hours behind UTC: at the Thursday noon instant it is 02:00 on
    the 12th for her, while a household in Auckland is already on the 13th."""
    real.execute(
        "insert into public.profiles (user_id, timezone) values (%s, 'Pacific/Honolulu') "
        "on conflict (user_id) do update set timezone = excluded.timezone",
        (ADA,),
    )


async def test_an_allergen_notice_counts_a_members_own_today_when_their_zone_is_behind_the_household(
    thursday: RealDb,
) -> None:
    """The household (Auckland) is on the 13th, Ada (Honolulu) on her 12th: her week
    runs from her own 12th to her own 18th, so the 19th is outside it and her dinner
    tonight, on the 12th, still earns the notice."""
    _allergies(thursday)
    _ada_in_honolulu(thursday)
    pancakes = await _recipe("Pancakes", (EGGS, 4, "each"))
    await _pre_log(pancakes, "2026-11-19", (ADA, 1))
    assert await _allergen_notices("2026-11-13", "Pacific/Auckland") == []
    await _pre_log(pancakes, "2026-11-18", (ADA, 1))
    found = await _allergen_notices("2026-11-13", "Pacific/Auckland")
    assert [c.params["plannedOn"] for c in found] == ["2026-11-18"]
    await _pre_log(pancakes, "2026-11-12", (ADA, 1))
    [notice] = await _allergen_notices("2026-11-13", "Pacific/Auckland")
    assert (_who(notice), notice.params["plannedOn"]) == (["Ada"], "2026-11-12")


async def test_a_missing_notice_counts_a_members_own_today_and_reads_as_today(
    thursday: RealDb,
) -> None:
    """The household is on the 13th, Ada on her 12th: her three days end on her
    14th, so a dinner on the 15th needs nothing yet, and one on her own 12th is
    still ahead of her and reads as today (never as already past)."""
    _ada_in_honolulu(thursday)
    pancakes = await _recipe("Pancakes", (EGGS, 4, "each"))
    await _pre_log(pancakes, "2026-11-15", (ADA, 1))
    assert (
        await _notices("plan.missing_ingredient", "2026-11-13", "Pacific/Auckland")
        == []
    )
    await _pre_log(pancakes, "2026-11-12", (ADA, 1))
    [notice] = await _notices(
        "plan.missing_ingredient", "2026-11-13", "Pacific/Auckland"
    )
    assert {k: notice["params"][k] for k in ("plannedOn", "daysLeft", "amounts")} == {
        "plannedOn": "2026-11-12",
        "daysLeft": 0,
        "amounts": "2 each",
    }


async def test_the_one_tap_add_counts_a_members_own_today_like_the_notice_does(
    thursday: RealDb,
) -> None:
    """The household is on the 13th, Ada on her 12th: her dinner on her own 12th
    earns the notice, and the Add on that notice acts on it (it is not gone, as it
    would be if the action read the meals from the household's 13th)."""
    _ada_in_honolulu(thursday)
    pancakes = await _recipe("Pancakes", (EGGS, 4, "each"))
    await _pre_log(pancakes, "2026-11-12", (ADA, 1))
    at = service.HouseholdClock("2026-11-13", "Pacific/Auckland")
    [notice] = await _notices("plan.missing_ingredient", at.today, at.timezone)
    assert notice["subject"]["id"] == EGGS
    acted = await service.act_on_notice(
        ACTOR, HOUSEHOLD_ID, "plan.missing_ingredient", EGGS, at
    )
    assert acted == service.NoticeActed("added", "Eggs", 1)
    assert thursday.rows(
        "select display_name, amount::float8, unit, source from public.grocery_lines"
    ) == [("Eggs", 2.0, "each", "plan")]


async def test_a_meal_that_is_not_a_recipe_raises_no_allergen_notice(
    thursday: RealDb,
) -> None:
    _allergies(thursday)
    thursday.execute(
        "insert into public.meals (user_id, description, logged_at, calories) "
        "values (%s, 'Omelette', %s, 300)",
        (ADA, "2026-11-13T18:00:00Z"),
    )
    assert await _allergen_notices() == []


async def test_two_members_on_different_versions_each_get_the_notice_their_version_earns(
    thursday: RealDb,
) -> None:
    """Pancakes with eggs and milk. Ada (no eggs) takes the eggs out of her version:
    nothing of hers is left to warn about, while Max (no milk) on the base is told
    about the milk. Then they swap places."""
    _allergies(thursday)
    pancakes = await _recipe(
        "Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"), (MILK, 100, "ml")
    )
    db = recipes.Db(ACTOR)
    lines = {i.food_id: i for i in await db.list_ingredients(HOUSEHOLD_ID, pancakes)}
    await recipes.set_recipe_variant(
        db,
        household_id=HOUSEHOLD_ID,
        recipe_id=pancakes,
        user_id=ADA,
        action="remove",
        ingredient_id=lines[EGGS].id,
    )
    await _pre_log(pancakes, "2026-11-13", (ADA, 1), (MAX, 1))
    [notice] = await _allergen_notices()
    assert (_who(notice), notice.params["allergens"]) == (["Max"], ["milk"])

    await recipes.clear_recipe_variant(
        db, household_id=HOUSEHOLD_ID, recipe_id=pancakes, user_id=ADA
    )
    await recipes.set_recipe_variant(
        db,
        household_id=HOUSEHOLD_ID,
        recipe_id=pancakes,
        user_id=MAX,
        action="remove",
        ingredient_id=lines[MILK].id,
    )
    [notice] = await _allergen_notices()
    assert (_who(notice), notice.params["allergens"]) == (["Ada"], ["egg"])


async def test_a_draft_raises_no_recipe_or_missing_notice_and_saved_it_does(
    thursday: RealDb,
) -> None:
    quail = "00000000-0000-4000-8000-0500000000a1"
    thursday.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit) values (%s, %s, 'food', 'Quail eggs', 'quail eggs', 'each')",
        (quail, HOUSEHOLD_ID),
    )
    omelette = await _recipe("Imported omelette", (quail, 4, "each"))
    await _pre_log(omelette, TODAY, (OWNER_ID, 1))
    # The recipe went back to a draft after its meal was logged.
    thursday.execute(
        "update public.recipes set verification = 'unverified', "
        "draft_expires_at = %s where id = %s",
        ("2026-11-19T00:00:00Z", omelette),
    )

    async def about() -> list[str]:
        page = await service.page_notices(
            ACTOR, HOUSEHOLD_ID, service.HouseholdClock(TODAY, "UTC")
        )
        return [
            str(n["code"])
            for n in page.notices
            if str(n["code"]).startswith(("recipe.", "plan."))
        ]

    assert await about() == []
    await recipes.Db(ACTOR).promote_draft(HOUSEHOLD_ID, omelette)
    codes = await about()
    assert "plan.missing_ingredient" in codes
    assert any(c.startswith("recipe.") for c in codes)


# ---- a recipe meal that has been cooked is no longer missing anything

TOMORROW = "2026-11-13"
PANCAKE_STOCK = (
    "insert into public.fridge_items (id, household_id, location_id, kind, "
    "display_name, amount, unit, food_id) values "
    "('00000000-0000-4000-8000-0c0000000011', %s, %s, 'food', 'Flour', 100, 'g', %s),"
    "('00000000-0000-4000-8000-0c0000000012', %s, %s, 'food', 'Eggs', 2, 'each', %s)"
)


def _stock_one_portion_of_pancakes(real: RealDb) -> None:
    """100 g of flour and 2 eggs: one portion of the pancakes (a recipe of 200 g and
    4 eggs for two), so a meal of one portion misses nothing until the cook."""
    real.execute(
        PANCAKE_STOCK, (HOUSEHOLD_ID, FRIDGE, FLOUR, HOUSEHOLD_ID, FRIDGE, EGGS)
    )


async def _readers_of_missing(
    today: str = TODAY, zone: str = "UTC"
) -> dict[str, list[str]]:
    """The foods every reader of the recipe meals' shortfall names: the notice, the
    add-missing tool's default window, the notice's one-tap Add and the Log line."""
    _, tool = await recipes.add_missing_read(
        ACTOR, HOUSEHOLD_ID, None, None, None, True
    )
    one_tap = [
        line.display_name
        for food in (EGGS, FLOUR)
        for line in await recipes.plan_missing_lines_of_food(
            ACTOR, HOUSEHOLD_ID, today, zone, food
        )
    ]
    log_line = await recipes.missing_for_meals(
        ACTOR, HOUSEHOLD_ID, today, recipes.shift_day(today, 2)
    )
    return {
        "notice": sorted(
            n["params"]["name"] for n in await _notices("plan.missing_ingredient")
        ),
        "add_missing": sorted(m["display_name"] for m in tool["missing"]),
        "one_tap": sorted(one_tap),
        "log_line": sorted(m.display_name for m in log_line),
    }


NOTHING_MISSING: dict[str, list[str]] = {
    "notice": [],
    "add_missing": [],
    "one_tap": [],
    "log_line": [],
}
EGGS_AND_FLOUR: dict[str, list[str]] = {
    "notice": ["Eggs", "Flour"],
    "add_missing": ["Eggs", "Flour"],
    "one_tap": ["Eggs", "Flour"],
    "log_line": ["Eggs", "Flour"],
}


async def _cook_pancakes(*, eat: bool = False, meal_id: str | None = None) -> None:
    """A cook of one portion: from Recipes (no ``meal_id``), or Today's ⋯ Cooked it
    on the meal ``meal_id``."""
    people = [recipes.MemberPortion(OWNER_ID, 1)]
    await recipes.cook_recipe(
        ACTOR,
        HOUSEHOLD_ID,
        await _pancakes_id(),
        1,
        members=people,
        actor_user_id=OWNER_ID,
        log=recipes.CookLog(people, "dinner") if eat else None,
        meal_id=meal_id,
    )


async def _pancakes_id() -> str:
    found = await recipes.Db(ACTOR).list_recipes(HOUSEHOLD_ID, "verified")
    return next(r.id for r in found if r.name == "Pancakes")


async def test_a_recipe_meal_cooked_with_cooked_it_is_no_longer_missing_anything(
    thursday: RealDb,
) -> None:
    """The stock covers the pre-logged meal, the cook uses it up, and the meal (still
    logged today) must not read as missing what the cook just took."""
    _stock_one_portion_of_pancakes(thursday)
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    await _pre_log(pancakes, TODAY, (OWNER_ID, 1))
    assert await _readers_of_missing() == NOTHING_MISSING
    await _cook_pancakes()
    assert await _readers_of_missing() == NOTHING_MISSING


async def test_a_recipe_meal_cooked_with_ate_it_is_no_longer_missing_anything(
    thursday: RealDb,
) -> None:
    """Ate it logs the meal itself in the cook's transaction: the stock it took is
    gone and the meal it logged must not read as missing it."""
    _stock_one_portion_of_pancakes(thursday)
    await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    await _cook_pancakes(eat=True)
    assert await _readers_of_missing() == NOTHING_MISSING


async def test_a_cook_of_another_recipe_that_day_does_not_hide_the_meal(
    thursday: RealDb,
) -> None:
    """Pancakes and an omelette are both pre-logged today; only the omelette is
    cooked, with the household's two eggs. The pancakes still miss their foods."""
    thursday.execute(
        "insert into public.fridge_items (id, household_id, location_id, kind, "
        "display_name, amount, unit, food_id) values "
        "('00000000-0000-4000-8000-0c0000000012', %s, %s, 'food', 'Eggs', 2, 'each', %s)",
        (HOUSEHOLD_ID, FRIDGE, EGGS),
    )
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    omelette = await _recipe("Omelette", (EGGS, 4, "each"))
    await _pre_log(pancakes, TODAY, (OWNER_ID, 1))
    await _pre_log(omelette, TODAY, (OWNER_ID, 1))
    await recipes.cook_recipe(
        ACTOR,
        HOUSEHOLD_ID,
        omelette,
        1,
        members=[recipes.MemberPortion(OWNER_ID, 1)],
        actor_user_id=OWNER_ID,
    )
    assert {
        n["params"]["name"]: (
            n["params"]["recipeName"],
            n["params"]["recipeCount"],
            n["params"]["amounts"],
        )
        for n in await _notices("plan.missing_ingredient")
    } == {"Eggs": ("Pancakes", 1, "2 each"), "Flour": ("Pancakes", 1, "100 g")}


async def test_a_stock_change_tagged_with_the_recipe_that_is_not_a_cook_does_not_hide_the_meal(
    thursday: RealDb,
) -> None:
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    await _pre_log(pancakes, TODAY, (OWNER_ID, 1))
    thursday.execute(
        "insert into public.stock_movements (household_id, food_id, delta, unit, "
        "reason, recipe_id, created_at) values (%s, %s, -2, 'each', 'adjust', %s, %s)",
        (HOUSEHOLD_ID, EGGS, pancakes, THURSDAY),
    )
    assert await _readers_of_missing() == EGGS_AND_FLOUR


async def test_a_cook_of_the_same_recipe_on_another_day_does_not_hide_the_meal(
    thursday: RealDb,
) -> None:
    _stock_one_portion_of_pancakes(thursday)
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    await _pre_log(pancakes, TODAY, (OWNER_ID, 1))
    await _cook_pancakes()
    thursday.execute(
        "update public.stock_movements set created_at = created_at - interval '1 day' "
        "where reason = 'cook'"
    )
    assert await _readers_of_missing() == EGGS_AND_FLOUR


async def test_a_meal_tomorrow_is_still_missing_what_today_s_cook_used_up(
    thursday: RealDb,
) -> None:
    _stock_one_portion_of_pancakes(thursday)
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    await _pre_log(pancakes, TOMORROW, (OWNER_ID, 1))
    await _cook_pancakes()
    assert await _readers_of_missing() == EGGS_AND_FLOUR
    [notice] = [
        n
        for n in await _notices("plan.missing_ingredient")
        if n["params"]["name"] == "Eggs"
    ]
    assert (notice["params"]["plannedOn"], notice["params"]["daysLeft"]) == (
        TOMORROW,
        1,
    )


async def test_cooked_it_on_tomorrows_meal_clears_that_meal_in_every_reader(
    thursday: RealDb,
) -> None:
    """Meal prep: Today's ⋯ Cooked it on tomorrow's pre-logged pancakes takes the
    stock and ticks that meal, so the notice, the add-missing tool, the one-tap Add
    and the Log line do not say it misses what the cook took."""
    _stock_one_portion_of_pancakes(thursday)
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    [meal] = await _pre_log(pancakes, TOMORROW, (OWNER_ID, 1))
    assert await _readers_of_missing() == NOTHING_MISSING
    await _cook_pancakes(meal_id=meal)
    assert await _readers_of_missing() == NOTHING_MISSING


async def test_cooked_it_on_tomorrows_meal_does_not_hide_a_meal_of_the_recipe_today(
    thursday: RealDb,
) -> None:
    """One portion in the fridge, pancakes pre-logged today and tomorrow, and the
    cook is for tomorrow's: today's meal, which nothing cooked, is the one that
    still misses the stock (the cook did not happen on its day)."""
    _stock_one_portion_of_pancakes(thursday)
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    await _pre_log(pancakes, TODAY, (OWNER_ID, 1))
    [tomorrow] = await _pre_log(pancakes, TOMORROW, (OWNER_ID, 1))
    await _cook_pancakes(meal_id=tomorrow)
    assert await _readers_of_missing() == EGGS_AND_FLOUR
    assert {
        n["params"]["name"]: (
            n["params"]["plannedOn"],
            n["params"]["daysLeft"],
            n["params"]["amounts"],
        )
        for n in await _notices("plan.missing_ingredient")
    } == {"Eggs": (TODAY, 0, "2 each"), "Flour": (TODAY, 0, "100 g")}


async def _ate_it_for_owner_and_ada() -> tuple[str, ...]:
    people = [recipes.MemberPortion(OWNER_ID, 1), recipes.MemberPortion(ADA, 1)]
    done = await recipes.cook_recipe(
        ACTOR,
        HOUSEHOLD_ID,
        await _pancakes_id(),
        2,
        members=people,
        actor_user_id=OWNER_ID,
        log=recipes.CookLog(people, "dinner"),
    )
    return done.meal_ids


async def test_ate_it_for_two_people_clears_both_meals_and_names_no_meal_on_the_ledger(
    thursday: RealDb,
) -> None:
    """Ate it logs a dinner for each person now; its cook rows name no meal, so the
    press-day rule ticks both meals."""
    _stock_one_portion_of_pancakes(thursday)
    thursday.execute("update public.fridge_items set amount = amount * 2")
    await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    [first, second] = await _ate_it_for_owner_and_ada()
    assert first != second
    assert thursday.rows(
        "select distinct meal_id::text from public.stock_movements "
        "where reason = 'cook'"
    ) == [(None,)]
    assert await _readers_of_missing() == NOTHING_MISSING


async def test_ate_it_for_people_in_different_zones_clears_each_persons_meal(
    thursday: RealDb,
) -> None:
    """At the Thursday noon instant Ada (Auckland) is already on the 13th while the
    owner is on the 12th: Ate it logs each on their own today, and both read as
    cooked."""
    thursday.execute(
        "insert into public.profiles (user_id, timezone) values (%s, 'Pacific/Auckland') "
        "on conflict (user_id) do update set timezone = excluded.timezone",
        (ADA,),
    )
    _stock_one_portion_of_pancakes(thursday)
    thursday.execute("update public.fridge_items set amount = amount * 2")
    await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    await _ate_it_for_owner_and_ada()
    assert await _readers_of_missing() == NOTHING_MISSING


async def test_cooked_it_on_dinner_leaves_a_lunch_of_the_recipe_that_day_missing(
    thursday: RealDb,
) -> None:
    """Lunch and dinner both hold pancakes today and the fridge has one portion:
    Cooked it on the dinner ticks the dinner only, and the lunch still misses it."""
    _stock_one_portion_of_pancakes(thursday)
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    await _pre_log(pancakes, TODAY, (OWNER_ID, 1), meal_type="lunch")
    [dinner] = await _pre_log(pancakes, TODAY, (OWNER_ID, 1))
    await _cook_pancakes(meal_id=dinner)
    assert await _readers_of_missing() == EGGS_AND_FLOUR
    assert {
        n["params"]["name"]: (n["params"]["recipeCount"], n["params"]["amounts"])
        for n in await _notices("plan.missing_ingredient")
    } == {"Eggs": (1, "2 each"), "Flour": (1, "100 g")}


async def test_cooked_it_on_one_recipe_leaves_another_recipe_that_day_and_slot_missing(
    thursday: RealDb,
) -> None:
    """Pancakes and an omelette are both tomorrow's dinner; Cooked it on the omelette
    takes the household's two eggs and ticks the omelette alone."""
    thursday.execute(
        "insert into public.fridge_items (id, household_id, location_id, kind, "
        "display_name, amount, unit, food_id) values "
        "('00000000-0000-4000-8000-0c0000000012', %s, %s, 'food', 'Eggs', 2, 'each', %s)",
        (HOUSEHOLD_ID, FRIDGE, EGGS),
    )
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    omelette = await _recipe("Omelette", (EGGS, 4, "each"))
    await _pre_log(pancakes, TOMORROW, (OWNER_ID, 1))
    [meal] = await _pre_log(omelette, TOMORROW, (OWNER_ID, 1))
    await recipes.cook_recipe(
        ACTOR,
        HOUSEHOLD_ID,
        omelette,
        1,
        members=[recipes.MemberPortion(OWNER_ID, 1)],
        actor_user_id=OWNER_ID,
        meal_id=meal,
    )
    assert {
        n["params"]["name"]: (
            n["params"]["recipeName"],
            n["params"]["recipeCount"],
            n["params"]["amounts"],
        )
        for n in await _notices("plan.missing_ingredient")
    } == {"Eggs": ("Pancakes", 1, "2 each"), "Flour": ("Pancakes", 1, "100 g")}


def _meal_of_another_household(real: RealDb, recipe_id: str) -> str:
    """A meal of Otto in the other household whose item names this recipe."""
    meal = "00000000-0000-4000-8000-0e00000000a1"
    real.execute(
        "insert into public.meals (id, user_id, description, meal_type, logged_at, "
        "calories) values (%s, %s, 'Pancakes', 'dinner', %s, 300)",
        (meal, OTHER_OWNER_ID, THURSDAY),
    )
    real.execute(
        "insert into public.meal_items (meal_id, user_id, household_id, recipe_id, "
        "label, portions, sort_order) values (%s, %s, %s, %s, 'Pancakes', 1, 0)",
        (meal, OTHER_OWNER_ID, OTHER_HOUSEHOLD_ID, recipe_id),
    )
    return meal


@pytest.mark.parametrize("whose", ["another recipe", "another household", "no meal"])
async def test_a_cook_refuses_a_meal_that_is_not_a_meal_of_this_household_and_recipe(
    thursday: RealDb, whose: str
) -> None:
    _stock_one_portion_of_pancakes(thursday)
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    omelette = await _recipe("Omelette", (EGGS, 4, "each"))
    meals = {
        "another recipe": (await _pre_log(omelette, TOMORROW, (OWNER_ID, 1)))[0],
        "another household": _meal_of_another_household(thursday, pancakes),
        "no meal": "00000000-0000-4000-8000-0e00000000a2",
    }
    with pytest.raises(ApiError) as refused:
        await _cook_pancakes(meal_id=meals[whose])
    assert refused.value.code == "invalid_input"
    assert thursday.rows("select 1 from public.stock_movements") == []
    assert _fridge_amounts(thursday) == [(EGGS, 2.0), (FLOUR, 100.0)]


async def test_a_meal_holds_a_recipe_only_for_the_household_it_was_written_in(
    thursday: RealDb,
) -> None:
    """Row level security already hides another household's meals from a person;
    the check names the household itself, as the owner pool (no policy) reads it."""
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    meal = _meal_of_another_household(thursday, pancakes)
    async with run(SystemActor()) as tx:
        assert await nutrition.meal_holds_recipe(tx, OTHER_HOUSEHOLD_ID, meal, pancakes)
        assert not await nutrition.meal_holds_recipe(tx, HOUSEHOLD_ID, meal, pancakes)


async def test_a_cook_no_longer_ticks_a_meal_once_the_meal_it_named_lost_the_recipe(
    thursday: RealDb,
) -> None:
    """Pancakes are both people's dinner today and Cooked it on the first takes the
    one portion in stock. When that dinner is edited to something that is no longer
    pancakes, the cook was not for pancakes that day, and the second dinner misses
    its stock again."""
    _stock_one_portion_of_pancakes(thursday)
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    [first, _second] = await _pre_log(pancakes, TODAY, (OWNER_ID, 1), (ADA, 1))
    await _cook_pancakes(meal_id=first)
    assert await _readers_of_missing() == NOTHING_MISSING
    thursday.execute(
        "update public.meal_items set recipe_id = null, label = 'Toast' "
        "where meal_id = %s",
        (first,),
    )
    assert await _readers_of_missing() == EGGS_AND_FLOUR


async def test_a_cook_that_named_a_meal_of_a_removed_member_is_read_without_their_day(
    thursday: RealDb,
) -> None:
    """Cooked it on Ada's dinner, which the owner shares. Ada has since left the
    household, so her days are no longer cut (no zone), and the owner's dinner reads
    as the readers do without that cook."""
    _stock_one_portion_of_pancakes(thursday)
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    [adas, _owners] = await _pre_log(pancakes, TODAY, (ADA, 1), (OWNER_ID, 1))
    await _cook_pancakes(meal_id=adas)
    assert await _readers_of_missing() == NOTHING_MISSING
    thursday.execute(
        "delete from public.household_members where household_id = %s and user_id = %s",
        (HOUSEHOLD_ID, ADA),
    )
    assert await _readers_of_missing() == EGGS_AND_FLOUR
    # The owner pool (the notices job) has no row level security to hide Ada's meal.
    swept = await recipes.missing_for_meals(
        SystemActor(), HOUSEHOLD_ID, TODAY, recipes.shift_day(TODAY, 2)
    )
    assert sorted(m.display_name for m in swept) == ["Eggs", "Flour"]


def _fridge_amounts(real: RealDb) -> list[tuple[Any, ...]]:
    return real.rows(
        "select food_id::text, amount::float8 from public.fridge_items order by 1"
    )


async def test_a_cook_counts_on_the_meal_owner_s_own_day_not_the_utc_day(
    thursday: RealDb,
) -> None:
    """Ada in Auckland cooks at 12:00Z on the 12th: for her it is 01:00 on the 13th,
    the day of her dinner, though the UTC day (and the household's Honolulu day) is
    the 12th."""
    thursday.execute(
        "insert into public.profiles (user_id, timezone) values (%s, 'Pacific/Auckland') "
        "on conflict (user_id) do update set timezone = excluded.timezone",
        (ADA,),
    )
    _stock_one_portion_of_pancakes(thursday)
    pancakes = await _recipe("Pancakes", (FLOUR, 200, "g"), (EGGS, 4, "each"))
    await _pre_log(pancakes, TOMORROW, (ADA, 1))
    await recipes.cook_recipe(
        ACTOR,
        HOUSEHOLD_ID,
        pancakes,
        1,
        members=[recipes.MemberPortion(ADA, 1)],
        actor_user_id=ADA,
    )
    assert await _notices("plan.missing_ingredient", TODAY, "Pacific/Honolulu") == []


async def test_the_add_missing_default_window_opens_on_a_member_s_own_today(
    thursday: RealDb,
) -> None:
    """The household is on the 13th, Ada on her 12th with a dinner tonight: the
    notice names the eggs, and the tool with no from or to lists them and adds them
    (it is not left with a window that starts on the household's 13th)."""
    _ada_in_honolulu(thursday)
    thursday.execute(
        "insert into public.profiles (user_id, timezone) values (%s, 'Pacific/Auckland') "
        "on conflict (user_id) do update set timezone = excluded.timezone",
        (OWNER_ID,),
    )
    pancakes = await _recipe("Pancakes", (EGGS, 4, "each"))
    await _pre_log(pancakes, TODAY, (ADA, 1))
    [notice] = await _notices(
        "plan.missing_ingredient", "2026-11-13", "Pacific/Auckland"
    )
    assert notice["subject"]["id"] == EGGS
    text, preview = await recipes.add_missing_read(
        ACTOR, HOUSEHOLD_ID, None, None, None, True
    )
    assert [m["display_name"] for m in preview["missing"]] == ["Eggs"]
    assert text.startswith("Missing for the recipe meals on 2026-11-13")
    _, added = await recipes.add_missing_read(
        ACTOR, HOUSEHOLD_ID, None, None, None, False
    )
    assert [a["display_name"] for a in added["added"]] == ["Eggs"]


async def test_a_member_ahead_of_the_household_reads_their_dinner_tonight_as_today(
    thursday: RealDb,
) -> None:
    """The household is in Honolulu on the 12th, Ada in Auckland on her 13th: her
    dinner on her own 13th is tonight for her, so the notice says today."""
    thursday.execute(
        "insert into public.profiles (user_id, timezone) values (%s, 'Pacific/Auckland') "
        "on conflict (user_id) do update set timezone = excluded.timezone",
        (ADA,),
    )
    pancakes = await _recipe("Pancakes", (EGGS, 4, "each"))
    await _pre_log(pancakes, TOMORROW, (ADA, 1))
    [notice] = await recipes.open_plan_notices(
        ACTOR, HOUSEHOLD_ID, TODAY, "Pacific/Honolulu"
    )
    assert (notice.params["plannedOn"], notice.params["daysLeft"]) == (TOMORROW, 0)
    assert recipes.plan_missing_sentence(notice) == (
        "Eggs, 2 each, missing for Pancakes, today"
    )


@pytest.mark.parametrize("base", [False, True], ids=["own version", "base recipe"])
async def test_a_meal_two_members_share_reads_as_today_when_it_is_tonight_for_either(
    thursday: RealDb, base: bool
) -> None:
    """The household is in Honolulu on the 12th. Ada (Auckland, on her 13th) and Max
    (Honolulu, on his 12th) both have pancakes on the 13th, each on their own version
    or both on the base recipe: tonight for Ada and tomorrow for Max, so it reads as
    today whichever meal comes first."""
    for who, zone in ((ADA, "Pacific/Auckland"), (MAX, "Pacific/Honolulu")):
        thursday.execute(
            "insert into public.profiles (user_id, timezone) values (%s, %s) "
            "on conflict (user_id) do update set timezone = excluded.timezone",
            (who, zone),
        )
    pancakes = await _recipe("Pancakes", (EGGS, 4, "each"))
    await _pre_log(pancakes, TOMORROW, (ADA, 1), (MAX, 1))
    if base:
        thursday.execute(
            "update public.meal_items set recipe_version = 'base' where recipe_id = %s",
            (pancakes,),
        )
    [notice] = await recipes.open_plan_notices(
        ACTOR, HOUSEHOLD_ID, TODAY, "Pacific/Honolulu"
    )
    assert (notice.params["amounts"], notice.params["daysLeft"]) == ("4 each", 0)
