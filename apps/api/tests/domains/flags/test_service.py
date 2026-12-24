"""Switching ``strict-macros`` on while a food has no numbers, as the owner on the
``foodable_app`` pool (row level security applies)."""

import asyncio
from typing import Any

import psycopg
import pytest

from foodable_api.core import db
from foodable_api.core import flags as core_flags
from foodable_api.core.actor import SystemActor, UserActor
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.auth.viewer import Viewer
from foodable_api.core.db import Pools, run
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.flags import CACHE
from foodable_api.domains.flags import repository, service
from tests.core.conftest import (
    HOUSEHOLD_ID,
    OTHER_HOUSEHOLD_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    seed_household,
    served,
)
from tests.domains.foods.conftest import recorded_statements
from tests.support.pg import APP_ROLE

STRICT = "strict-macros"
FLAGS = "/api/v1/flags"
LINES = "/api/v1/kitchen/grocery-lines"


@pytest.fixture
def kitchen(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    return real_db


def add_food(
    real: RealDb,
    n: int,
    name: str,
    *,
    household: str = HOUSEHOLD_ID,
    kind: str = "food",
    complete: bool = False,
    archived: bool = False,
    under: str | None = None,
) -> str:
    """A food row; ``under`` files it as a product of that plain food."""
    food_id = f"00000000-0000-4000-8000-0b{n:010d}"
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "calories, protein_g, carbs_g, fat_g, nutrition_source, archived_at, "
        "generic_food_id) "
        "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
        "case when %s then now() end, %s)",
        (
            food_id,
            household,
            kind,
            name,
            f"{name.lower()}-{n}",
            *((100, 5, 20, 3) if complete else (None,) * 4),
            "manual" if complete else None,
            archived,
            under,
        ),
    )
    return food_id


def matched(real: RealDb) -> None:
    """The ingredient match has run."""
    real.execute(
        "insert into public.off_sync_state (id, concepts_assigned_at) "
        "values (1, now()) on conflict (id) do update "
        "set concepts_assigned_at = excluded.concepts_assigned_at"
    )


def no_state_row(real: RealDb) -> None:
    """The sync has never written its state row; the test databases come with one."""
    real.execute("delete from public.off_sync_state")


def not_matched(real: RealDb) -> None:
    """The sync has a state row and has not matched yet."""
    real.execute(
        "insert into public.off_sync_state (id, concepts_assigned_at) "
        "values (1, null) on conflict (id) do update "
        "set concepts_assigned_at = null"
    )


async def put(real: RealDb, name: str, value: bool, user_id: str = OWNER_ID) -> Any:
    token = await create_session(user_id, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.put(f"{FLAGS}/{name}", json={"value": value})


def stored(real: RealDb) -> list[tuple[Any, ...]]:
    return real.rows(
        "select name, value::text, updated_at, updated_by from "
        "public.feature_flag_values order by name"
    )


# ---- before the match, and after it


WAIT_OR_GIVE = (
    "Foods have not been matched to their ingredients yet. The match may fill in "
    "plain foods but never products: wait for it, or give each its numbers in Saved "
    "foods or archive it (a product only that way), then switch this on again."
)
MISSING = "are missing calories, protein, carbs or fat"
NOT_READY = f"2 foods {MISSING}: Bran, Oats. {WAIT_OR_GIVE}"


async def test_before_the_match_has_run_it_names_the_foods_and_does_not_only_say_wait(
    kitchen: RealDb,
) -> None:
    add_food(kitchen, 1, "Oats")
    add_food(kitchen, 2, "Bran")
    add_food(kitchen, 3, "Rice", complete=True)
    no_state_row(kitchen)
    res = await put(kitchen, STRICT, True)
    assert res.status_code == 409, res.text
    body = res.json()
    assert body["code"] == "numbers_not_ready"
    assert (body["count"], body["names"]) == (2, ["Bran", "Oats"])
    assert body["detail"] == NOT_READY
    assert stored(kitchen) == []
    # The same where the sync has a state row that has not matched yet.
    not_matched(kitchen)
    res = await put(kitchen, STRICT, True)
    body = res.json()
    assert (res.status_code, body["code"]) == (409, "numbers_not_ready")
    assert (body["count"], body["names"], body["detail"]) == (
        2,
        ["Bran", "Oats"],
        NOT_READY,
    )
    assert stored(kitchen) == []
    # A deploy whose match never runs: once each food has its numbers it goes on.
    kitchen.execute(
        "update public.foods set calories = 100, protein_g = 5, carbs_g = 20, "
        "fat_g = 3, nutrition_source = 'manual' where household_id = %s",
        (HOUSEHOLD_ID,),
    )
    res = await put(kitchen, STRICT, True)
    assert res.status_code == 200, res.text
    assert kitchen.rows("select concepts_assigned_at from public.off_sync_state") == [
        (None,)
    ]
    assert [(n, v) for n, v, *_ in stored(kitchen)] == [(STRICT, "true")]


async def test_with_only_a_product_listed_before_the_match_waiting_is_not_promised(
    kitchen: RealDb,
) -> None:
    """The match fills in plain foods and never a product, so a household whose
    only food without numbers is a product reads the same text as any other: one
    that says a product is not filled in, and what to do instead."""
    oats = add_food(kitchen, 1, "Oats", complete=True)
    add_food(kitchen, 2, "Oats Brand", under=oats)
    res = await put(kitchen, STRICT, True)
    assert res.status_code == 409, res.text
    body = res.json()
    assert body["code"] == "numbers_not_ready"
    assert (body["count"], body["names"]) == (1, ["Oats Brand"])
    assert (
        body["detail"]
        == f"1 food is missing calories, protein, carbs or fat: Oats Brand. {WAIT_OR_GIVE}"
    )
    assert "never products" in body["detail"]
    assert stored(kitchen) == []


@pytest.mark.parametrize("size", [20, 21, 25])
async def test_before_the_match_the_count_is_of_all_and_the_names_are_the_first_twenty(
    kitchen: RealDb, size: int
) -> None:
    for n in range(size):
        add_food(kitchen, n, f"Food {n:02d}")
    res = await put(kitchen, STRICT, True)
    assert res.status_code == 409, res.text
    body = res.json()
    assert body["code"] == "numbers_not_ready"
    assert body["count"] == size
    assert body["names"] == [f"Food {n:02d}" for n in range(20)]
    # Nothing is said of more at 20, "1 more" at 21.
    more = f" and {size - 20} more" if size > 20 else ""
    assert body["detail"].startswith(
        f"{size} foods {MISSING}: "
        + ", ".join(f"Food {n:02d}" for n in range(20))
        + f"{more}. Foods have not been matched to their ingredients yet"
    )


async def test_after_the_match_it_names_the_count_and_the_first_twenty_foods_by_name(
    kitchen: RealDb,
) -> None:
    matched(kitchen)
    for n in range(25):
        add_food(kitchen, n, f"Food {n:02d}")
    add_food(kitchen, 100, "banana")
    add_food(kitchen, 101, "Banana split")
    add_food(kitchen, 102, "Rice", complete=True)
    add_food(kitchen, 103, "Foil", kind="supply")
    add_food(kitchen, 104, "Old", archived=True)
    add_food(kitchen, 105, "Theirs", household=OTHER_HOUSEHOLD_ID)
    res = await put(kitchen, STRICT, True)
    assert res.status_code == 409, res.text
    body = res.json()
    assert body["code"] == "foods_without_numbers"
    assert body["count"] == 27
    assert body["names"] == ["banana", "Banana split"] + [
        f"Food {n:02d}" for n in range(18)
    ]
    assert body["detail"] == (
        "27 foods are missing calories, protein, carbs or fat: banana, Banana split, "
        + ", ".join(f"Food {n:02d}" for n in range(18))
        + " and 7 more. Give each its numbers in Saved foods, or archive it, then "
        "switch this on again."
    )
    assert stored(kitchen) == []


async def test_one_food_left_is_named_in_the_singular(kitchen: RealDb) -> None:
    matched(kitchen)
    add_food(kitchen, 1, "Oats")
    body = (await put(kitchen, STRICT, True)).json()
    assert (body["count"], body["names"]) == (1, ["Oats"])
    assert body["detail"].startswith(
        "1 food is missing calories, protein, carbs or fat: Oats."
    )


@pytest.mark.parametrize("state", ["no row", "not matched", "matched"])
async def test_with_no_food_left_it_goes_on_whether_or_not_the_match_has_run(
    kitchen: RealDb, state: str
) -> None:
    add_food(kitchen, 1, "Rice", complete=True)
    add_food(kitchen, 2, "Foil", kind="supply")
    add_food(kitchen, 3, "Theirs", household=OTHER_HOUSEHOLD_ID)
    if state == "no row":
        no_state_row(kitchen)
    if state == "not matched":
        not_matched(kitchen)
    if state == "matched":
        matched(kitchen)
    res = await put(kitchen, STRICT, True)
    assert res.status_code == 200, res.text
    assert (res.json()["value"], res.json()["is_set"]) == (True, True)
    assert [(n, v) for n, v, *_ in stored(kitchen)] == [(STRICT, "true")]


async def test_a_person_s_request_cannot_read_the_sync_table(kitchen: RealDb) -> None:
    """Row level security shows the person's role none of its rows (or refuses the
    read), so the match can only be read as the system."""
    matched(kitchen)
    try:
        async with run(UserActor(OWNER_ID, HOUSEHOLD_ID)) as tx:
            seen = await tx.fetch(
                "select concepts_assigned_at from public.off_sync_state"
            )
    except psycopg.errors.InsufficientPrivilege:
        seen = []
    assert seen == []
    async with run(UserActor(OWNER_ID, HOUSEHOLD_ID)) as tx:
        assert (await tx.fetch("select current_user as u"))[0]["u"] == APP_ROLE
    async with run(SystemActor()) as tx:
        assert await repository.concepts_assigned_at(tx) is not None


def test_the_flag_says_a_food_missing_a_macro_keeps_it_from_going_on() -> None:
    """A food with one to three macros is listed too, so its text is not "no
    numbers"."""
    assert (
        "can't be switched on while a food is missing calories, protein, carbs or "
        "fat" in core_flags.FLAGS[STRICT].why
    )


# ---- the check and the store


async def test_a_refusal_stores_nothing_and_leaves_the_flag_cache_as_it_was(
    kitchen: RealDb,
) -> None:
    matched(kitchen)
    add_food(kitchen, 1, "Oats")
    kitchen.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, 'mcp-share-links', 'true'::jsonb)",
        (HOUSEHOLD_ID,),
    )
    before_rows = stored(kitchen)
    cached = await CACHE.stored(HOUSEHOLD_ID)
    res = await put(kitchen, STRICT, True)
    assert res.status_code == 409
    assert stored(kitchen) == before_rows
    assert await CACHE.stored(HOUSEHOLD_ID) is cached


async def test_a_switch_that_goes_through_forgets_the_cached_flags(
    kitchen: RealDb,
) -> None:
    cached = await CACHE.stored(HOUSEHOLD_ID)
    assert STRICT not in cached
    assert (await put(kitchen, STRICT, True)).status_code == 200
    assert (await CACHE.stored(HOUSEHOLD_ID))[STRICT] is True


async def test_on_already_and_set_on_again_checks_the_foods_again(
    kitchen: RealDb,
) -> None:
    matched(kitchen)
    assert (await put(kitchen, STRICT, True)).status_code == 200
    add_food(kitchen, 1, "Oats")
    before = stored(kitchen)
    res = await put(kitchen, STRICT, True)
    assert (res.status_code, res.json()["code"]) == (409, "foods_without_numbers")
    assert stored(kitchen) == before
    assert before[0][1] == "true"


async def test_off_and_on_again_checks_the_list_again(kitchen: RealDb) -> None:
    matched(kitchen)
    assert (await put(kitchen, STRICT, True)).status_code == 200
    add_food(kitchen, 1, "Oats")
    assert (await put(kitchen, STRICT, False)).status_code == 200
    res = await put(kitchen, STRICT, True)
    assert (res.status_code, res.json()["code"]) == (409, "foods_without_numbers")
    assert [(n, v) for n, v, *_ in stored(kitchen)] == [(STRICT, "false")]


# ---- what else it leaves alone


def shape(seen: list[str], name: str) -> list[str]:
    return [text.replace(name, "<flag>") for text in seen]


async def test_switching_off_and_any_other_flag_run_the_statements_they_ran_before(
    kitchen: RealDb,
) -> None:
    add_food(kitchen, 1, "Oats")
    assert (await put(kitchen, "mcp-share-links", True)).status_code == 200
    with recorded_statements() as other_off:
        assert (await put(kitchen, "mcp-share-links", False)).status_code == 200
    with recorded_statements() as strict_off:
        assert (await put(kitchen, STRICT, False)).status_code == 200
    assert shape(strict_off, STRICT) == shape(other_off, "mcp-share-links")
    everything = " ".join(other_off + strict_off)
    assert "off_sync_state" not in everything
    assert "public.foods" not in everything


# ---- two pools: one connection is never held for the other


async def test_the_sync_s_column_is_read_after_the_person_s_transaction_has_ended(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pools of one connection each: the read of the sync's table is made as the
    system once the viewer's transaction has closed and its connection is back, so
    one connection is never held while the other pool is asked for one."""
    matched(kitchen)
    add_food(kitchen, 1, "Oats")
    monkeypatch.setattr(db, "POOL_MAX_SIZE", 1)
    pools = await Pools.open(kitchen.owner_url, kitchen.app_url)
    db.install(pools)
    free: list[bool] = []
    original = repository.concepts_assigned_at

    async def watch(tx: Any) -> Any:
        stats = pools.app.get_stats()
        free.append(stats["pool_available"] == stats["pool_size"] >= 1)
        return await original(tx)

    monkeypatch.setattr(repository, "concepts_assigned_at", watch)
    viewer = Viewer(OWNER_ID, None, "s", HOUSEHOLD_ID, "Home", "owner")
    try:
        async with asyncio.timeout(15):
            with pytest.raises(ApiError) as refused:
                await service.set_flag(viewer, STRICT, True)
    finally:
        db.install(kitchen.pools)
        await pools.close()
    assert refused.value.code == Code.foods_without_numbers
    assert free == [True]


# ---- a food that turns up later, with the flag on


async def test_a_food_without_numbers_that_turns_up_later_leaves_the_flag_on(
    kitchen: RealDb,
) -> None:
    matched(kitchen)
    old = add_food(kitchen, 1, "Old bag")
    assert (await put(kitchen, STRICT, True)).status_code == 409
    # Archived, it is no longer a food without numbers, and the switch goes through.
    kitchen.execute("update public.foods set archived_at = now() where id = %s", (old,))
    assert (await put(kitchen, STRICT, True)).status_code == 200
    # A restored archive, and a food a later write made by name.
    kitchen.execute("update public.foods set archived_at = null where id = %s", (old,))
    new = add_food(kitchen, 2, "To taste")
    kitchen.execute(
        "insert into public.grocery_stores (id, household_id, name, sort_order) "
        "values (%s, %s, 'Costco', 0)",
        ("00000000-0000-4000-8000-0b00000000f1", HOUSEHOLD_ID),
    )
    CACHE.invalidate()
    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(kitchen), kitchen) as client:
        client.cookies.set("nm_session", token)
        flags = (await client.get(FLAGS)).json()["flags"]
        assert {f["name"]: f["value"] for f in flags}[STRICT] is True
        for food_id, name in ((old, "Old bag"), (new, "To taste")):
            res = await client.post(LINES, json={"kind": "food", "food_id": food_id})
            assert res.status_code == 400, res.text
            body = res.json()
            assert (body["code"], body["name"], body["food_id"]) == (
                "needs_macros",
                name,
                food_id,
            )
    assert [(n, v) for n, v, *_ in stored(kitchen)] == [(STRICT, "true")]
