"""core/dismissals.py: notice dismissals, their keys and their clean-up.

Ports of ``domain/notice-dismissals.test.ts``'s key cases and ``db/notice-dismissals
.test.ts``, against real Postgres; plus the guard's part: a guarded delete records the
dismissals it clears, and its undo brings them back.
"""

import asyncio
import uuid

import pytest

from foodable_api.core import dismissals
from foodable_api.core.actor import UserActor
from foodable_api.core.clock import PARITY_IDS_ENV
from foodable_api.core.db import run
from foodable_api.core.dismissals import (
    Dismissal,
    DismissalKey,
    capture_dismissals,
    dismissed_key_set,
    dismissed_on,
    key_string,
    lookup_dismissal_key,
    normalize_pair_ids,
)
from foodable_api.core.guard import (
    GuardActor,
    SnapshotRecorder,
    undo_agent_action,
    with_agent_action,
)
from foodable_api.core.ids import PARITY_ID_NAMESPACE, set_parity_call
from tests.core.conftest import (
    HOUSEHOLD_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    seed_household,
)

A = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
B = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)


def test_normalize_pair_ids_orders_uuids() -> None:
    assert normalize_pair_ids(A, B) == (B, A)
    assert normalize_pair_ids(B, A) == (B, A)
    assert normalize_pair_ids(A, A) == (A, "")


def test_a_pair_dismissal_is_found_from_either_food_side() -> None:
    from_a = lookup_dismissal_key("fridge.expiring", "food", A, B, pair=True)
    from_b = lookup_dismissal_key("fridge.expiring", "food", B, A, pair=True)
    assert from_a == from_b == DismissalKey("fridge.expiring", "food", B, A)


def test_a_code_that_is_not_a_pair_keeps_its_subject_and_related_id() -> None:
    assert lookup_dismissal_key("fridge.expiring", "food", A, B) == DismissalKey(
        "fridge.expiring", "food", A, B
    )
    assert lookup_dismissal_key("fridge.expiring", "fridge_item", A) == DismissalKey(
        "fridge.expiring", "fridge_item", A, ""
    )


def test_the_key_string_names_every_part() -> None:
    key = DismissalKey("fridge.expiring", "food", B, A)
    assert key_string(key) == f"fridge.expiring|food|{B}|{A}"
    row = Dismissal("d1", HOUSEHOLD_ID, "fridge.expiring", "food", B, A, None, "now")
    assert dismissed_key_set([row]) == {key_string(key)}
    assert dismissed_on("food", [B])(row) is True
    assert dismissed_on("food", [A])(row) is False
    assert dismissed_on("fridge_item", [B])(row) is False


# --- against Postgres ------------------------------------------------------------------


async def test_concurrent_inserts_return_the_same_row(real_db: RealDb) -> None:
    seed_household(real_db)
    key = DismissalKey("fridge.expiring", "fridge_item", str(uuid.uuid4()))

    async def dismiss() -> Dismissal:
        async with run(OWNER) as tx:
            return await dismissals.insert(tx, HOUSEHOLD_ID, key, OWNER_ID)

    first, second = await asyncio.gather(dismiss(), dismiss())
    assert first.id == second.id
    assert real_db.scalar("select count(*) from public.notice_dismissals") == 1


async def test_a_weigh_in_dismissal_for_a_member_is_stored_and_read_back(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    key = DismissalKey("nutrition.weigh_in_due", "member", MEMBER_ID, "2026-11-01")
    async with run(UserActor(MEMBER_ID, HOUSEHOLD_ID)) as tx:
        row = await dismissals.insert(tx, HOUSEHOLD_ID, key, MEMBER_ID)
        assert row.subject_kind == "member"
        assert row.dismissed_by == MEMBER_ID
        listed = await dismissals.list_for_household(tx, HOUSEHOLD_ID)
    assert [d.key for d in listed] == [key]


async def test_a_new_dismissal_takes_its_id_from_the_id_seam(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_household(real_db)
    monkeypatch.setenv(PARITY_IDS_ENV, "1")
    set_parity_call(9)
    key = DismissalKey("nutrition.weigh_in_due", "member", MEMBER_ID, "2026-11-01")
    try:
        async with run(UserActor(MEMBER_ID, HOUSEHOLD_ID)) as tx:
            row = await dismissals.insert(tx, HOUSEHOLD_ID, key, MEMBER_ID)
    finally:
        set_parity_call(0)
    assert row.id == str(uuid.uuid5(uuid.UUID(PARITY_ID_NAMESPACE), "9#0"))


async def test_delete_by_key_and_by_id(real_db: RealDb) -> None:
    seed_household(real_db)
    one = DismissalKey("fridge.expiring", "fridge_item", str(uuid.uuid4()))
    two = DismissalKey("fridge.expiring", "fridge_item", str(uuid.uuid4()))
    async with run(OWNER) as tx:
        await dismissals.insert(tx, HOUSEHOLD_ID, one, OWNER_ID)
        stored_two = await dismissals.insert(tx, HOUSEHOLD_ID, two, OWNER_ID)
        assert await dismissals.delete(tx, HOUSEHOLD_ID, one) is True
        assert await dismissals.delete(tx, HOUSEHOLD_ID, one) is False
        assert await dismissals.delete_by_id(tx, HOUSEHOLD_ID, stored_two.id) is True
        assert await dismissals.list_for_household(tx, HOUSEHOLD_ID) == []


async def test_food_clean_up_drops_the_food_s_own_and_its_pairs(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    other = str(uuid.uuid4())
    async with run(OWNER) as tx:
        await dismissals.insert(
            tx, HOUSEHOLD_ID, DismissalKey("foods.duplicate", "food", A), OWNER_ID
        )
        # A pair stored under the smaller id, naming this food as the larger.
        await dismissals.insert(
            tx, HOUSEHOLD_ID, DismissalKey("foods.duplicate", "food", B, A), OWNER_ID
        )
        await dismissals.insert(
            tx, HOUSEHOLD_ID, DismissalKey("foods.duplicate", "food", other), OWNER_ID
        )
        await dismissals.cleanup_for_food(tx, HOUSEHOLD_ID, A)
        left = await dismissals.list_for_household(tx, HOUSEHOLD_ID)
    assert [d.subject_id for d in left] == [other]


async def test_location_clean_up_drops_the_dismissals_of_its_items(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    location, food, item = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    real_db.execute(
        "insert into public.fridge_locations (id, household_id, name) values (%s, %s, 'Shelf')",
        (location, HOUSEHOLD_ID),
    )
    real_db.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name) "
        "values (%s, %s, 'food', 'Tea', 'tea')",
        (food, HOUSEHOLD_ID),
    )
    real_db.execute(
        "insert into public.fridge_items (id, household_id, location_id, kind, "
        "display_name, amount, unit, food_id) values (%s, %s, %s, 'food', 'Tea', 1, 'g', %s)",
        (item, HOUSEHOLD_ID, location, food),
    )
    elsewhere = DismissalKey("fridge.expiring", "fridge_item", str(uuid.uuid4()))
    async with run(OWNER) as tx:
        await dismissals.insert(
            tx,
            HOUSEHOLD_ID,
            DismissalKey("fridge.expiring", "fridge_item", item),
            OWNER_ID,
        )
        await dismissals.insert(tx, HOUSEHOLD_ID, elsewhere, OWNER_ID)
        await dismissals.cleanup_for_fridge_location(tx, HOUSEHOLD_ID, location)
        left = await dismissals.list_for_household(tx, HOUSEHOLD_ID)
    assert [d.key for d in left] == [elsewhere]


async def test_a_guarded_delete_records_the_dismissals_it_clears_and_undo_restores_them(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    real_db.execute("update public.household_members set agents_can_delete = true")
    line = str(uuid.uuid4())
    key = DismissalKey("grocery.duplicate", "grocery_line", line)
    async with run(OWNER) as tx:
        before = await dismissals.insert(tx, HOUSEHOLD_ID, key, OWNER_ID)

    async def write(rec: SnapshotRecorder) -> int:
        captured = await capture_dismissals(
            rec, HOUSEHOLD_ID, dismissed_on("grocery_line", [line])
        )
        await dismissals.cleanup_for_subject(rec.tx, HOUSEHOLD_ID, "grocery_line", line)
        return captured

    actor = GuardActor(
        household_id=HOUSEHOLD_ID,
        member_id=OWNER_ID,
        connection="Claude",
        person_id=OWNER_ID,
        role="owner",
    )
    captured, entry = await with_agent_action(
        actor, "delete_grocery_line", "Removed", write
    )
    assert captured == 1
    assert real_db.scalar("select count(*) from public.notice_dismissals") == 0

    result = await undo_agent_action(HOUSEHOLD_ID, OWNER_ID, entry.id)
    assert result.status == "undone"
    async with run(OWNER) as tx:
        [after] = await dismissals.list_for_household(tx, HOUSEHOLD_ID)
    assert after == before
