"""core/guard.py: the destructive guard and undo, against real Postgres.

Ports of ``domain/agent-actions.test.ts`` and ``db/agent-actions.test.ts``: who may
delete (the household's switch, the role, the person's own switch), what is recorded
(before-images, after-images, the stock ledger), that nothing is recorded when nothing
changed, that notifications go out only after the commit, and what an undo puts back
and refuses, run as the member the agent acted as.
"""

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from foodable_api.core import clock, db, guard, recipe_follow
from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.clock import PARITY_IDS_ENV, PARITY_NOW_ENV
from foodable_api.core.guard import (
    AGENT_ACTIONS_OFF_TEXT,
    AGENT_PERSON_OFF_TEXT,
    AGENT_SNAPSHOT_TABLES,
    AGENT_TABLES,
    AGENT_UNDO_HINT,
    NOT_UNDOABLE_TEXT,
    UNDO_TEXTS,
    AgentActionsDisabledError,
    Change,
    Conflict,
    DestructiveWrite,
    Done,
    GuardActor,
    KeysChange,
    RecipeCheckUnavailableError,
    Refused,
    SnapshotRecorder,
    ToolCaller,
    ValueChange,
    changed_columns,
    describe_undo_conflict,
    list_agent_actions,
    order_for_undo,
    parse_snapshot,
    purge_expired_snapshots,
    restore_patch,
    run_destructive,
    undo_agent_action,
    with_agent_action,
)
from foodable_api.core.ids import PARITY_ID_NAMESPACE, set_parity_call
from foodable_api.core.notify import NotificationEvent, Notify
from foodable_api.core.permissions import TOOL_ACTIONS
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    seed_household,
)
from tests.support import ts_recorded

STORE_ID = "00000000-0000-4000-8000-030000000001"
SECTION_ID = "00000000-0000-4000-8000-030000000002"
FOOD_ID = "00000000-0000-4000-8000-030000000003"
LOCATION_ID = "00000000-0000-4000-8000-030000000004"
HOUR = timedelta(hours=1)


def text_of(result: Refused) -> str:
    content = result.result.content[0]
    return str(getattr(content, "text", ""))


@pytest.fixture
def kitchen(real_db: RealDb) -> RealDb:
    """The household with a store, a section, a food and a fridge location, every
    member's own switch On and the household's switch at its default (On)."""
    seed_household(real_db)
    real_db.execute("update public.household_members set agents_can_delete = true")
    real_db.execute(
        "insert into public.grocery_stores (id, household_id, name) values (%s, %s, 'Main')",
        (STORE_ID, HOUSEHOLD_ID),
    )
    real_db.execute(
        "insert into public.grocery_sections (id, household_id, store_id, name) "
        "values (%s, %s, %s, 'Produce')",
        (SECTION_ID, HOUSEHOLD_ID, STORE_ID),
    )
    real_db.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name) "
        "values (%s, %s, 'food', 'Milk', 'milk')",
        (FOOD_ID, HOUSEHOLD_ID),
    )
    real_db.execute(
        "insert into public.fridge_locations (id, household_id, name) "
        "values (%s, %s, 'Fridge')",
        (LOCATION_ID, HOUSEHOLD_ID),
    )
    return real_db


def add_line(real: RealDb, name: str = "Milk", amount: float = 1) -> str:
    line_id = str(uuid.uuid4())
    real.execute(
        "insert into public.grocery_lines (id, household_id, store_id, section_id, "
        "kind, display_name, amount, unit, food_id) "
        "values (%s, %s, %s, %s, 'food', %s, %s, 'L', %s)",
        (line_id, HOUSEHOLD_ID, STORE_ID, SECTION_ID, name, amount, FOOD_ID),
    )
    return line_id


def add_item(real: RealDb, amount: float = 2, *, movement: bool = True) -> str:
    """A fridge item, with its purchase movement so the ledger matches."""
    item_id = str(uuid.uuid4())
    real.execute(
        "insert into public.fridge_items (id, household_id, location_id, kind, "
        "display_name, amount, unit, food_id) "
        "values (%s, %s, %s, 'food', 'Milk', %s, 'L', %s)",
        (item_id, HOUSEHOLD_ID, LOCATION_ID, amount, FOOD_ID),
    )
    if movement:
        real.execute(
            "insert into public.stock_movements (household_id, food_id, fridge_item_id, "
            "delta, unit, reason, created_at) "
            "values (%s, %s, %s, %s, 'L', 'purchase', now() - interval '1 hour')",
            (HOUSEHOLD_ID, FOOD_ID, item_id, amount),
        )
    return item_id


def ledger_total(real: RealDb) -> float:
    return float(
        real.scalar(
            "select coalesce(sum(delta), 0) from public.stock_movements "
            "where food_id = %s",
            (FOOD_ID,),
        )
    )


def stock_total(real: RealDb) -> float:
    return float(
        real.scalar(
            "select coalesce(sum(amount), 0) from public.fridge_items where food_id = %s",
            (FOOD_ID,),
        )
    )


def actor_for(person: str, role: str, *, token: bool = False) -> GuardActor:
    return GuardActor(
        household_id=HOUSEHOLD_ID,
        member_id=None if token else person,
        connection="household token" if token else "Claude",
        person_id=person,
        role=role,
    )


OWNER = actor_for(OWNER_ID, "owner")
MEMBER = actor_for(MEMBER_ID, "member")


def delete_line_write(line_id: str) -> Callable[[SnapshotRecorder], Awaitable[str]]:
    async def write(rec: SnapshotRecorder) -> str:
        await rec.capture_by_ids("grocery_lines", [line_id], "deleted")
        await rec.tx.execute(
            "delete from public.grocery_lines where id = %s", (line_id,)
        )
        return "done"

    return write


def stored_action(real: RealDb, action_id: str) -> dict[str, Any]:
    row = real.rows(
        "select row_to_json(a) from public.agent_actions a where id = %s", (action_id,)
    )
    return row[0][0]


def action_count(real: RealDb) -> int:
    return int(real.scalar("select count(*) from public.agent_actions"))


def lines(real: RealDb) -> list[str]:
    return [
        r[0]
        for r in real.rows(
            "select display_name from public.grocery_lines order by display_name"
        )
    ]


# ---------------------------------------------------------------------------
# Recording


async def test_records_the_change_and_its_snapshot_with_a_24_hour_window(
    kitchen: RealDb,
) -> None:
    line = add_line(kitchen)
    now = datetime(2026, 12, 1, 10, 0, 0, 123456, tzinfo=UTC)
    result, entry = await with_agent_action(
        MEMBER, "delete_grocery_line", "Deleted Milk", delete_line_write(line), now=now
    )
    assert result == "done"
    assert lines(kitchen) == []
    assert entry.can_undo is True
    assert entry.created_at == "2026-12-01T10:00:00.123Z"
    assert entry.undo_expires_at == "2026-12-02T10:00:00.123Z"
    stored = stored_action(kitchen, entry.id)
    assert stored["member_id"] == MEMBER_ID
    assert stored["connection"] == "Claude"
    assert stored["tool"] == "delete_grocery_line"
    assert stored["summary"] == "Deleted Milk"
    assert stored["destructive"] is True
    assert stored["undoable"] is True
    # Stored as a jsonb object, not as a string, in the TypeScript shape.
    assert (
        kitchen.scalar(
            "select jsonb_typeof(snapshot) from public.agent_actions where id = %s",
            (entry.id,),
        )
        == "object"
    )
    snapshot = stored["snapshot"]
    assert snapshot["v"] == 1
    assert [(c["table"], c["op"], c["row"]["id"]) for c in snapshot["changes"]] == [
        ("grocery_lines", "deleted", line)
    ]
    assert snapshot["changes"][0]["row"]["display_name"] == "Milk"
    assert "ledger" not in snapshot


async def test_a_household_token_action_has_no_member(kitchen: RealDb) -> None:
    line = add_line(kitchen)
    _, entry = await with_agent_action(
        actor_for(OWNER_ID, "owner", token=True),
        "delete_grocery_line",
        "Deleted Milk",
        delete_line_write(line),
    )
    stored = stored_action(kitchen, entry.id)
    assert stored["member_id"] is None
    assert stored["connection"] == "household token"


async def test_a_write_that_raises_records_nothing_and_leaves_no_partial_write(
    kitchen: RealDb,
) -> None:
    line = add_line(kitchen)

    async def write(rec: SnapshotRecorder) -> None:
        await delete_line_write(line)(rec)
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await with_agent_action(MEMBER, "delete_grocery_line", "x", write)
    assert lines(kitchen) == ["Milk"]
    assert action_count(kitchen) == 0


async def test_an_action_that_recorded_no_rows_is_kept_but_cannot_be_undone(
    kitchen: RealDb,
) -> None:
    async def write(rec: SnapshotRecorder) -> None:
        return None

    _, entry = await with_agent_action(MEMBER, "delete_grocery_line", "  ", write)
    stored = stored_action(kitchen, entry.id)
    assert stored["snapshot"] is None
    assert stored["undoable"] is False
    # An empty summary falls back to the tool's name.
    assert stored["summary"] == "delete_grocery_line"
    assert entry.can_undo is False


async def test_undoable_false_keeps_the_entry_without_a_snapshot(
    kitchen: RealDb,
) -> None:
    line = add_line(kitchen)
    _, entry = await with_agent_action(
        MEMBER, "delete_grocery_line", "x", delete_line_write(line), undoable=False
    )
    assert stored_action(kitchen, entry.id)["snapshot"] is None
    assert entry.can_undo is False


async def test_only_tables_on_the_list_can_be_recorded(kitchen: RealDb) -> None:
    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("recipe_favourites", ["x"], "deleted")

    with pytest.raises(TypeError, match="recipe_favourites is not an undoable table"):
        await with_agent_action(MEMBER, "delete_grocery_line", "x", write)
    assert action_count(kitchen) == 0


async def test_the_summary_is_trimmed_and_cut_to_300_characters(
    kitchen: RealDb,
) -> None:
    line = add_line(kitchen)
    _, entry = await with_agent_action(
        MEMBER,
        "delete_grocery_line",
        lambda _: "  " + "x" * 400,
        delete_line_write(line),
    )
    assert entry.summary == "x" * 300


@pytest.mark.parametrize(
    ("summary", "stored"),
    [
        # 300 UTF-16 units cut the milk emoji in half: TS keeps the lone high
        # surrogate, which Bun.sql writes as U+FFFD (checked against Postgres).
        ("x" * 299 + "\U0001f95b" + "y", "x" * 299 + "\ufffd"),
        ("x" * 298 + "\U0001f95b" + "y", "x" * 298 + "\U0001f95b"),
        # JS trim takes U+FEFF and keeps U+001F; Python's strip does the opposite.
        ("\ufeff Soup \x1f", "Soup \x1f"),
    ],
)
async def test_the_summary_is_cut_as_typescript_cuts_and_stores_it(
    kitchen: RealDb, summary: str, stored: str
) -> None:
    line = add_line(kitchen)
    _, entry = await with_agent_action(
        MEMBER, "delete_grocery_line", summary, delete_line_write(line)
    )
    assert stored_action(kitchen, entry.id)["summary"] == stored
    assert entry.summary == stored


# ---------------------------------------------------------------------------
# Who may delete


@pytest.mark.parametrize(
    ("person", "role"),
    [(OWNER_ID, "owner"), (ADMIN_ID, "admin"), (MEMBER_ID, "member")],
)
async def test_each_role_is_allowed_with_its_own_switch_on(
    kitchen: RealDb, person: str, role: str
) -> None:
    line = add_line(kitchen)
    _, entry = await with_agent_action(
        actor_for(person, role), "delete_grocery_line", "x", delete_line_write(line)
    )
    assert entry.can_undo is True


@pytest.mark.parametrize(
    ("person", "role"),
    [(OWNER_ID, "owner"), (ADMIN_ID, "admin"), (MEMBER_ID, "member")],
)
async def test_the_person_s_own_switch_off_refuses_and_writes_nothing(
    kitchen: RealDb, person: str, role: str
) -> None:
    line = add_line(kitchen)
    kitchen.execute(
        "update public.household_members set agents_can_delete = false where user_id = %s",
        (person,),
    )
    with pytest.raises(AgentActionsDisabledError) as refused:
        await with_agent_action(
            actor_for(person, role), "delete_grocery_line", "x", delete_line_write(line)
        )
    assert refused.value.reason == "person_off"
    assert "Your agents can delete is Off" in str(refused.value)
    assert lines(kitchen) == ["Milk"]
    assert action_count(kitchen) == 0


@pytest.mark.parametrize(
    ("person", "role"),
    [(OWNER_ID, "owner"), (ADMIN_ID, "admin"), (MEMBER_ID, "member")],
)
async def test_the_household_off_refuses_every_role_and_is_the_cause_named(
    kitchen: RealDb, person: str, role: str
) -> None:
    add_line(kitchen)
    kitchen.execute(
        "update public.households set household_preferences = "
        "household_preferences || '{\"agents.destructive_allowed\": false}'::jsonb"
    )
    # With the person's own switch off as well, the household's off is named.
    kitchen.execute(
        "update public.household_members set agents_can_delete = false where user_id = %s",
        (person,),
    )
    ran = False

    async def write(rec: SnapshotRecorder) -> None:
        nonlocal ran
        ran = True

    with pytest.raises(AgentActionsDisabledError) as refused:
        await with_agent_action(
            actor_for(person, role), "delete_grocery_line", "x", write
        )
    assert refused.value.reason == "household_off"
    assert ran is False
    assert lines(kitchen) == ["Milk"]


async def test_a_member_is_refused_an_admin_only_action_even_with_the_switch_on(
    kitchen: RealDb,
) -> None:
    ran: list[str] = []

    async def write(rec: SnapshotRecorder) -> None:
        ran.append("x")

    with pytest.raises(AgentActionsDisabledError) as refused:
        await with_agent_action(MEMBER, "delete_store", "x", write)
    assert refused.value.reason == "not_permitted"
    assert str(refused.value) == (
        "An agent can do no more than the person it acts for can in the app. "
        "Only the household owner or an admin can do that. Nothing was changed. "
        "Tell the person to make this change in the app, or to ask the household "
        "owner or an admin."
    )
    await with_agent_action(actor_for(ADMIN_ID, "admin"), "delete_store", "x", write)
    await with_agent_action(OWNER, "delete_store", "x", write)
    assert ran == ["x", "x"]


async def test_an_unmapped_tool_is_refused_rather_than_allowed(kitchen: RealDb) -> None:
    async def write(rec: SnapshotRecorder) -> None:
        return None

    with pytest.raises(AgentActionsDisabledError) as refused:
        await with_agent_action(OWNER, "drop_everything", "x", write)
    assert refused.value.reason == "not_permitted"
    assert "That tool has no permission rule." in str(refused.value)


async def test_a_person_who_is_not_a_member_has_no_switch_and_is_refused(
    kitchen: RealDb,
) -> None:
    async def write(rec: SnapshotRecorder) -> None:
        return None

    stranger = GuardActor(
        HOUSEHOLD_ID, MEMBER_ID, "Claude", str(uuid.uuid4()), "member"
    )
    with pytest.raises(AgentActionsDisabledError) as refused:
        await with_agent_action(stranger, "delete_grocery_line", "x", write)
    assert refused.value.reason == "person_off"


async def test_every_guarded_tool_has_a_permission_rule() -> None:
    assert len(TOOL_ACTIONS) == 27


# ---------------------------------------------------------------------------
# run_destructive: the tool-facing guard


def deleting(line_id: str, *, changed: bool = True, events: int = 0) -> Any:
    async def write(
        rec: SnapshotRecorder, household_id: str, notify: Notify
    ) -> DestructiveWrite[str]:
        assert household_id == HOUSEHOLD_ID
        if changed:
            await rec.capture_by_ids("grocery_lines", [line_id], "deleted")
            await rec.tx.execute(
                "delete from public.grocery_lines where id = %s", (line_id,)
            )
        for _ in range(events):
            await notify(
                NotificationEvent(
                    kind="recipe_changes",
                    payload={"name": "Soup"},
                    subject_kind="recipe",
                )
            )
        return DestructiveWrite("value", "Deleted Milk", changed=changed)

    return write


def notification_count(real: RealDb) -> int:
    return int(real.scalar("select count(*) from public.notifications"))


def enable_recipe_changes(real: RealDb) -> None:
    real.execute(
        "insert into public.notification_prefs (household_id, user_id, kind, enabled) "
        "select household_id, user_id, 'recipe_changes', true "
        "from public.household_members where household_id = %s",
        (HOUSEHOLD_ID,),
    )


async def test_run_destructive_writes_records_and_says_it_can_be_undone(
    kitchen: RealDb,
) -> None:
    line = add_line(kitchen)
    out = await run_destructive(
        ToolCaller(UserActor(MEMBER_ID, HOUSEHOLD_ID), client="Claude"),
        "delete_grocery_line",
        deleting(line),
    )
    assert out == Done("value", AGENT_UNDO_HINT)
    stored = kitchen.rows(
        "select member_id::text, connection from public.agent_actions"
    )
    assert stored == [(MEMBER_ID, "Claude")]


async def test_run_destructive_names_the_household_token_and_acts_for_the_owner(
    kitchen: RealDb,
) -> None:
    line = add_line(kitchen)
    kitchen.execute(
        "update public.household_members set agents_can_delete = false where user_id = %s",
        (OWNER_ID,),
    )
    caller = ToolCaller(HouseholdActor(HOUSEHOLD_ID))
    out = await run_destructive(caller, "delete_grocery_line", deleting(line))
    # The household token is the owner: the owner's own switch decides.
    assert isinstance(out, Refused)
    assert text_of(out) == AGENT_PERSON_OFF_TEXT
    kitchen.execute(
        "update public.household_members set agents_can_delete = true where user_id = %s",
        (OWNER_ID,),
    )
    assert isinstance(
        await run_destructive(caller, "delete_grocery_line", deleting(line)), Done
    )
    assert kitchen.rows("select member_id, connection from public.agent_actions") == [
        (None, "household token")
    ]


async def test_run_destructive_refusals_are_the_tool_s_error_result(
    kitchen: RealDb,
) -> None:
    line = add_line(kitchen)
    kitchen.execute(
        "update public.households set household_preferences = "
        "'{\"agents.destructive_allowed\": false}'::jsonb"
    )
    out = await run_destructive(
        ToolCaller(UserActor(OWNER_ID, HOUSEHOLD_ID)),
        "delete_grocery_line",
        deleting(line),
    )
    assert isinstance(out, Refused)
    assert out.result.is_error is True
    assert text_of(out) == AGENT_ACTIONS_OFF_TEXT
    assert lines(kitchen) == ["Milk"]


async def test_a_write_aimed_at_someone_else_is_refused_by_name(
    kitchen: RealDb,
) -> None:
    line = add_line(kitchen)
    out = await run_destructive(
        ToolCaller(UserActor(MEMBER_ID, HOUSEHOLD_ID)),
        "delete_meal",
        deleting(line),
        target=ADMIN_ID.upper(),
    )
    assert isinstance(out, Refused)
    assert text_of(out) == (
        "An agent can only add, change or delete the entries of the person it acts for. "
        "Nothing was changed. Ask Ada to do it, or their agent."
    )
    # The same person in another letter case is the person.
    same = await run_destructive(
        ToolCaller(UserActor(MEMBER_ID, HOUSEHOLD_ID)),
        "delete_grocery_line",
        deleting(line),
        target=MEMBER_ID.upper(),
    )
    assert isinstance(same, Done)


async def test_the_shared_connection_says_whose_entries_it_writes(
    kitchen: RealDb,
) -> None:
    out = await run_destructive(
        ToolCaller(HouseholdActor(HOUSEHOLD_ID)),
        "delete_meal",
        deleting(add_line(kitchen)),
        target=MEMBER_ID,
    )
    assert isinstance(out, Refused)
    assert text_of(out).endswith(
        "Ask Max to do it, or their agent. On the household's shared connection that "
        "person is the household owner."
    )


async def test_others_action_lets_the_owner_reach_someone_else(kitchen: RealDb) -> None:
    out = await run_destructive(
        ToolCaller(UserActor(OWNER_ID, HOUSEHOLD_ID)),
        "clear_recipe_variant",
        deleting(add_line(kitchen)),
        target=MEMBER_ID,
        others_action="recipe.edit_person",
    )
    assert isinstance(out, Done)
    # A member may not.
    refused = await run_destructive(
        ToolCaller(UserActor(MEMBER_ID, HOUSEHOLD_ID)),
        "clear_recipe_variant",
        deleting(add_line(kitchen, "Eggs")),
        target=ADMIN_ID,
        others_action="recipe.edit_person",
    )
    assert isinstance(refused, Refused)


async def test_no_record_and_no_undo_sentence_when_nothing_changed(
    kitchen: RealDb,
) -> None:
    enable_recipe_changes(kitchen)
    out = await run_destructive(
        ToolCaller(UserActor(MEMBER_ID, HOUSEHOLD_ID)),
        "delete_grocery_line",
        deleting(str(uuid.uuid4()), changed=False, events=1),
    )
    assert out == Done("value", "")
    assert action_count(kitchen) == 0
    assert notification_count(kitchen) == 0


async def test_notifications_go_out_only_after_the_commit(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    enable_recipe_changes(kitchen)
    line = add_line(kitchen)
    seen_during_write: list[int] = []
    # At delivery: is a run() still open, and is the action visible from another
    # connection (committed)? Counting notifications from outside alone cannot tell a
    # flush inside the guard's transaction from one after it.
    at_delivery: list[tuple[bool, int]] = []
    deliver_for = guard.notifier_for

    def watched(actor: Any, household_id: str, user_id: str | None) -> Notify:
        deliver = deliver_for(actor, household_id, user_id)

        async def notify(event: NotificationEvent) -> None:
            at_delivery.append((db.in_transaction(), action_count(kitchen)))
            await deliver(event)

        return notify

    monkeypatch.setattr(guard, "notifier_for", watched)

    async def write(
        rec: SnapshotRecorder, household_id: str, notify: Notify
    ) -> DestructiveWrite[None]:
        await rec.capture_by_ids("grocery_lines", [line], "deleted")
        await rec.tx.execute("delete from public.grocery_lines where id = %s", (line,))
        await notify(NotificationEvent(kind="recipe_changes", payload={"name": "Soup"}))
        # Queued, not sent: nothing is written while the transaction is open.
        seen_during_write.append(notification_count(kitchen))
        return DestructiveWrite(None, "Deleted Milk")

    out = await run_destructive(
        ToolCaller(UserActor(MEMBER_ID, HOUSEHOLD_ID)), "delete_grocery_line", write
    )
    assert isinstance(out, Done)
    assert seen_during_write == [0]
    assert at_delivery == [(False, 1)]
    # Everyone but the person the agent acted for.
    assert sorted(
        r[0]
        for r in kitchen.rows(
            "select recipient_user_id::text from public.notifications "
            "where kind = 'recipe_changes'"
        )
    ) == sorted([OWNER_ID, ADMIN_ID])


async def test_ids_and_times_come_from_the_seams_so_a_parity_replay_matches_ts(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a parity run the action, the event key and each notification take the
    call's ids in the order TS's runDestructive makes them (the action after the
    write, then fanOutEvent's key, then one id per recipient), at the frozen instant."""
    enable_recipe_changes(kitchen)
    line = add_line(kitchen)
    monkeypatch.setenv(PARITY_IDS_ENV, "1")
    monkeypatch.setenv(PARITY_NOW_ENV, "2026-11-30T09:00:00.000Z")
    set_parity_call(41)

    def parity(n: int) -> str:
        return str(uuid.uuid5(uuid.UUID(PARITY_ID_NAMESPACE), f"41#{n}"))

    try:
        out = await run_destructive(
            ToolCaller(UserActor(MEMBER_ID, HOUSEHOLD_ID)),
            "delete_grocery_line",
            deleting(line, events=1),
        )
        assert isinstance(out, Done)
        assert kitchen.rows(
            "select created_at = '2026-11-30T09:00:00Z', "
            "undo_expires_at = '2026-12-01T09:00:00Z' "
            "from public.agent_actions where id = %s",
            (parity(0),),
        ) == [(True, True)]
        assert kitchen.rows(
            "select notice_key, id::text, created_at = '2026-11-30T09:00:00Z' "
            "from public.notifications order by id"
        ) == sorted(
            [
                (f"event:{parity(1)}", parity(2), True),
                (f"event:{parity(1)}", parity(3), True),
            ],
            key=lambda row: row[1],
        )
        assert (await undo_now(parity(0))).status == "undone"
        assert kitchen.scalar(
            "select undone_at = '2026-11-30T09:00:00Z' from public.agent_actions"
        )
    finally:
        set_parity_call(0)


async def test_a_refused_or_failed_write_sends_no_notification(kitchen: RealDb) -> None:
    enable_recipe_changes(kitchen)
    line = add_line(kitchen)

    async def failing(
        rec: SnapshotRecorder, household_id: str, notify: Notify
    ) -> DestructiveWrite[None]:
        await notify(NotificationEvent(kind="recipe_changes"))
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await run_destructive(
            ToolCaller(UserActor(MEMBER_ID, HOUSEHOLD_ID)),
            "delete_grocery_line",
            failing,
        )
    kitchen.execute(
        "update public.household_members set agents_can_delete = false where user_id = %s",
        (MEMBER_ID,),
    )
    refused = await run_destructive(
        ToolCaller(UserActor(MEMBER_ID, HOUSEHOLD_ID)),
        "delete_grocery_line",
        deleting(line, events=1),
    )
    assert isinstance(refused, Refused)
    assert notification_count(kitchen) == 0


async def test_a_person_with_no_household_is_not_a_member(kitchen: RealDb) -> None:
    from tests.core.conftest import LONER_ID

    with pytest.raises(RuntimeError, match="not a household member"):
        await run_destructive(
            ToolCaller(UserActor(LONER_ID, None)), "delete_grocery_line", deleting("x")
        )


# ---------------------------------------------------------------------------
# Undo


async def undo_now(
    action_id: str, user_id: str = OWNER_ID, **kw: Any
) -> guard.UndoResult:
    return await undo_agent_action(HOUSEHOLD_ID, user_id, action_id, **kw)


async def test_undo_puts_deleted_rows_back_with_the_same_ids_and_values(
    kitchen: RealDb,
) -> None:
    line = add_line(kitchen, amount=2.5)
    before = kitchen.rows(
        "select row_to_json(g)::text from public.grocery_lines g where id = %s", (line,)
    )
    _, entry = await with_agent_action(
        MEMBER, "delete_grocery_line", "Deleted Milk", delete_line_write(line)
    )
    out = await undo_now(entry.id)
    assert out == guard.UndoResult("undone", "Undone: Deleted Milk")
    after = kitchen.rows(
        "select row_to_json(g)::text from public.grocery_lines g where id = %s", (line,)
    )
    assert after == before
    assert stored_action(kitchen, entry.id)["undone_by"] == OWNER_ID


async def test_undo_puts_an_updated_row_back_and_removes_an_inserted_one(
    kitchen: RealDb,
) -> None:
    line = add_line(kitchen)
    new_id = str(uuid.uuid4())

    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("grocery_lines", [line], "updated")
        await rec.tx.execute(
            "update public.grocery_lines set display_name = 'Oat milk', amount = 3 "
            "where id = %s",
            (line,),
        )
        await rec.tx.execute(
            "insert into public.grocery_lines (id, household_id, store_id, section_id, "
            "kind, display_name, amount, unit, food_id) "
            "values (%s, %s, %s, %s, 'food', 'Eggs', 1, 'each', %s)",
            (new_id, HOUSEHOLD_ID, STORE_ID, SECTION_ID, FOOD_ID),
        )
        rec.inserted("grocery_lines", [new_id])

    _, entry = await with_agent_action(MEMBER, "update_grocery_line", "x", write)
    assert lines(kitchen) == ["Eggs", "Oat milk"]
    assert (await undo_now(entry.id)).status == "undone"
    assert lines(kitchen) == ["Milk"]
    assert float(kitchen.scalar("select amount from public.grocery_lines")) == 1


def probe_who_inserts(real: RealDb, table: str) -> None:
    """Records, per row inserted into ``table``, the ``request.jwt.claim.sub`` the
    insert ran as (``''`` for the household, which has no person)."""
    real.execute("create table if not exists public.undo_probe (sub text)")
    real.execute("grant insert, select on public.undo_probe to foodable_app")
    real.execute(
        "create or replace function public.undo_probe_fn() returns trigger "
        "language plpgsql as $f$ begin insert into public.undo_probe values "
        "(coalesce(current_setting('request.jwt.claim.sub', true), 'unset')); "
        "return new; end $f$"
    )
    real.execute(
        f"create trigger undo_probe_trg after insert on public.{table} "
        "for each row execute function public.undo_probe_fn()"
    )


async def test_the_put_back_runs_as_the_member_the_agent_acted_as(
    kitchen: RealDb,
) -> None:
    """An owner undoing a member's deleted meal: meals are "your own rows", so the
    put-back must run as the member, whoever clicks Undo. Row level security lets the
    owner write the member's meal too, so the identity is read off the insert itself."""
    probe_who_inserts(kitchen, "meals")
    meal = str(uuid.uuid4())
    kitchen.execute(
        "insert into public.meals (id, user_id, description) values (%s, %s, 'Soup')",
        (meal, MEMBER_ID),
    )

    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("meals", [meal], "deleted")
        await rec.tx.execute("delete from public.meals where id = %s", (meal,))

    _, entry = await with_agent_action(MEMBER, "delete_meal", "Deleted Soup", write)
    assert kitchen.scalar("select count(*) from public.meals") == 0
    kitchen.execute("delete from public.undo_probe")
    assert (await undo_now(entry.id, OWNER_ID)).status == "undone"
    assert kitchen.rows("select user_id::text from public.meals") == [(MEMBER_ID,)]
    assert kitchen.rows("select sub from public.undo_probe") == [(MEMBER_ID,)]


async def test_the_put_back_runs_as_the_household_for_a_household_token_action(
    kitchen: RealDb,
) -> None:
    probe_who_inserts(kitchen, "grocery_lines")
    by_member = add_line(kitchen, "Milk")
    by_token = add_line(kitchen, "Eggs")
    _, member_entry = await with_agent_action(
        MEMBER, "delete_grocery_line", "x", delete_line_write(by_member)
    )
    _, token_entry = await with_agent_action(
        actor_for(OWNER_ID, "owner", token=True),
        "delete_grocery_line",
        "x",
        delete_line_write(by_token),
    )
    kitchen.execute("delete from public.undo_probe")
    assert (await undo_now(member_entry.id)).status == "undone"
    assert kitchen.rows("select sub from public.undo_probe") == [(MEMBER_ID,)]
    kitchen.execute("delete from public.undo_probe")
    assert (await undo_now(token_entry.id)).status == "undone"
    assert kitchen.rows("select sub from public.undo_probe") == [("",)]


async def test_a_table_that_refuses_this_account_is_a_conflict_in_plain_words(
    kitchen: RealDb,
) -> None:
    line = add_line(kitchen)
    _, entry = await with_agent_action(
        MEMBER, "delete_grocery_line", "x", delete_line_write(line)
    )
    kitchen.execute(
        "create policy undo_deny on public.grocery_lines as restrictive "
        "for insert to foodable_app with check (false)"
    )
    out = await undo_now(entry.id)
    assert out == guard.UndoResult(
        "conflict",
        "The grocery line Milk can't be put back from here: the database doesn't let "
        "this account write it.",
    )
    assert stored_action(kitchen, entry.id)["undone_at"] is None
    kitchen.execute("drop policy undo_deny on public.grocery_lines")
    assert (await undo_now(entry.id)).status == "undone"


async def test_a_taken_name_refuses_the_undo_and_changes_nothing(
    kitchen: RealDb,
) -> None:
    store = str(uuid.uuid4())
    kitchen.execute(
        "insert into public.grocery_stores (id, household_id, name) values (%s, %s, 'Corner')",
        (store, HOUSEHOLD_ID),
    )
    line = add_line(kitchen)

    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("grocery_lines", [line], "deleted")
        await rec.capture_by_ids("grocery_stores", [store], "deleted")
        await rec.tx.execute("delete from public.grocery_lines where id = %s", (line,))
        await rec.tx.execute(
            "delete from public.grocery_stores where id = %s", (store,)
        )

    _, entry = await with_agent_action(OWNER, "delete_store", "x", write)
    kitchen.execute(
        "insert into public.grocery_stores (household_id, name) values (%s, 'Corner')",
        (HOUSEHOLD_ID,),
    )
    out = await undo_now(entry.id)
    assert out == guard.UndoResult(
        "conflict", "A grocery store named Corner already exists."
    )
    # The line, put back before the store failed, was rolled back with it.
    assert lines(kitchen) == []


async def test_an_updated_row_changed_since_is_not_overwritten(kitchen: RealDb) -> None:
    line = add_line(kitchen)

    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("grocery_lines", [line], "updated")
        await rec.tx.execute(
            "update public.grocery_lines set amount = 3 where id = %s", (line,)
        )

    _, entry = await with_agent_action(MEMBER, "update_grocery_line", "x", write)
    # An unrelated column a person edited since does not block it.
    kitchen.execute(
        "update public.grocery_lines set display_name = 'Whole milk', "
        "updated_at = now() + interval '1 minute' where id = %s",
        (line,),
    )
    assert (await undo_now(entry.id)).status == "undone"
    assert kitchen.rows(
        "select display_name, amount::float from public.grocery_lines"
    ) == [("Whole milk", 1.0)]
    # The same column changed again since refuses.
    _, again = await with_agent_action(MEMBER, "update_grocery_line", "x", write)
    kitchen.execute("update public.grocery_lines set amount = 5 where id = %s", (line,))
    out = await undo_now(again.id)
    assert out == guard.UndoResult(
        "conflict",
        "The grocery line Whole milk was changed since, so its earlier values can't be put back.",
    )


async def test_an_updated_row_deleted_since_cannot_be_put_back(kitchen: RealDb) -> None:
    line = add_line(kitchen)

    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("grocery_lines", [line], "updated")
        await rec.tx.execute(
            "update public.grocery_lines set amount = 3 where id = %s", (line,)
        )

    _, entry = await with_agent_action(MEMBER, "update_grocery_line", "x", write)
    kitchen.execute("delete from public.grocery_lines")
    out = await undo_now(entry.id)
    assert out.status == "conflict"
    assert out.message == (
        "The grocery line Milk was removed since, so its earlier values can't be put back."
    )


async def test_an_inserted_row_a_person_edited_since_stays_and_an_untouched_one_goes(
    kitchen: RealDb,
) -> None:
    """d3bb0311's "an inserted row a person edited since stays, and only an
    untouched one goes"."""
    line = str(uuid.uuid4())

    async def write(rec: SnapshotRecorder) -> None:
        await rec.tx.execute(
            "insert into public.grocery_lines (id, household_id, store_id, section_id, "
            "kind, display_name, amount, unit, food_id) "
            "values (%s, %s, %s, %s, 'food', 'Olives', 1, 'L', %s)",
            (line, HOUSEHOLD_ID, STORE_ID, SECTION_ID, FOOD_ID),
        )
        rec.inserted("grocery_lines", [line])

    _, entry = await with_agent_action(MEMBER, "update_grocery_line", "x", write)
    kitchen.execute(
        "update public.grocery_lines set display_name = 'Olives and pickles', "
        "checked = true where id = %s",
        (line,),
    )
    out = await undo_now(entry.id)
    assert out == guard.UndoResult(
        "conflict",
        "The grocery line Olives and pickles was changed since, so its earlier "
        "values can't be put back.",
    )
    assert lines(kitchen) == ["Olives and pickles"]
    assert stored_action(kitchen, entry.id)["undone_at"] is None
    # An edit that only moves updated_at says nothing about the data.
    kitchen.execute(
        "update public.grocery_lines set display_name = 'Olives', checked = false, "
        "updated_at = now() + interval '1 day' where id = %s",
        (line,),
    )
    assert (await undo_now(entry.id)).status == "undone"
    assert lines(kitchen) == []


async def test_an_insert_is_not_removed_while_something_added_since_points_at_it(
    kitchen: RealDb,
) -> None:
    section = str(uuid.uuid4())

    async def write(rec: SnapshotRecorder) -> None:
        await rec.tx.execute(
            "insert into public.grocery_sections (id, household_id, store_id, name) "
            "values (%s, %s, %s, 'Bakery')",
            (section, HOUSEHOLD_ID, STORE_ID),
        )
        rec.inserted("grocery_sections", [section])

    _, entry = await with_agent_action(OWNER, "set_store_sections", "x", write)
    for name in ("Bread", "Rolls"):
        kitchen.execute(
            "insert into public.grocery_lines (household_id, store_id, section_id, kind, "
            "display_name, amount, unit, food_id) values (%s, %s, %s, 'food', %s, 1, "
            "'each', %s)",
            (HOUSEHOLD_ID, STORE_ID, section, name, FOOD_ID),
        )
    out = await undo_now(entry.id)
    assert out == guard.UndoResult(
        "conflict",
        "The grocery section Bakery is used by 2 grocery lines now; change or remove "
        "them first, or keep the grocery section.",
    )
    kitchen.execute(
        "delete from public.grocery_lines where section_id = %s", (section,)
    )
    assert (await undo_now(entry.id)).status == "undone"
    assert (
        kitchen.scalar(
            "select count(*) from public.grocery_sections where id = %s", (section,)
        )
        == 0
    )


async def test_undoing_twice_and_the_24_hour_window(kitchen: RealDb) -> None:
    line = add_line(kitchen)
    start = clock.now()
    _, entry = await with_agent_action(
        MEMBER, "delete_grocery_line", "x", delete_line_write(line), now=start
    )
    assert (await undo_now(entry.id, now=start + 25 * HOUR)).status == "expired"
    assert (await undo_now(entry.id, now=start + HOUR)).status == "undone"
    out = await undo_now(entry.id, now=start + 2 * HOUR)
    assert out == guard.UndoResult("already_undone", "That change was already undone.")


async def test_only_the_owner_or_the_member_the_agent_acted_as_may_undo(
    kitchen: RealDb,
) -> None:
    line = add_line(kitchen)
    _, entry = await with_agent_action(
        MEMBER, "delete_grocery_line", "x", delete_line_write(line)
    )
    assert await undo_now(entry.id, ADMIN_ID) == guard.UndoResult(
        "not_found", "That change was not found."
    )
    assert (await undo_now(entry.id, MEMBER_ID)).status == "undone"


async def test_a_household_token_action_is_undone_by_the_owner_not_a_member(
    kitchen: RealDb,
) -> None:
    line = add_line(kitchen)
    _, entry = await with_agent_action(
        actor_for(OWNER_ID, "owner", token=True),
        "delete_grocery_line",
        "x",
        delete_line_write(line),
    )
    assert (await undo_now(entry.id, MEMBER_ID)).status == "not_found"
    assert (await undo_now(entry.id, OWNER_ID)).status == "undone"


async def test_an_unknown_action_is_not_found(kitchen: RealDb) -> None:
    assert (await undo_now(str(uuid.uuid4()))).status == "not_found"
    assert (await undo_now("not-an-id")).status == "not_found"


async def test_a_real_action_id_with_a_trailing_newline_is_not_found(
    kitchen: RealDb,
) -> None:
    line = add_line(kitchen)
    _, entry = await with_agent_action(
        MEMBER, "delete_grocery_line", "x", delete_line_write(line)
    )
    # A JS /^…$/ never matches before a final newline; Python's ``$`` does.
    assert (await undo_now(entry.id + "\n")).status == "not_found"
    assert lines(kitchen) == []


async def test_an_action_with_no_snapshot_cannot_be_undone(kitchen: RealDb) -> None:
    async def write(rec: SnapshotRecorder) -> None:
        return None

    _, entry = await with_agent_action(MEMBER, "delete_grocery_line", "x", write)
    assert await undo_now(entry.id) == guard.UndoResult(
        "not_undoable", "That change can't be undone."
    )


# ---------------------------------------------------------------------------
# The stock ledger


async def test_a_deleted_fridge_item_comes_back_with_the_ledger_still_balanced(
    kitchen: RealDb,
) -> None:
    item = add_item(kitchen, 2)

    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("fridge_items", [item], "deleted")
        await rec.tx.execute(
            "insert into public.stock_movements (household_id, food_id, fridge_item_id, "
            "delta, unit, reason) values (%s, %s, %s, -2, 'L', 'adjust')",
            (HOUSEHOLD_ID, FOOD_ID, item),
        )
        await rec.tx.execute("delete from public.fridge_items where id = %s", (item,))

    _, entry = await with_agent_action(MEMBER, "delete_fridge_item", "x", write)
    assert ledger_total(kitchen) == stock_total(kitchen) == 0
    snapshot = stored_action(kitchen, entry.id)["snapshot"]
    assert [(e["delta"], e["unit"]) for e in snapshot["ledger"]] == [(-2, "L")]
    assert (await undo_now(entry.id)).status == "undone"
    assert ledger_total(kitchen) == stock_total(kitchen) == 2
    back = kitchen.rows(
        "select fridge_item_id::text, delta::float, reason, actor_user_id::text "
        "from public.stock_movements where reason = 'adjust' and delta > 0"
    )
    assert back == [(item, 2.0, "adjust", OWNER_ID)]


async def test_a_location_deleted_with_its_items_comes_back_without_an_extra_movement(
    kitchen: RealDb,
) -> None:
    add_item(kitchen, 2)
    movements = kitchen.scalar("select count(*) from public.stock_movements")

    async def write(rec: SnapshotRecorder) -> guard.CascadeReport:
        report = await rec.capture_cascade("fridge_locations", [{"id": LOCATION_ID}])
        await rec.tx.execute(
            "delete from public.fridge_locations where id = %s", (LOCATION_ID,)
        )
        return report

    report, entry = await with_agent_action(OWNER, "delete_fridge_location", "x", write)
    assert report.captured >= 2
    assert (await undo_now(entry.id)).status == "undone"
    assert kitchen.scalar("select count(*) from public.fridge_items") == 1
    assert kitchen.scalar("select count(*) from public.stock_movements") == movements
    # The movement's link to the item, cleared by the delete, is back.
    assert (
        kitchen.scalar(
            "select count(*) from public.stock_movements where fridge_item_id is not null"
        )
        == 1
    )
    assert ledger_total(kitchen) == stock_total(kitchen)


async def test_an_updated_amount_goes_back_with_a_compensating_adjust(
    kitchen: RealDb,
) -> None:
    item = add_item(kitchen, 2)

    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("fridge_items", [item], "updated")
        await rec.tx.execute(
            "update public.fridge_items set amount = 0.5 where id = %s", (item,)
        )
        await rec.tx.execute(
            "insert into public.stock_movements (household_id, food_id, fridge_item_id, "
            "delta, unit, reason) values (%s, %s, %s, -1.5, 'L', 'discard')",
            (HOUSEHOLD_ID, FOOD_ID, item),
        )

    _, entry = await with_agent_action(MEMBER, "discard_fridge_item", "x", write)
    assert (await undo_now(entry.id)).status == "undone"
    assert stock_total(kitchen) == ledger_total(kitchen) == 2


async def test_a_fridge_item_used_since_is_not_put_back(kitchen: RealDb) -> None:
    item = add_item(kitchen, 2)

    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("fridge_items", [item], "updated")
        await rec.tx.execute(
            "update public.fridge_items set amount = 1 where id = %s", (item,)
        )

    start = clock.now() - timedelta(minutes=1)
    _, entry = await with_agent_action(
        MEMBER, "discard_fridge_item", "x", write, now=start
    )
    # A movement written for the item after the action.
    kitchen.execute(
        "insert into public.stock_movements (household_id, food_id, fridge_item_id, "
        "delta, unit, reason) values (%s, %s, %s, 0, 'L', 'eat')",
        (HOUSEHOLD_ID, FOOD_ID, item),
    )
    out = await undo_now(entry.id)
    assert out == guard.UndoResult(
        "conflict",
        "The fridge item Milk was used since, so its earlier values can't be put back.",
    )


async def test_a_movement_another_transaction_wrote_is_not_the_action_s(
    kitchen: RealDb,
) -> None:
    """``movements_written_here``: only what this transaction wrote is on the ledger."""
    item = add_item(kitchen, 2)

    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("fridge_items", [item], "updated")
        # Committed by someone else while the write runs.
        kitchen.execute(
            "insert into public.stock_movements (household_id, food_id, delta, unit, "
            "reason) values (%s, %s, 1, 'L', 'purchase')",
            (HOUSEHOLD_ID, FOOD_ID),
        )
        await rec.tx.execute(
            "update public.fridge_items set amount = 1 where id = %s", (item,)
        )
        await rec.tx.execute(
            "insert into public.stock_movements (household_id, food_id, fridge_item_id, "
            "delta, unit, reason) values (%s, %s, %s, -1, 'L', 'eat')",
            (HOUSEHOLD_ID, FOOD_ID, item),
        )

    _, entry = await with_agent_action(MEMBER, "move_fridge_items", "x", write)
    ledger = stored_action(kitchen, entry.id)["snapshot"]["ledger"]
    assert [e["delta"] for e in ledger] == [-1]


async def test_a_food_merged_away_since_refuses_the_undo(kitchen: RealDb) -> None:
    line = add_line(kitchen)
    start = clock.now() - timedelta(minutes=1)
    _, entry = await with_agent_action(
        MEMBER, "delete_grocery_line", "x", delete_line_write(line), now=start
    )
    kitchen.execute(
        "update public.foods set archived_at = now() where id = %s", (FOOD_ID,)
    )
    out = await undo_now(entry.id)
    assert out == guard.UndoResult(
        "conflict", "The food was merged, archived or deleted since."
    )
    assert lines(kitchen) == []


@pytest.fixture
def no_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """The guard on its own: the refresh that follows an undo (the foods domain's, with
    its own tests) chooses the pick again, so it is left out where a test reads what
    the undo itself wrote."""
    monkeypatch.setattr(recipe_follow, "_refresh", None)


def _two_products_under_the_food(real: RealDb) -> tuple[str, str]:
    """Two products with all four macros filed under ``FOOD_ID``, which holds the
    first (the one made last, as a refresh would pick it) as its stored fallback.
    Returns their ids."""
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    for product, name, hours in (
        (first, "Milk, first", 1),
        (second, "Milk, second", 0),
    ):
        real.execute(
            "insert into public.foods (id, household_id, kind, name, normalized_name, "
            "generic_food_id, calories, protein_g, carbs_g, fat_g, nutrition_source, "
            "created_at) values (%s, %s, 'food', %s, lower(%s), %s, 60, 3, 5, 3, "
            "'manual', now() + make_interval(hours => %s))",
            (product, HOUSEHOLD_ID, name, name, FOOD_ID, hours),
        )
    real.execute(
        "update public.foods set fallback_product_id = %s where id = %s",
        (first, FOOD_ID),
    )
    return first, second


def _stored_fallback(real: RealDb) -> str | None:
    found = real.scalar(
        "select fallback_product_id::text from public.foods where id = %s", (FOOD_ID,)
    )
    return None if found is None else str(found)


async def _fallback_moved_to(second: str, rec: SnapshotRecorder) -> None:
    await rec.capture_by_ids("foods", [FOOD_ID], "updated")
    await rec.tx.execute(
        "update public.foods set fallback_product_id = %s where id = %s",
        (second, FOOD_ID),
    )


async def test_a_stored_fallback_put_back_is_the_product_the_food_had(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch, no_refresh: None
) -> None:
    first, second = _two_products_under_the_food(kitchen)
    _, entry = await with_agent_action(
        OWNER, "merge_foods", "x", lambda rec: _fallback_moved_to(second, rec)
    )
    assert _stored_fallback(kitchen) == second
    followed: list[list[str]] = []

    async def follow(_actor: object, _household: str, ids: Any) -> None:
        followed.append(sorted(ids))

    monkeypatch.setattr(recipe_follow, "_follow", follow)
    assert (await undo_now(entry.id)).status == "undone"
    assert _stored_fallback(kitchen) == first
    # The recipes that read the food follow the undo.
    assert followed == [[FOOD_ID]]


async def test_a_stored_fallback_whose_product_was_merged_away_since_is_left_alone(
    kitchen: RealDb, no_refresh: None
) -> None:
    """The product the food held before is gone by the time of the undo: the food
    keeps the pick it has (the refresh that follows chooses again what no longer
    fits), and the undo goes through."""
    first, second = _two_products_under_the_food(kitchen)
    _, entry = await with_agent_action(
        OWNER, "merge_foods", "x", lambda rec: _fallback_moved_to(second, rec)
    )
    kitchen.execute(
        "update public.foods set archived_at = now() where id = %s", (first,)
    )
    assert (await undo_now(entry.id)).status == "undone"
    assert _stored_fallback(kitchen) == second


def _store_off_pick(real: RealDb, code: str) -> None:
    """What a sync does: the food reads a row of the Open Food Facts copy."""
    real.execute(
        "update public.foods set fallback_product_id = null, fallback_off_code = %s, "
        "fallback_off = jsonb_build_object('code', %s::text) where id = %s",
        (code, code, FOOD_ID),
    )


def _fallback_columns(real: RealDb, food: str = FOOD_ID) -> tuple[str | None, ...]:
    row = real.rows(
        "select fallback_product_id::text, fallback_off_code, fallback_off::text "
        "from public.foods where id = %s",
        (food,),
    )[0]
    return tuple(None if v is None else str(v) for v in row)


async def _renamed_and_moved_to(second: str, rec: SnapshotRecorder) -> None:
    await rec.capture_by_ids("foods", [FOOD_ID], "updated")
    await rec.tx.execute(
        "update public.foods set name = 'Renamed milk', fallback_product_id = %s "
        "where id = %s",
        (second, FOOD_ID),
    )


async def test_the_fallback_columns_are_left_whole_when_one_moved_since(
    kitchen: RealDb, no_refresh: None
) -> None:
    """A write after the action stored another pick: the food's own columns still go
    back, and the three fallback columns stay what that write made them, a whole
    pick and never a mix of the two."""
    _first, second = _two_products_under_the_food(kitchen)
    _, entry = await with_agent_action(
        OWNER, "merge_foods", "x", lambda rec: _renamed_and_moved_to(second, rec)
    )
    _store_off_pick(kitchen, "0000000000001")
    assert (await undo_now(entry.id)).status == "undone"
    assert kitchen.scalar(
        "select name from public.foods where id = %s", (FOOD_ID,)
    ) != ("Renamed milk")
    assert _fallback_columns(kitchen) == (
        None,
        "0000000000001",
        '{"code": "0000000000001"}',
    )


@pytest.mark.parametrize(
    ("since", "after"),
    [
        pytest.param(
            "update public.foods set fallback_off = jsonb_build_object('code', "
            "'0000000000001'::text, 'calories', 48) where id = %s",
            (None, None, None),
            id="a sync rewrote its numbers",
        ),
        pytest.param(
            "update public.foods set fallback_off_code = '0000000000002', "
            "fallback_off = jsonb_build_object('code', '0000000000002'::text) "
            "where id = %s",
            (None, "0000000000002", '{"code": "0000000000002"}'),
            id="another row was stored",
        ),
    ],
)
async def test_a_pair_the_action_stored_goes_back_only_while_it_is_still_the_foods_pick(
    kitchen: RealDb,
    no_refresh: None,
    since: str,
    after: tuple[str | None, ...],
) -> None:
    """The action (a merge) left the food an Open Food Facts pair it had none of.
    While the food still holds that code, even with numbers a sync rewrote beside
    it, the three columns go back to the none they were; once another row's code
    was stored since, it is the food's now and the undo leaves it."""
    assert _fallback_columns(kitchen) == (None, None, None)

    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("foods", [FOOD_ID], "updated")
        await rec.tx.execute(
            "update public.foods set fallback_off_code = '0000000000001', "
            "fallback_off = jsonb_build_object('code', '0000000000001'::text, "
            "'calories', 46) where id = %s",
            (FOOD_ID,),
        )

    _, entry = await with_agent_action(OWNER, "merge_foods", "x", write)
    kitchen.execute(since, (FOOD_ID,))
    assert (await undo_now(entry.id)).status == "undone"
    assert _fallback_columns(kitchen) == after


async def test_the_fallback_columns_go_back_whole_with_the_off_row_they_held(
    kitchen: RealDb, no_refresh: None
) -> None:
    _first, second = _two_products_under_the_food(kitchen)
    _store_off_pick(kitchen, "0000000000001")
    before = _fallback_columns(kitchen)

    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("foods", [FOOD_ID], "updated")
        await rec.tx.execute(
            "update public.foods set fallback_product_id = %s, "
            "fallback_off_code = null, fallback_off = null where id = %s",
            (second, FOOD_ID),
        )

    _, entry = await with_agent_action(OWNER, "merge_foods", "x", write)
    assert _fallback_columns(kitchen) == (second, None, None)
    assert (await undo_now(entry.id)).status == "undone"
    assert _fallback_columns(kitchen) == before


@pytest.mark.parametrize("moved", [False, True], ids=["merge", "pick moved"])
@pytest.mark.parametrize(
    ("had", "since", "goes_back"),
    [
        pytest.param(None, 3, False, id="numbers it got since"),
        pytest.param(None, None, True, id="no numbers since"),
        pytest.param(3, 4, True, id="four numbers it held the pick over"),
    ],
)
async def test_an_off_pick_does_not_go_back_over_numbers_the_food_got_since(
    kitchen: RealDb,
    no_refresh: None,
    moved: bool,
    had: float | None,
    since: float | None,
    goes_back: bool,
) -> None:
    """A food read its ingredient's pick with a macro short; an agent's action left it
    so, and a scan then gave it the last one, which ended the pick. The undo puts back
    what the action did and not the pick: the food reads its own numbers. A pick held
    over four numbers already (a shared recipe's food) goes back as before."""
    kitchen.execute(
        "update public.foods set calories = 23, protein_g = 3, carbs_g = 3, "
        "fat_g = %s, nutrition_source = 'openfoodfacts' where id = %s",
        (had, FOOD_ID),
    )
    _store_off_pick(kitchen, "0000000000001")
    before = _fallback_columns(kitchen)
    drop = (
        "update public.foods set fallback_off_code = null, fallback_off = null "
        "where id = %s"
    )

    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("foods", [FOOD_ID], "updated")
        await rec.tx.execute(
            "update public.foods set name = 'Renamed milk' where id = %s", (FOOD_ID,)
        )
        if moved:
            await rec.tx.execute(drop, (FOOD_ID,))

    _, entry = await with_agent_action(OWNER, "merge_foods", "x", write)
    kitchen.execute(
        "update public.foods set fat_g = %s where id = %s", (since, FOOD_ID)
    )
    kitchen.execute(drop, (FOOD_ID,))
    assert (await undo_now(entry.id)).status == "undone"
    assert _fallback_columns(kitchen) == (before if goes_back else (None, None, None))


async def _a_product_with_a_pick(
    real: RealDb, rec: SnapshotRecorder
) -> tuple[str, str]:
    """A plain food and its product, both inserted by the action, the food reading
    the product (what the refresh in the same write stored)."""
    plain, product = str(uuid.uuid4()), str(uuid.uuid4())
    for food, name, parent in (
        (plain, "Oat milk", None),
        (product, "Oat brand", plain),
    ):
        await rec.tx.execute(
            "insert into public.foods (id, household_id, kind, name, normalized_name, "
            "generic_food_id, calories, protein_g, carbs_g, fat_g, nutrition_source) "
            "values (%s, %s, 'food', %s, lower(%s), %s, 60, 3, 5, 3, 'manual')",
            (food, HOUSEHOLD_ID, name, name, parent),
        )
    rec.inserted("foods", [plain, product])
    await rec.tx.execute(
        "update public.foods set fallback_product_id = %s where id = %s",
        (product, plain),
    )
    return plain, product


async def test_a_food_the_action_made_is_removed_though_its_fallback_moved_since(
    kitchen: RealDb, no_refresh: None
) -> None:
    plain: list[str] = []

    async def write(rec: SnapshotRecorder) -> None:
        plain.extend(await _a_product_with_a_pick(kitchen, rec))

    _, entry = await with_agent_action(OWNER, "merge_foods", "x", write)
    made = plain[0]
    # a sync stored another pick on the food since: it reads a row of its own
    kitchen.execute(
        "update public.foods set fallback_product_id = null, "
        "fallback_off_code = '0000000000001', "
        'fallback_off = \'{"code": "0000000000001"}\' where id = %s',
        (made,),
    )
    assert (await undo_now(entry.id)).status == "undone"
    assert (
        kitchen.scalar("select count(*) from public.foods where id = %s", (made,)) == 0
    )


async def test_a_food_whose_fallback_names_a_product_the_action_made_is_not_in_the_way(
    kitchen: RealDb, no_refresh: None
) -> None:
    """The plain food existed before: it reads the new product as its fallback, which
    clears itself when the product goes."""
    _two_products_under_the_food(kitchen)
    new: list[str] = []

    async def write(rec: SnapshotRecorder) -> None:
        product = str(uuid.uuid4())
        await rec.tx.execute(
            "insert into public.foods (id, household_id, kind, name, normalized_name, "
            "generic_food_id, calories, protein_g, carbs_g, fat_g, nutrition_source) "
            "values (%s, %s, 'food', 'Third milk', 'third milk', %s, 60, 3, 5, 3, "
            "'manual')",
            (product, HOUSEHOLD_ID, FOOD_ID),
        )
        rec.inserted("foods", [product])
        await rec.tx.execute(
            "update public.foods set fallback_product_id = %s where id = %s",
            (product, FOOD_ID),
        )
        new.append(product)

    _, entry = await with_agent_action(OWNER, "merge_foods", "x", write)
    assert _stored_fallback(kitchen) == new[0]
    assert (await undo_now(entry.id)).status == "undone"
    assert (
        kitchen.scalar("select count(*) from public.foods where id = %s", (new[0],))
        == 0
    )
    assert _stored_fallback(kitchen) is None


# ---------------------------------------------------------------------------
# Capturing what a delete takes with it


async def test_a_store_s_cascade_is_captured_and_one_undo_puts_it_all_back(
    kitchen: RealDb,
) -> None:
    add_line(kitchen, "Milk")
    add_line(kitchen, "Eggs")

    async def write(rec: SnapshotRecorder) -> guard.CascadeReport:
        report = await rec.capture_cascade("grocery_stores", [{"id": STORE_ID}])
        await rec.tx.execute(
            "delete from public.grocery_stores where id = %s", (STORE_ID,)
        )
        return report

    report, entry = await with_agent_action(OWNER, "delete_store", "x", write)
    assert report.captured == 4  # the store, its section and both lines
    assert kitchen.scalar("select count(*) from public.grocery_sections") == 0
    assert (await undo_now(entry.id)).status == "undone"
    assert kitchen.scalar("select count(*) from public.grocery_stores") == 1
    assert kitchen.scalar("select count(*) from public.grocery_sections") == 1
    assert lines(kitchen) == ["Eggs", "Milk"]


async def test_a_row_that_is_not_there_records_nothing(kitchen: RealDb) -> None:
    async def write(rec: SnapshotRecorder) -> guard.CascadeReport:
        return await rec.capture_cascade("grocery_stores", [{"id": str(uuid.uuid4())}])

    report, entry = await with_agent_action(OWNER, "delete_store", "x", write)
    assert report == guard.CascadeReport(0, ())
    assert entry.can_undo is False


# ---------------------------------------------------------------------------
# Tables keyed by more than an id


async def test_every_table_exists_with_its_key_columns_in_parent_first_order(
    kitchen: RealDb,
) -> None:
    assert len(AGENT_TABLES) == 27
    for table, spec in AGENT_TABLES.items():
        keys = kitchen.rows(
            "select a.attname::text from pg_index i join pg_attribute a on "
            "a.attrelid = i.indrelid and a.attnum = any(i.indkey) "
            "where i.indrelid = %s::regclass and (i.indisprimary or i.indisunique) "
            "group by i.indexrelid, a.attname",
            (f"public.{table}",),
        )
        assert set(spec.key) <= {k[0] for k in keys}, table
    edges = kitchen.rows(
        "select cl.relname::text, pc.relname::text from pg_constraint c "
        "join pg_class cl on cl.oid = c.conrelid join pg_class pc on pc.oid = c.confrelid "
        "join pg_namespace n on n.oid = cl.relnamespace "
        "where c.contype = 'f' and n.nspname = 'public'"
    )
    for child, parent in edges:
        if child in AGENT_TABLES and parent in AGENT_TABLES and child != parent:
            assert AGENT_SNAPSHOT_TABLES.index(parent) < AGENT_SNAPSHOT_TABLES.index(
                child
            ), f"{parent} must come before {child}"


async def test_a_composite_key_row_is_captured_by_its_key_and_goes_back(
    kitchen: RealDb,
) -> None:
    kitchen.execute(
        "insert into public.food_aliases (household_id, alias, food_id) "
        "values (%s, 'semi', %s)",
        (HOUSEHOLD_ID, FOOD_ID),
    )
    key = {"household_id": HOUSEHOLD_ID, "alias": "semi"}

    async def write(rec: SnapshotRecorder) -> None:
        assert await rec.capture_by_keys("food_aliases", [key], "deleted") == 1
        await rec.tx.execute("delete from public.food_aliases where alias = 'semi'")

    _, entry = await with_agent_action(OWNER, "merge_foods", "x", write)
    assert (await undo_now(entry.id)).status == "undone"
    assert kitchen.rows("select alias, food_id::text from public.food_aliases") == [
        ("semi", FOOD_ID)
    ]


async def test_ids_and_keys_are_not_interchangeable(kitchen: RealDb) -> None:
    async def by_ids(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("food_aliases", ["semi"], "deleted")

    with pytest.raises(TypeError, match="not by id: use capture_by_keys"):
        await with_agent_action(OWNER, "merge_foods", "x", by_ids)

    async def by_other_column(rec: SnapshotRecorder) -> None:
        await rec.capture_by_keys(
            "grocery_lines", [{"display_name": "Milk"}], "deleted"
        )

    with pytest.raises(TypeError, match="display_name is not a key column"):
        await with_agent_action(OWNER, "delete_grocery_line", "x", by_other_column)


async def test_a_row_recorded_as_updated_that_the_write_removed_is_an_error(
    kitchen: RealDb,
) -> None:
    line = add_line(kitchen)

    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("grocery_lines", [line], "updated")
        await rec.tx.execute("delete from public.grocery_lines where id = %s", (line,))

    with pytest.raises(TypeError, match="record it as deleted"):
        await with_agent_action(MEMBER, "delete_grocery_line", "x", write)
    assert lines(kitchen) == ["Milk"]


async def test_a_household_preference_changed_since_survives_the_undo(
    kitchen: RealDb,
) -> None:
    kitchen.execute(
        "update public.households set household_preferences = "
        '\'{"a": 1, "b": 2}\'::jsonb where id = %s',
        (HOUSEHOLD_ID,),
    )

    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("households", [HOUSEHOLD_ID], "updated")
        await rec.tx.execute(
            "update public.households set household_preferences = "
            "household_preferences || '{\"a\": 5}'::jsonb where id = %s",
            (HOUSEHOLD_ID,),
        )

    _, entry = await with_agent_action(OWNER, "delete_store", "x", write)
    kitchen.execute(
        "update public.households set household_preferences = "
        "household_preferences || '{\"c\": 3}'::jsonb"
    )
    assert (await undo_now(entry.id)).status == "undone"
    prefs = kitchen.scalar(
        "select household_preferences from public.households where id = %s",
        (HOUSEHOLD_ID,),
    )
    assert prefs == {"a": 1, "b": 2, "c": 3}


async def test_an_undo_that_touches_a_recipe_needs_the_recipe_check(
    kitchen: RealDb,
) -> None:
    recipe = str(uuid.uuid4())
    kitchen.execute(
        "insert into public.recipes (id, household_id, name, creator_id, yield_portions) "
        "values (%s, %s, 'Soup', %s, 2)",
        (recipe, HOUSEHOLD_ID, OWNER_ID),
    )

    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("recipes", [recipe], "deleted")
        await rec.tx.execute("delete from public.recipes where id = %s", (recipe,))

    _, entry = await with_agent_action(OWNER, "delete_recipe", "x", write)
    # The recipes domain installs its check when it is imported; without one an
    # undo that touches a recipe is refused, not let through unchecked.
    installed = vars(guard)["_recipe_check"]
    guard.install_recipe_check(None)
    try:
        with pytest.raises(RecipeCheckUnavailableError):
            await undo_now(entry.id)
    finally:
        guard.install_recipe_check(installed)
    assert kitchen.scalar("select count(*) from public.recipes") == 0

    checks: list[str] = []

    async def check(
        tx: Any, household_id: str, recipe_id: str
    ) -> guard.RecipeState | None:
        checks.append(recipe_id)
        found = await tx.maybe_one(
            "select name, verification from public.recipes where id = %s",
            (recipe_id,),
            "load recipe",
        )
        if found is None:
            return None
        return guard.RecipeState(found["name"], found["verification"], ())

    guard.install_recipe_check(check)
    try:
        assert (await undo_now(entry.id)).status == "undone"
    finally:
        guard.install_recipe_check(installed)
    # Read before the put-back; a recipe the undo brings back whole is not checked
    # again (it was not a saved recipe a moment ago).
    assert checks == [recipe]


async def _recorded_recipe_delete(kitchen: RealDb, recipe: str) -> str:
    kitchen.execute(
        "insert into public.recipes (id, household_id, name, creator_id, yield_portions) "
        "values (%s, %s, 'Soup', %s, 2)",
        (recipe, HOUSEHOLD_ID, OWNER_ID),
    )

    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("recipes", [recipe], "deleted")
        await rec.tx.execute("delete from public.recipes where id = %s", (recipe,))

    _, entry = await with_agent_action(OWNER, "delete_recipe", "Deleted Soup", write)
    return entry.id


def _add_stored_change(kitchen: RealDb, action_id: str, table: str) -> None:
    change = json.dumps(
        {"table": table, "op": "deleted", "row": {"id": str(uuid.uuid4())}}
    )
    kitchen.execute(
        "update public.agent_actions set snapshot = jsonb_set(snapshot, '{changes}', "
        "(snapshot -> 'changes') || %s::jsonb) where id = %s",
        (f"[{change}]", action_id),
    )


async def _undo_with_a_recipe_check(action_id: str) -> guard.UndoResult:
    async def check(
        tx: Any, household_id: str, recipe_id: str
    ) -> guard.RecipeState | None:
        return None

    installed = vars(guard)["_recipe_check"]
    guard.install_recipe_check(check)
    try:
        return await undo_now(action_id)
    finally:
        guard.install_recipe_check(installed)


async def test_an_undo_of_a_recipe_delete_that_also_names_a_dropped_plan_table_goes_through(
    kitchen: RealDb,
) -> None:
    recipe = str(uuid.uuid4())
    action = await _recorded_recipe_delete(kitchen, recipe)
    # A delete an agent made before the plan tables were dropped recorded their rows.
    _add_stored_change(kitchen, action, "recipe_plans")
    _add_stored_change(kitchen, action, "plan_rules")

    assert (await _undo_with_a_recipe_check(action)).status == "undone"

    assert (
        kitchen.scalar("select count(*) from public.recipes where id = %s", (recipe,))
        == 1
    )


async def test_an_undo_that_names_some_other_unknown_table_is_still_refused(
    kitchen: RealDb,
) -> None:
    recipe = str(uuid.uuid4())
    action = await _recorded_recipe_delete(kitchen, recipe)
    _add_stored_change(kitchen, action, "recipe_notes")

    assert await _undo_with_a_recipe_check(action) == guard.UndoResult(
        "not_undoable", "That change can't be undone."
    )

    assert kitchen.scalar("select count(*) from public.recipes") == 0


async def test_an_undo_that_names_only_dropped_plan_tables_is_not_undoable(
    kitchen: RealDb,
) -> None:
    recipe = str(uuid.uuid4())
    action = await _recorded_recipe_delete(kitchen, recipe)
    # An unplan_recipe from before the drop recorded only its plan row.
    plan = json.dumps(
        [{"table": "recipe_plans", "op": "deleted", "row": {"id": str(uuid.uuid4())}}]
    )
    kitchen.execute(
        "update public.agent_actions set tool = 'unplan_recipe', "
        "snapshot = jsonb_set(snapshot, '{changes}', %s::jsonb) where id = %s",
        (plan, action),
    )

    actor = UserActor(OWNER_ID, HOUSEHOLD_ID)
    listed = [a for a in await list_agent_actions(actor, limit=10) if a.id == action]
    assert [a.can_undo for a in listed] == [False]
    assert await _undo_with_a_recipe_check(action) == guard.UndoResult(
        "not_undoable", "That change can't be undone."
    )


# ---------------------------------------------------------------------------
# The activity list and the purge


async def test_the_list_is_newest_first_with_can_undo_derived(kitchen: RealDb) -> None:
    start = clock.now()
    first = add_line(kitchen, "Milk")
    second = add_line(kitchen, "Eggs")
    _, older = await with_agent_action(
        MEMBER,
        "delete_grocery_line",
        "first",
        delete_line_write(first),
        now=start - 30 * HOUR,
    )
    _, newer = await with_agent_action(
        MEMBER, "delete_grocery_line", "second", delete_line_write(second), now=start
    )
    listed = await list_agent_actions(UserActor(OWNER_ID, HOUSEHOLD_ID), limit=10)
    assert [e.id for e in listed] == [newer.id, older.id]
    assert [e.can_undo for e in listed] == [True, False]
    assert (
        len(await list_agent_actions(UserActor(OWNER_ID, HOUSEHOLD_ID), limit=1)) == 1
    )


async def test_the_purge_nulls_snapshots_past_24_hours_and_keeps_the_entries(
    kitchen: RealDb,
) -> None:
    start = clock.now()
    old = add_line(kitchen, "Milk")
    fresh = add_line(kitchen, "Eggs")
    _, expired = await with_agent_action(
        MEMBER,
        "delete_grocery_line",
        "x",
        delete_line_write(old),
        now=start - 25 * HOUR,
    )
    _, live = await with_agent_action(
        MEMBER, "delete_grocery_line", "x", delete_line_write(fresh), now=start
    )
    assert await purge_expired_snapshots(start) == 1
    assert stored_action(kitchen, expired.id)["snapshot"] is None
    assert stored_action(kitchen, live.id)["snapshot"] is not None
    assert action_count(kitchen) == 2


# ---------------------------------------------------------------------------
# Pure parts


def test_the_replay_plan_is_deleted_then_updated_then_inserted_each_in_table_order() -> (
    None
):
    def ch(table: str, op: Any, n: int) -> Change:
        return Change(table, op, {"id": f"{table}-{n}"})

    plan = order_for_undo(
        [
            ch("grocery_lines", "inserted", 1),
            ch("grocery_sections", "inserted", 1),
            ch("grocery_lines", "deleted", 1),
            ch("grocery_stores", "deleted", 1),
            ch("grocery_lines", "updated", 1),
            ch("grocery_stores", "updated", 1),
            ch("grocery_lines", "inserted", 2),
        ]
    )
    assert [(c.op, c.row["id"]) for c in plan] == [
        ("deleted", "grocery_stores-1"),
        ("deleted", "grocery_lines-1"),
        ("updated", "grocery_stores-1"),
        ("updated", "grocery_lines-1"),
        ("inserted", "grocery_lines-2"),
        ("inserted", "grocery_lines-1"),
        ("inserted", "grocery_sections-1"),
    ]


def test_an_undo_locks_the_foods_it_writes_and_the_ones_its_rows_name_in_ascending_id() -> (
    None
):
    def food(n: int) -> str:
        return f"00000000-0000-4000-8000-0000000000{n:02x}"

    plan = [
        # a food put columns back on, one the action added (removed again), and one
        # it deleted (put back: the row is new, so it is not locked, but it names
        # its plain food)
        Change("foods", "updated", {"id": food(0x90), "name": "a"}, {"name": "b"}),
        Change("foods", "inserted", {"id": food(0x10)}),
        Change("foods", "deleted", {"id": food(0x77), "generic_food_id": food(0x50)}),
        # rows that go back name their food: a deleted one, and an updated one only
        # when its food is among the columns put back
        Change("fridge_items", "deleted", {"id": "x", "food_id": food(0x30)}),
        Change(
            "fridge_items",
            "updated",
            {"id": "y", "food_id": food(0x20), "amount": 1},
            {"id": "y", "food_id": food(0x91), "amount": 1},
        ),
        Change(
            "fridge_items",
            "updated",
            {"id": "z", "food_id": food(0x40), "amount": 1},
            {"id": "z", "food_id": food(0x40), "amount": 2},
        ),
        # a row taken out again locks no food, and a text that is no uuid names none
        Change("fridge_items", "inserted", {"id": "w", "food_id": food(0x60)}),
        Change("foods", "updated", {"id": "not-a-uuid"}, {"name": "c"}),
    ]
    # the opposite of a stock movement is filed under its food
    ledger = [guard.LedgerEntry("m", food(0x18), "x", -1, "each")]
    snapshot = guard.Snapshot(plan, ledger)
    assert guard._foods_to_lock(snapshot) == [  # pyright: ignore[reportPrivateUsage]
        food(0x10),
        food(0x18),
        food(0x20),
        food(0x30),
        food(0x50),
        food(0x90),
    ]


def test_the_product_a_foods_fallback_named_before_is_locked_with_the_foods() -> None:
    """Putting the three fallback columns back stores the product the food named
    before: a lock on it is taken with the foods, by id, never when it is written."""

    def food(n: int) -> str:
        return f"00000000-0000-4000-8000-0000000000{n:02x}"

    plan = [
        Change(
            "foods",
            "updated",
            {"id": food(0x90), "fallback_product_id": food(0x22)},
            {"id": food(0x90), "fallback_product_id": food(0x33)},
        )
    ]
    locked = guard._foods_to_lock(guard.Snapshot(plan, []))  # pyright: ignore[reportPrivateUsage]
    assert locked == [food(0x22), food(0x90)]


async def _wait_for_a_blocked_session(real: RealDb) -> None:
    """Until some session of this database waits for a lock: the undo, here."""
    for _ in range(100):
        if real.scalar(
            "select count(*) from pg_stat_activity "
            "where datname = current_database() and wait_event_type = 'Lock'"
        ):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the undo never waited")


async def test_an_undo_holds_the_edit_lock_of_the_recipe_it_edits(
    kitchen: RealDb,
) -> None:
    recipe = str(uuid.uuid4())
    kitchen.execute(
        "insert into public.recipes (id, household_id, name, creator_id, "
        "yield_portions) values (%s, %s, 'Soup', %s, 2)",
        (recipe, HOUSEHOLD_ID, OWNER_ID),
    )

    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("recipes", [recipe], "updated")
        await rec.tx.execute(
            "update public.recipes set name = 'Stew' where id = %s", (recipe,)
        )

    _, entry = await with_agent_action(OWNER, "delete_recipe", "x", write)
    free_for_an_edit: list[bool] = []

    async def check(
        tx: Any, household_id: str, recipe_id: str
    ) -> guard.RecipeState | None:
        # another session, taking the lock a recipe's edit takes
        free = kitchen.rows(
            "select id from public.recipes where id = %s for no key update skip locked",
            (recipe_id,),
        )
        free_for_an_edit.append(bool(free))
        return guard.RecipeState("Soup", "verified", ())

    installed = vars(guard)["_recipe_check"]
    guard.install_recipe_check(check)
    try:
        assert (await undo_now(entry.id)).status == "undone"
    finally:
        guard.install_recipe_check(installed)
    # held before the first check, so before anything is written
    assert free_for_an_edit == [False, False]


@pytest.mark.parametrize("tool", ["delete_meal", "clear_recipe_variant"])
async def test_an_undo_waits_for_a_recipe_delete_instead_of_deadlocking(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    """The row the undo puts back names a food and the recipe being deleted. The
    delete holds the recipe and goes on to its foods: an undo that held the food and
    waited for the recipe would close the circle, and Postgres would end one."""
    from foodable_api.domains.recipes import service as recipes_service
    from tests.domains.recipes.test_tools import call_tool, failed, text

    eggs, recipe, line, meal = (
        f"00000000-0000-4000-8000-0000000000{n}" for n in ("b1", "b2", "b3", "b4")
    )
    owner = UserActor(OWNER_ID, HOUSEHOLD_ID)
    seed_household(real_db)
    real_db.execute("update public.household_members set agents_can_delete = true")
    real_db.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name) "
        "values (%s, %s, 'food', 'Eggs', 'eggs')",
        (eggs, HOUSEHOLD_ID),
    )
    real_db.execute(
        "insert into public.recipes (id, household_id, creator_id, name, "
        "yield_portions, verification) values (%s, %s, %s, 'Omelette', 2, 'verified')",
        (recipe, HOUSEHOLD_ID, OWNER_ID),
    )
    real_db.execute(
        "insert into public.recipe_ingredients (id, household_id, recipe_id, kind, "
        "display_name, amount, unit, food_id) "
        "values (%s, %s, %s, 'food', 'Eggs', 3, 'each', %s)",
        (line, HOUSEHOLD_ID, recipe, eggs),
    )
    if tool == "delete_meal":
        arguments = {"id": meal}
        real_db.execute(
            "insert into public.meals (id, user_id, description) "
            "values (%s, %s, 'Omelette')",
            (meal, OWNER_ID),
        )
        real_db.execute(
            "insert into public.meal_items (meal_id, user_id, household_id, food_id, "
            "recipe_id, label) values (%s, %s, %s, %s, %s, 'Omelette')",
            (meal, OWNER_ID, HOUSEHOLD_ID, eggs, recipe),
        )
    else:
        arguments = {"recipe_id": recipe, "member_id": OWNER_ID}
        real_db.execute(
            "insert into public.recipe_variant_overrides (household_id, recipe_id, "
            "user_id, ingredient_id, action, food_id, display_name) "
            "values (%s, %s, %s, null, 'add', %s, 'Eggs')",
            (HOUSEHOLD_ID, recipe, OWNER_ID, eggs),
        )
    gone = await call_tool(owner, tool, arguments)
    assert not failed(gone), text(gone)
    action = str(
        real_db.scalar(
            "select id::text from public.agent_actions where tool = %s", (tool,)
        )
    )
    recipe_held = asyncio.Event()
    hold_foods = recipes_service.hold_recipe_foods

    async def hold(*args: Any) -> Any:
        # the delete holds the recipe and goes on to its foods once the undo waits
        recipe_held.set()
        await _wait_for_a_blocked_session(real_db)
        return await hold_foods(*args)

    monkeypatch.setattr(recipes_service, "hold_recipe_foods", hold)
    delete = asyncio.create_task(
        recipes_service.Db(owner).delete_recipe(HOUSEHOLD_ID, recipe)
    )
    async with asyncio.timeout(30):
        await recipe_held.wait()
        undo = asyncio.create_task(undo_agent_action(HOUSEHOLD_ID, OWNER_ID, action))
        await delete
        done = await undo
    assert done.status == "conflict"
    assert done.message.endswith("belonged to was deleted since.")
    assert real_db.scalar("select count(*) from public.recipes") == 0


def _action_of(real: RealDb, tool: str) -> str:
    return str(
        real.scalar(
            "select id::text from public.agent_actions where tool = %s", (tool,)
        )
    )


def _add_foods(real: RealDb, foods: dict[str, str]) -> None:
    for food_id, name in foods.items():
        real.execute(
            "insert into public.foods (id, household_id, kind, name, normalized_name) "
            "values (%s, %s, 'food', %s, lower(%s))",
            (food_id, HOUSEHOLD_ID, name, name),
        )


async def test_an_undo_takes_all_its_recipes_in_one_pass_as_a_bulk_delete_does(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The undo of a merge edits the higher recipe (its line) and puts back a version
    row of the lower one. Edited recipes first, it would hold the higher and wait for
    the lower, against a bulk delete holding the lower and waiting for the higher."""
    from foodable_api.domains.recipes import service as recipes_service
    from tests.domains.recipes.test_tools import call_tool, failed, text

    egg, eggs, low, high = (
        f"00000000-0000-4000-8000-0000000000{n}" for n in ("a1", "a2", "c1", "c9")
    )
    owner = UserActor(OWNER_ID, HOUSEHOLD_ID)
    seed_household(real_db)
    real_db.execute("update public.household_members set agents_can_delete = true")
    _add_foods(real_db, {egg: "Egg", eggs: "Eggs"})
    for recipe in (low, high):
        real_db.execute(
            "insert into public.recipes (id, household_id, creator_id, name, "
            "yield_portions, verification) values (%s, %s, %s, 'R', 2, 'verified')",
            (recipe, HOUSEHOLD_ID, OWNER_ID),
        )
    real_db.execute(
        "insert into public.recipe_ingredients (household_id, recipe_id, kind, "
        "display_name, amount, unit, food_id) "
        "values (%s, %s, 'food', 'Egg', 3, 'each', %s)",
        (HOUSEHOLD_ID, high, egg),
    )
    for food in (egg, eggs):
        real_db.execute(
            "insert into public.recipe_variant_overrides (household_id, recipe_id, "
            "user_id, ingredient_id, action, food_id, display_name, amount, unit) "
            "values (%s, %s, %s, null, 'add', %s, 'Egg', 1, 'each')",
            (HOUSEHOLD_ID, low, OWNER_ID, food),
        )
    merged = await call_tool(owner, "merge_foods", {"keep_id": eggs, "drop_id": egg})
    assert not failed(merged), text(merged)
    low_held = asyncio.Event()
    lock_recipes = recipes_service.repo.lock_recipes_for_delete

    async def lock(tx: Any, household_id: str, ids: Any) -> None:
        if not low_held.is_set():
            await lock_recipes(tx, household_id, [low])
            low_held.set()
            await _wait_for_a_blocked_session(real_db)
        await lock_recipes(tx, household_id, ids)

    async def notify(*_: Any) -> None:
        return None

    monkeypatch.setattr(recipes_service.repo, "lock_recipes_for_delete", lock)
    bulk = asyncio.create_task(
        recipes_service.delete_saved_items(
            owner, HOUSEHOLD_ID, [], [low, high], OWNER_ID, True, notify
        )
    )
    async with asyncio.timeout(30):
        await low_held.wait()
        undo = asyncio.create_task(
            undo_agent_action(
                HOUSEHOLD_ID, OWNER_ID, _action_of(real_db, "merge_foods")
            )
        )
        await bulk
        done = await undo
    assert done.status == "conflict"
    assert real_db.scalar("select count(*) from public.recipes") == 0


@pytest.mark.parametrize(
    ("undone", "refusal"),
    [
        (
            "merge_foods",
            "The fridge item Milk was changed since, so its earlier values can't be "
            "put back.",
        ),
        ("discard_fridge_item", "The food was merged, archived or deleted since."),
    ],
)
async def test_an_undo_and_a_merge_of_its_food_do_not_deadlock(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch, undone: str, refusal: str
) -> None:
    """The agent's merge holds the item's food and goes on to the item. An undo that
    held the item and waited for the food (to file the stock it corrects), or a merge
    that took the item before the food, would close the circle."""
    from foodable_api.domains.foods import tools as foods_tools
    from tests.domains.foods.conftest import call_tool as call_foods
    from tests.domains.foods.conftest import text
    from tests.domains.kitchen.conftest import call_tool as call_kitchen

    first, middle, last = (
        f"00000000-0000-4000-8000-0000000000{n}" for n in ("a1", "a5", "a9")
    )
    owner = UserActor(OWNER_ID, HOUSEHOLD_ID)
    seed_household(real_db)
    real_db.execute("update public.household_members set agents_can_delete = true")
    _add_foods(real_db, {first: "Milk a", middle: "Milk b", last: "Milk c"})
    real_db.execute(
        "insert into public.fridge_locations (id, household_id, name) "
        "values (%s, %s, 'Fridge')",
        (LOCATION_ID, HOUSEHOLD_ID),
    )
    item = "00000000-0000-4000-8000-0000000000b2"
    real_db.execute(
        "insert into public.fridge_items (id, household_id, location_id, kind, "
        "display_name, amount, unit, food_id) "
        "values (%s, %s, %s, 'food', 'Milk', 5, 'L', %s)",
        (
            item,
            HOUSEHOLD_ID,
            LOCATION_ID,
            first if undone == "merge_foods" else middle,
        ),
    )
    if undone == "merge_foods":
        gone = await call_foods(
            owner, "merge_foods", {"keep_id": middle, "drop_id": first}
        )
    else:
        gone = await call_kitchen(
            owner, "discard_fridge_item", {"id": item, "amount": 2}
        )
    assert gone.get("isError") is not True, text(gone)
    action = _action_of(real_db, undone)
    held = asyncio.Event()
    # Where the merge pauses until the undo waits. For the merge undone: with the item
    # held, which a merge that took it before the food would hold alone. For the
    # discard: with the food held and the item still to take.
    module, name = (
        (foods_tools, "_record_food_merge")
        if undone == "merge_foods"
        else (foods_tools.kitchen, "lock_food_refs")
    )
    go_on = getattr(module, name)

    async def pause(*args: Any) -> None:
        held.set()
        await _wait_for_a_blocked_session(real_db)
        await go_on(*args)

    monkeypatch.setattr(module, name, pause)
    merge = asyncio.create_task(
        call_foods(owner, "merge_foods", {"keep_id": last, "drop_id": middle})
    )
    async with asyncio.timeout(30):
        await held.wait()
        undo = asyncio.create_task(undo_agent_action(HOUSEHOLD_ID, OWNER_ID, action))
        merged = await merge
        done = await undo
    assert merged.get("isError") is not True, text(merged)
    # what it answers after the merge, too
    assert (done.status, done.message) == ("conflict", refusal)


def test_changed_columns_lists_only_what_differs() -> None:
    before = {
        "id": "1",
        "amount": 2,
        "note": "a",
        "prefs": {"x": 1, "y": 2},
        "updated_at": "t1",
    }
    after = {
        "id": "1",
        "amount": 2.0,
        "note": "b",
        "prefs": {"x": 1, "z": 3},
        "updated_at": "t2",
    }
    changes = changed_columns("grocery_lines", before, after)
    assert changes == [
        ValueChange("note", "a", "b"),
        KeysChange(
            "prefs",
            (
                guard.KeyChange("y", 2, None, True, False),
                guard.KeyChange("z", None, 3, False, True),
            ),
        ),
    ]
    patch = restore_patch(changes)
    assert patch.set == {"note": "a"}
    assert patch.json == {"prefs": guard.JsonPatch({"y": 2}, ("z",))}


def test_a_snapshot_read_from_storage_drops_anything_off_the_list() -> None:
    good = {
        "v": 1,
        "changes": [{"table": "grocery_lines", "op": "deleted", "row": {"id": "a"}}],
    }
    parsed = parse_snapshot(good)
    assert parsed is not None
    assert parsed.to_json() == good
    bad_inputs: list[object] = [
        None,
        "x",
        {"v": 2, "changes": []},
        {"v": 1, "changes": [{"table": "users", "op": "deleted", "row": {"id": "a"}}]},
        {
            "v": 1,
            "changes": [{"table": "grocery_lines", "op": "wiped", "row": {"id": "a"}}],
        },
        {
            "v": 1,
            "changes": [{"table": "grocery_lines", "op": "deleted", "row": {"x": 1}}],
        },
        {"v": 1, "changes": [], "ledger": [{"id": "a"}]},
    ]
    for bad in bad_inputs:
        assert parse_snapshot(bad) is None, bad


def test_a_snapshot_stored_before_the_plan_tables_went_still_reads_without_their_rows() -> (
    None
):
    recipe = {"id": "00000000-0000-4000-8000-0000000000c1", "household_id": "h"}
    plan = {"id": "00000000-0000-4000-8000-0000000000f1"}
    parsed = parse_snapshot(
        {
            "v": 1,
            "changes": [
                {"table": "recipes", "op": "deleted", "row": recipe},
                {"table": "recipe_plans", "op": "deleted", "row": plan},
                {"table": "plan_rules", "op": "deleted", "row": plan},
            ],
        }
    )
    assert parsed is not None
    assert [(c.table, c.op, c.row) for c in parsed.changes] == [
        ("recipes", "deleted", recipe)
    ]
    # A snapshot of nothing but plan rows has nothing to put back.
    assert (
        parse_snapshot(
            {
                "v": 1,
                "changes": [{"table": "recipe_plans", "op": "deleted", "row": plan}],
            }
        )
        is None
    )
    # Only the two dropped tables are skipped: any other table still refuses.
    assert (
        parse_snapshot(
            {
                "v": 1,
                "changes": [
                    {"table": "recipes", "op": "deleted", "row": recipe},
                    {"table": "recipe_notes", "op": "deleted", "row": plan},
                ],
            }
        )
        is None
    )


def test_conflicts_are_described_in_plain_words() -> None:
    assert describe_undo_conflict(
        Conflict("in_use", by=(guard.RowReference("grocery_lines", 1),)),
        "grocery_sections",
        {"name": "Bakery"},
    ) == (
        "The grocery section Bakery is used by 1 grocery line now; change or remove it "
        "first, or keep the grocery section."
    )
    assert (
        describe_undo_conflict(
            Conflict("missing_reference", referenced_table="users"), "meals", {}
        )
        == "The member this meal belonged to was deleted since."
    )
    assert describe_undo_conflict(
        Conflict("in_use", by=(guard.RowReference("recipe_favourites", 2),)),
        "recipes",
        {},
    ) == (
        # The TypeScript text, plural and all: an off-list table's label gets an "s".
        "This recipe is used by 2 recipe favouritess now; change or remove them first, "
        "or keep the recipe."
    )


def test_texts_match_the_typescript_server() -> None:
    assert AGENT_ACTIONS_OFF_TEXT == (
        "Any agent can delete is Off in Settings \u203a AI connections. Ask the household "
        "owner to turn it on for everyone's agents, or make this change in the app. "
        "Nothing was changed."
    )
    assert AGENT_PERSON_OFF_TEXT == (
        "Your agents can delete is Off in Settings \u203a AI connections for the person you "
        "act for. Ask them to turn it on there, or make this change in the app. "
        "Nothing was changed."
    )
    assert NOT_UNDOABLE_TEXT == (
        "This change can't be undone, but it is recorded in Settings \u203a AI connections."
    )
    assert guard.uncaptured_note(["recipe_favourites"]) == (
        " (favourites are not restored by undo)"
    )
    assert guard.with_undo("Deleted.", "") == "Deleted."
    assert json.dumps(guard.destructive_outcome(object())) == "[true, null]"


# ---------------------------------------------------------------------------
# Across the two servers: one agent_actions table, one snapshot shape.
#
# The TypeScript guard ran in a ``bun`` child against the same throwaway database:
# what it records the api undoes, and what the api records it undoes, and the two
# record the same delete in the same stored shape.

TS_GUARD = """
const input = JSON.parse(process.env.FOODABLE_CROSS_INPUT);
const src = input.src;
const { withActor } = await import(src + "/db/actor.ts");
const { run, closeSql } = await import(src + "/db/sql.ts");
const { liveAgentActionDeps } = await import(src + "/db/agent-actions.ts");
const { withAgentAction, undoAgentAction } = await import(src + "/domain/agent-actions.ts");
const user = { kind: "user", userId: input.userId, householdId: input.householdId };
let out;
try {
    if (input.mode === "record") {
        const { action } = await withActor(user, () =>
            withAgentAction(
                liveAgentActionDeps(),
                {
                    householdId: input.householdId,
                    memberId: input.userId,
                    connection: "Claude",
                    personId: input.userId,
                    role: input.role,
                },
                { tool: "delete_grocery_line", summary: input.summary },
                async (rec) => {
                    await rec.captureByIds("grocery_lines", [input.lineId], "deleted");
                    await run((tx) => tx`delete from public.grocery_lines where id = ${input.lineId}`);
                    return "done";
                },
            ),
        );
        out = { actionId: action.id };
    } else {
        out = await withActor(user, () =>
            undoAgentAction(liveAgentActionDeps(), {
                householdId: input.householdId,
                userId: input.userId,
                actionId: input.actionId,
                now: new Date(),
            }),
        );
    }
} finally {
    await closeSql();
}
console.log(JSON.stringify(out));
"""


def ts_guard(real: RealDb, tmp_path: Path, **input_: str) -> dict[str, Any]:
    """What the TypeScript guard returned once, as the given member, in a clean
    directory (no ``.env`` to load) with only the throwaway database's URLs: recorded
    at d3bb0311 (``ts_recorded``), so what it wrote is not written now."""

    def live(folder: Path) -> str:
        return ts_recorded.run_bun(
            TS_GUARD,
            cwd=tmp_path,
            env={
                "HOME": str(tmp_path),
                "DATABASE_URL": real.owner_url,
                "DATABASE_APP_URL": real.app_url,
                "FOODABLE_CROSS_INPUT": json.dumps(
                    {"src": str(folder / "src"), "householdId": HOUSEHOLD_ID, **input_}
                ),
            },
            timeout=120,
        )

    stdout = ts_recorded.answered(
        "guard", [TS_GUARD, input_], "the TypeScript guard", live, db_url=real.owner_url
    )
    return json.loads(stdout.strip().splitlines()[-1])


def line_exists(real: RealDb, line_id: str) -> bool:
    return bool(
        real.scalar(
            "select count(*) from public.grocery_lines where id = %s", (line_id,)
        )
    )


async def test_an_action_the_typescript_guard_records_is_undone_by_the_api(
    kitchen: RealDb, tmp_path: Path
) -> None:
    line = add_line(kitchen, amount=2.5)
    before = kitchen.rows(
        "select row_to_json(g) from public.grocery_lines g where id = %s", (line,)
    )
    recorded = ts_guard(
        kitchen,
        tmp_path,
        mode="record",
        userId=MEMBER_ID,
        role="member",
        lineId=line,
        summary="Deleted Milk",
    )
    assert not line_exists(kitchen, line)

    result = await undo_now(recorded["actionId"], MEMBER_ID)
    assert (result.status, result.message) == ("undone", "Undone: Deleted Milk")
    assert (
        kitchen.rows(
            "select row_to_json(g) from public.grocery_lines g where id = %s", (line,)
        )
        == before
    )
    assert stored_action(kitchen, recorded["actionId"])["undone_by"] == MEMBER_ID


async def test_an_action_the_api_records_is_undone_by_the_typescript_server(
    kitchen: RealDb, tmp_path: Path
) -> None:
    line = add_line(kitchen, amount=2.5)
    before = kitchen.rows(
        "select row_to_json(g) from public.grocery_lines g where id = %s", (line,)
    )
    _, entry = await with_agent_action(
        MEMBER, "delete_grocery_line", "Deleted Milk", delete_line_write(line)
    )
    assert not line_exists(kitchen, line)

    result = ts_guard(
        kitchen, tmp_path, mode="undo", userId=MEMBER_ID, actionId=entry.id
    )
    assert result == {"status": "undone", "message": "Undone: Deleted Milk"}
    assert (
        kitchen.rows(
            "select row_to_json(g) from public.grocery_lines g where id = %s", (line,)
        )
        == before
    )
    assert stored_action(kitchen, entry.id)["undone_by"] == MEMBER_ID


async def test_both_servers_store_one_delete_in_the_same_shape(
    kitchen: RealDb, tmp_path: Path
) -> None:
    ts_line = add_line(kitchen, amount=2.5)
    api_line = add_line(kitchen, amount=2.5)
    ts_id = ts_guard(
        kitchen,
        tmp_path,
        mode="record",
        userId=MEMBER_ID,
        role="member",
        lineId=ts_line,
        summary="Deleted Milk",
    )["actionId"]
    _, entry = await with_agent_action(
        MEMBER, "delete_grocery_line", "Deleted Milk", delete_line_write(api_line)
    )
    from_ts, from_api = stored_action(kitchen, ts_id), stored_action(kitchen, entry.id)

    per_record = {"id", "snapshot", "created_at", "undo_expires_at"}
    assert {k: v for k, v in from_ts.items() if k not in per_record} == {
        k: v for k, v in from_api.items() if k not in per_record
    }
    for record in (from_ts, from_api):
        created = datetime.fromisoformat(record["created_at"])
        assert datetime.fromisoformat(record["undo_expires_at"]) - created == timedelta(
            hours=24
        )

    ts_snapshot, api_snapshot = from_ts["snapshot"], from_api["snapshot"]
    assert ts_snapshot.keys() == api_snapshot.keys()
    [ts_change], [api_change] = ts_snapshot["changes"], api_snapshot["changes"]
    assert ts_change.keys() == api_change.keys()
    assert (ts_change["table"], ts_change["op"]) == (
        api_change["table"],
        api_change["op"],
    )
    # The rows differ only where two lines must: their ids and when they were made.
    differ = {
        k for k in ts_change["row"] if ts_change["row"][k] != api_change["row"].get(k)
    }
    assert ts_change["row"].keys() == api_change["row"].keys()
    assert differ <= {"id", "created_at", "updated_at"}
    assert ts_change["row"]["amount"] == api_change["row"]["amount"] == 2.5


# ---------------------------------------------------------------------------
# Top level only: a nested call would join the caller's transaction


async def test_an_undo_inside_an_open_run_is_refused_and_puts_nothing_back(
    kitchen: RealDb,
) -> None:
    apples = add_line(kitchen, "Apples")
    bread = add_line(kitchen, "Bread")

    async def write(rec: SnapshotRecorder) -> None:
        await rec.capture_by_ids("grocery_lines", [apples], "deleted")
        await rec.capture_by_ids("grocery_lines", [bread], "updated")
        await rec.tx.execute(
            "delete from public.grocery_lines where id = %s", (apples,)
        )
        await rec.tx.execute(
            "update public.grocery_lines set amount = 3 where id = %s", (bread,)
        )

    _, entry = await with_agent_action(MEMBER, "delete_grocery_lines", "x", write)
    kitchen.execute(
        "update public.grocery_lines set amount = 5 where id = %s", (bread,)
    )
    async with db.run(UserActor(OWNER_ID, HOUSEHOLD_ID)) as tx:
        with pytest.raises(db.OpenTransactionError, match="undo_agent_action"):
            await undo_now(entry.id)
        # The outer run keeps the identity it started with.
        sub = await tx.rows("select current_setting('request.jwt.claim.sub') as s")
    assert sub == [{"s": OWNER_ID}]
    # Not half an undo: the deleted line stays deleted, and the action can still be
    # undone at the top level.
    assert (
        kitchen.scalar(
            "select count(*) from public.grocery_lines where id = %s", (apples,)
        )
        == 0
    )
    assert kitchen.scalar("select undone_at from public.agent_actions") is None


async def test_run_destructive_inside_an_open_run_is_refused_and_writes_nothing(
    kitchen: RealDb,
) -> None:
    line = add_line(kitchen)
    actor = UserActor(MEMBER_ID, HOUSEHOLD_ID)
    async with db.run(actor):
        with pytest.raises(db.OpenTransactionError, match="run_destructive"):
            await run_destructive(
                ToolCaller(actor, client="Claude"),
                "delete_grocery_line",
                deleting(line, events=1),
            )
    assert (
        kitchen.scalar(
            "select count(*) from public.grocery_lines where id = %s", (line,)
        )
        == 1
    )
    assert kitchen.scalar("select count(*) from public.agent_actions") == 0
    assert notification_count(kitchen) == 0


# ---------------------------------------------------------------------------
# The values both guards must agree on, read from the TypeScript guard through bun.

TS_GUARD_VALUES = """
const input = JSON.parse(process.env.FOODABLE_CROSS_INPUT);
const src = input.src;
const aa = await import(src + "/domain/agent-actions.ts");
const shared = await import(src + "/mcp/shared.ts");
const { createMemorySettingsStore } = await import(src + "/domain/settings.ts");

// mcp/shared.ts keeps this one to itself: its expression is read from the source.
const source = await Bun.file(src + "/mcp/shared.ts").text();
const start = source.indexOf("const NOT_UNDOABLE_TEXT =");
if (start < 0) throw new Error("NOT_UNDOABLE_TEXT is gone from mcp/shared.ts");
const expression = source.slice(start, source.indexOf(";", start)).split("=")[1];
const notUndoable = (0, eval)(expression);

// Each undo answer, from the memory store.
const HH = "00000000-0000-4000-8000-000000000001";
const OWNER = "00000000-0000-4000-8000-000000000002";
const LINE = "00000000-0000-4000-8000-0000000000aa";
const store = aa.createMemoryAgentActionsStore();
store.__setOwner(HH, OWNER);
const settings = createMemorySettingsStore();
await settings.setMemberAgentsCanDelete(HH, OWNER, true);
const T0 = new Date("2026-03-01T12:00:00Z");
const deps = {
    store, settings, now: () => T0,
    stock: { listMovements: async () => [] }, foods: {}, recipes: {},
};
const who = { householdId: HH, memberId: OWNER, connection: "x", personId: OWNER, role: "owner" };
const tool = "delete_grocery_line";
const undo = async (actionId, now = T0) =>
    (await aa.undoAgentAction(deps, { householdId: HH, userId: OWNER, actionId, now })).message;
const undoTexts = { not_found: await undo("00000000-0000-4000-8000-0000000000ff") };
const { action: plain } = await aa.withAgentAction(deps, who, { tool, summary: "s" }, async () => 1);
undoTexts.not_undoable = await undo(plain.id);
undoTexts.expired = await undo(plain.id, new Date(T0.getTime() + 25 * 3600e3));
store.__seed("grocery_lines", { id: LINE, household_id: HH, display_name: "Milk" });
const { action } = await aa.withAgentAction(deps, who, { tool, summary: "Deleted Milk" }, async (rec) => {
    await rec.captureByIds("grocery_lines", [LINE], "deleted");
    store.__remove("grocery_lines", LINE);
    return 1;
});
undoTexts.undone = await undo(action.id);
undoTexts.already_undone = await undo(action.id);

console.log(JSON.stringify({
    tables: Object.entries(aa.AGENT_TABLES).map(([table, spec]) => [table, spec.key, spec.scope]),
    texts: {
        actionsOff: shared.AGENT_ACTIONS_OFF_TEXT,
        personOff: shared.AGENT_PERSON_OFF_TEXT,
        undoHint: aa.AGENT_UNDO_HINT,
        notUndoable,
        undo: undoTexts,
    },
    names: input.names.map((name) => [
        shared.otherPersonRefusalText(name, false),
        shared.otherPersonRefusalText(name, true),
        aa.describeUndoConflict({ kind: "changed" }, "meals", { name, display_name: "Soup" }),
        aa.describeUndoConflict({ kind: "unique" }, "foods", { name, display_name: "Soup" }),
    ]),
}));
"""


def ts_guard_values(tmp_path: Path, names: list[str | None]) -> dict[str, Any]:
    """The TypeScript guard's tables and texts, as recorded at d3bb0311."""

    def live(folder: Path) -> str:
        return ts_recorded.run_bun(
            TS_GUARD_VALUES,
            cwd=tmp_path,
            env={
                "HOME": str(tmp_path),
                "FOODABLE_CROSS_INPUT": json.dumps(
                    {"src": str(folder / "src"), "names": names}
                ),
            },
            timeout=120,
        )

    stdout = ts_recorded.answered(
        "guard", [TS_GUARD_VALUES, names], "the TypeScript guard's tables", live
    )
    # Only "\n" ends a line: the names hold characters splitlines() also splits on.
    return json.loads(stdout.strip().split("\n")[-1])


def test_the_tables_and_texts_are_the_typescript_guard_s(tmp_path: Path) -> None:
    ts = ts_guard_values(tmp_path, [])
    # Order included: it is the undo order, and a table missing here makes every
    # action TypeScript records on it not undoable from the api.
    assert ts["tables"] == [
        [table, list(spec.key), spec.scope] for table, spec in AGENT_TABLES.items()
    ]
    assert ts["texts"] == {
        "actionsOff": AGENT_ACTIONS_OFF_TEXT,
        "personOff": AGENT_PERSON_OFF_TEXT,
        "undoHint": AGENT_UNDO_HINT,
        "notUndoable": NOT_UNDOABLE_TEXT,
        "undo": {
            **{status: text for status, text in UNDO_TEXTS.items()},
            "undone": UNDO_TEXTS["undone"] + "Deleted Milk",
        },
    }


def test_names_are_trimmed_as_typescript_trims_them(tmp_path: Path) -> None:
    # JS trim() drops U+FEFF and keeps U+001C to U+001F and U+0085; str.strip() does
    # the opposite.
    names: list[str | None] = [
        None,
        "",
        "  ",
        " Sam ",
        "﻿",
        "﻿Sam﻿",
        "\x85",
        "\x1c",
        "\x1fSam\x85",
        "\u3000Sam\u2028",
    ]
    ts = ts_guard_values(tmp_path, names)
    api = [
        [
            guard.other_person_refusal_text(name, False),
            guard.other_person_refusal_text(name, True),
            describe_undo_conflict(
                Conflict("changed"), "meals", {"name": name, "display_name": "Soup"}
            ),
            describe_undo_conflict(
                Conflict("unique"), "foods", {"name": name, "display_name": "Soup"}
            ),
        ]
        for name in names
    ]
    assert api == ts["names"]


class _RollbackError(Exception):
    pass


async def test_run_destructive_joining_the_caller_s_run_rolls_back_with_it(
    kitchen: RealDb,
) -> None:
    """``joins_open_run``: two guarded steps in one caller transaction (TS's
    ``inTransaction`` around ``runDestructive``) commit or roll back together, each
    recorded as its own action."""
    first, second = add_line(kitchen, "Apples"), add_line(kitchen, "Bread")
    actor = UserActor(MEMBER_ID, HOUSEHOLD_ID)
    caller = ToolCaller(actor, client="Claude")

    async def delete_then_fail() -> None:
        async with db.run(actor):
            one = await run_destructive(
                caller, "delete_grocery_line", deleting(first), joins_open_run=True
            )
            assert not one.refused
            raise _RollbackError

    with pytest.raises(_RollbackError):
        await delete_then_fail()
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 2
    assert kitchen.scalar("select count(*) from public.agent_actions") == 0

    async with db.run(actor):
        for line in (first, second):
            done = await run_destructive(
                caller, "delete_grocery_line", deleting(line), joins_open_run=True
            )
            assert not done.refused
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 0
    assert kitchen.scalar("select count(*) from public.agent_actions") == 2


async def test_run_destructive_joining_a_run_refuses_a_write_that_notifies(
    kitchen: RealDb,
) -> None:
    """A joined step would send its notifications before the caller commits."""
    line = add_line(kitchen)
    actor = UserActor(MEMBER_ID, HOUSEHOLD_ID)
    with pytest.raises(db.OpenTransactionError, match="notif"):
        async with db.run(actor):
            await run_destructive(
                ToolCaller(actor, client="Claude"),
                "delete_grocery_line",
                deleting(line, events=1),
                joins_open_run=True,
            )
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 1
    assert notification_count(kitchen) == 0


# Appended last: the module's recorded calls keep their place on the pinned clock.
async def test_a_row_whose_parent_was_deleted_since_is_a_conflict_in_plain_words(
    kitchen: RealDb,
) -> None:
    """A deleted grocery line cannot go back once a person has deleted its store:
    the foreign key refuses the put-back, which is a conflict naming what is gone,
    and nothing is put back."""
    line = add_line(kitchen)
    _, entry = await with_agent_action(
        MEMBER, "delete_grocery_line", "x", delete_line_write(line)
    )
    kitchen.execute("delete from public.grocery_stores where id = %s", (STORE_ID,))
    out = await undo_now(entry.id)
    assert out == guard.UndoResult(
        "conflict",
        "The grocery store this grocery line belonged to was deleted since.",
    )
    assert stored_action(kitchen, entry.id)["undone_at"] is None
    assert lines(kitchen) == []
