"""The notices domain against real Postgres and against TypeScript: the sync a
read runs, the notifications sweep, who may do what to a row, and the rows each
server writes reading back the same in the other (twin-database tests).

Milk in the fridge that expires in two days is a ``fridge.expiring`` condition: one
``food_expiring`` row for each member it reaches.
"""

from pathlib import Path
from typing import Any

import pytest

from foodable_api.core import dismissals
from foodable_api.core.actor import SystemActor, UserActor
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.clock import PARITY_NOW_ENV
from foodable_api.core.db import run
from foodable_api.core.errors import ApiError
from foodable_api.domains.kitchen.service import Item, Movement
from foodable_api.domains.notices import jobs, service
from foodable_api.domains.notices import repository as repo
from foodable_api.domains.settings import service as settings
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    served,
)
from tests.domains.kitchen.conftest import FRIDGE, MILK, ts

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
