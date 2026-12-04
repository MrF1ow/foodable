"""kitchen/repository.py: the store, section, grocery-line and restock SQL, on the
real schema, and the advisory lock a grocery add takes (the same key and bigint as
the TypeScript server's, from ``tests/fixtures/advisory_locks.json``)."""

import json
from pathlib import Path
from typing import Any

import pytest

from foodable_api.core.actor import SystemActor, UserActor
from foodable_api.core.db import run
from foodable_api.domains.kitchen import repository as repo
from foodable_api.domains.kitchen import service
from tests.core.conftest import (
    HOUSEHOLD_ID,
    OTHER_HOUSEHOLD_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
)
from tests.domains.kitchen.conftest import (
    DAIRY,
    EGGS,
    MILK,
    OTHER_SECTION,
    OTHER_STORE,
    PRODUCE,
    SECOND_OTHER,
    SECOND_STORE,
    STORE,
)

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
OTHER = UserActor(OTHER_OWNER_ID, OTHER_HOUSEHOLD_ID)
FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
HELD = (
    "select mode, ((classid::bigint << 32) | objid::bigint)::text as key "
    "from pg_locks where locktype = 'advisory' and pid = pg_backend_pid()"
)


def _line(
    line_id: str, food_id: str, section_id: str = DAIRY, **over: Any
) -> dict[str, Any]:
    return service.line_to_row(
        service.Line(
            id=line_id,
            household_id=HOUSEHOLD_ID,
            store_id=over.get("store_id", STORE),
            section_id=section_id,
            kind="food",
            display_name=over.get("name", "Eggs"),
            amount=12,
            unit="each",
            food_id=food_id,
            checked=over.get("checked", False),
            source="manual",
            source_fridge_item_id=None,
            note=None,
        )
    )


def _id(n: int) -> str:
    return f"00000000-0000-4000-8000-0d{n:010d}"


# ---- the grocery add's advisory lock


async def test_a_grocery_add_takes_the_lock_the_typescript_server_takes(
    kitchen: RealDb,
) -> None:
    fixture = json.loads((FIXTURES / "advisory_locks.json").read_text())
    (entry,) = [
        e for e in fixture["hashed"] if e["source"].endswith("insertLineUnlessListed")
    ]
    assert entry["form"] == "xact"
    assert repo.grocery_line_key(HOUSEHOLD_ID, STORE, EGGS) == entry["key"]
    async with run(OWNER) as tx:
        await repo.insert_line_unless_listed(tx, _line(_id(1), EGGS), EGGS, [EGGS])
        assert [tuple(r.values()) for r in await tx.fetch(HELD)] == [
            ("ExclusiveLock", entry["hash"])
        ]


async def test_a_second_add_of_the_family_finds_the_unticked_line(
    kitchen: RealDb,
) -> None:
    async with run(OWNER) as tx:
        first, existed = await repo.insert_line_unless_listed(
            tx, _line(_id(1), EGGS), EGGS, [EGGS]
        )
        assert existed is False
        again, existed = await repo.insert_line_unless_listed(
            tx, _line(_id(2), EGGS), EGGS, [EGGS]
        )
        assert (again["id"], existed) == (first["id"], True)
        # A ticked line, or one at another store, is not "already listed".
        await repo.update_line(tx, {**_line(_id(1), EGGS), "checked": True})
        _third, existed = await repo.insert_line_unless_listed(
            tx, _line(_id(3), EGGS), EGGS, [EGGS]
        )
        assert existed is False
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 2


async def test_a_line_of_another_household_is_neither_changed_nor_deleted(
    kitchen: RealDb,
) -> None:
    async with run(OWNER) as tx:
        await repo.insert_line(tx, _line(_id(1), EGGS))
    async with run(OTHER) as tx:
        assert (
            await repo.update_line(tx, {**_line(_id(1), EGGS), "checked": True}) is None
        )
        assert await repo.delete_line(tx, HOUSEHOLD_ID, _id(1)) is False
    assert kitchen.scalar("select checked from public.grocery_lines") is False


# ---- the stock ledger


def _movement(n: int, food_id: str, at: str) -> dict[str, Any]:
    return {
        "id": _id(100 + n),
        "household_id": HOUSEHOLD_ID,
        "food_id": food_id,
        "fridge_item_id": None,
        "delta": 1,
        "unit": "each",
        "reason": "adjust",
        "grocery_line_id": None,
        "recipe_id": None,
        "meal_id": None,
        "actor_user_id": None,
        "created_at": at,
    }


async def test_movements_filter_on_the_food_and_the_instant_together(
    kitchen: RealDb,
) -> None:
    # ``listMovementRows`` with both: that food's rows at or after the instant.
    async with run(OWNER) as tx:
        for n, (food, at) in enumerate(
            [
                (EGGS, "2026-11-01T10:00:00Z"),
                (EGGS, "2026-11-03T10:00:00Z"),
                (MILK, "2026-11-04T10:00:00Z"),
                (EGGS, "2026-11-05T10:00:00Z"),
            ]
        ):
            await repo.insert_movement(tx, _movement(n, food, at))
        rows = await repo.list_movements(
            tx, HOUSEHOLD_ID, food_id=EGGS, since="2026-11-03T10:00:00Z"
        )
    assert [r["id"] for r in rows] == [_id(103), _id(101)]


# ---- stores and sections


async def test_stores_are_added_renamed_and_listed_in_order(kitchen: RealDb) -> None:
    async with run(OWNER) as tx:
        await repo.insert_store(
            tx,
            {
                "id": _id(9),
                "household_id": HOUSEHOLD_ID,
                "name": "Deli",
                "sort_order": 0,
            },
        )
        renamed = await repo.rename_store(tx, HOUSEHOLD_ID, _id(9), "The deli")
        assert renamed is not None
        assert renamed["name"] == "The deli"
        assert await repo.rename_store(tx, HOUSEHOLD_ID, OTHER_STORE, "Mine") is None
        listed = [r["name"] for r in await repo.list_stores(tx, HOUSEHOLD_ID)]
    # Same sort order: by name.
    assert listed == ["Corner shop", "The deli", "Market"]
    assert (
        kitchen.scalar(
            "select name from public.grocery_stores where id = %s", (OTHER_STORE,)
        )
        == "Theirs"
    )


async def test_a_section_is_read_added_and_changed_within_its_household(
    kitchen: RealDb,
) -> None:
    async with run(OWNER) as tx:
        assert (await repo.get_section(tx, HOUSEHOLD_ID, DAIRY) or {})[
            "name"
        ] == "Dairy"
        assert (
            await repo.get_section(
                tx, HOUSEHOLD_ID, "00000000-0000-4000-8000-040000000009"
            )
            is None
        )
        added = await repo.insert_section(
            tx,
            {
                "id": _id(7),
                "household_id": HOUSEHOLD_ID,
                "store_id": STORE,
                "name": "Snacks",
                "sort_order": 3,
                "hidden": False,
                "is_other": False,
            },
        )
        changed = await repo.update_section(
            tx, {**added, "name": "Crisps", "hidden": True}
        )
        assert changed is not None
        assert (changed["name"], changed["hidden"]) == ("Crisps", True)
        names = [r["name"] for r in await repo.list_sections(tx, STORE)]
    assert names == ["Produce", "Dairy", "Other", "Crisps"]


async def test_a_section_with_a_line_in_it_is_not_deleted(kitchen: RealDb) -> None:
    async with run(OWNER) as tx:
        await repo.insert_line(tx, _line(_id(1), EGGS, PRODUCE))
    with pytest.raises(repo.ListChangedError):
        async with run(OWNER) as tx:
            await repo.delete_section(tx, HOUSEHOLD_ID, PRODUCE)
    # The rollback kept the section and its line.
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 1
    async with run(OWNER) as tx:
        assert await repo.delete_section(tx, HOUSEHOLD_ID, DAIRY) is True
        assert await repo.delete_section(tx, HOUSEHOLD_ID, DAIRY) is False


async def test_a_store_deletion_moves_or_deletes_its_lines_then_the_store(
    kitchen: RealDb,
) -> None:
    async with run(OWNER) as tx:
        await repo.insert_line(tx, _line(_id(1), EGGS))
        await repo.insert_line(tx, _line(_id(2), MILK, name="Milk"))
        await repo.set_grocery_preferences(tx, HOUSEHOLD_ID, STORE, True)
    # A plan that leaves a line out finds the list changed, and changes nothing.
    with pytest.raises(repo.ListChangedError):
        async with run(OWNER) as tx:
            await repo.apply_store_deletion(
                tx, HOUSEHOLD_ID, STORE, SECOND_STORE, [(_id(1), SECOND_OTHER)], []
            )
    assert (
        kitchen.scalar(
            "select count(*) from public.grocery_stores where id = %s", (STORE,)
        )
        == 1
    )
    async with run(OWNER) as tx:
        assert await repo.apply_store_deletion(
            tx, HOUSEHOLD_ID, STORE, SECOND_STORE, [(_id(1), SECOND_OTHER)], [_id(2)]
        )
        assert not await repo.apply_store_deletion(
            tx, HOUSEHOLD_ID, STORE, None, [], []
        )
        # A move to a store this household does not hold is refused.
        assert not await repo.apply_store_deletion(
            tx, HOUSEHOLD_ID, SECOND_STORE, OTHER_STORE, [], []
        )
    assert kitchen.rows(
        "select id::text, store_id::text, section_id::text from public.grocery_lines"
    ) == [(_id(1), SECOND_STORE, SECOND_OTHER)]
    prefs = kitchen.scalar(
        "select household_preferences from public.households where id = %s",
        (HOUSEHOLD_ID,),
    )
    assert "grocery.default_store_id" not in prefs
    assert prefs["grocery.use_usual_store"] is True
    assert (
        kitchen.scalar(
            "select count(*) from public.grocery_sections where store_id = %s", (STORE,)
        )
        == 0
    )


async def test_the_store_order_is_written_only_for_exactly_the_household_s_stores(
    kitchen: RealDb,
) -> None:
    async with run(OWNER) as tx:
        assert not await repo.write_store_order(tx, HOUSEHOLD_ID, [SECOND_STORE])
        assert not await repo.write_store_order(
            tx, HOUSEHOLD_ID, [SECOND_STORE, OTHER_STORE]
        )
        assert await repo.write_store_order(tx, HOUSEHOLD_ID, [SECOND_STORE, STORE])
        assert [r["id"] for r in await repo.list_stores(tx, HOUSEHOLD_ID)] == [
            SECOND_STORE,
            STORE,
        ]


async def test_grocery_preferences_set_and_clear_the_default_store(
    kitchen: RealDb,
) -> None:
    async with run(OWNER) as tx:
        saved = await repo.set_grocery_preferences(
            tx, HOUSEHOLD_ID, SECOND_STORE, False
        )
        assert (
            saved["grocery.default_store_id"],
            saved["grocery.use_usual_store"],
        ) == (
            SECOND_STORE,
            False,
        )
        cleared = await repo.set_grocery_preferences(tx, HOUSEHOLD_ID, None, True)
        assert "grocery.default_store_id" not in cleared
        assert cleared["grocery.use_usual_store"] is True
        assert await repo.grocery_preferences(tx, HOUSEHOLD_ID) == cleared
    async with run(OTHER) as tx:
        assert await repo.set_grocery_preferences(tx, HOUSEHOLD_ID, None, True) is None


# ---- the restock runner


def _restock(real: RealDb, household_id: str, restock: dict[str, Any]) -> None:
    real.execute(
        "update public.households set household_preferences = "
        "coalesce(household_preferences, '{}'::jsonb) || jsonb_build_object("
        "'restock', %s::jsonb) where id = %s",
        (json.dumps(restock), household_id),
    )


async def test_only_households_with_restock_on_are_listed(kitchen: RealDb) -> None:
    _restock(kitchen, HOUSEHOLD_ID, {"enabled": True})
    _restock(kitchen, OTHER_HOUSEHOLD_ID, {"enabled": False})
    async with run(SystemActor()) as tx:
        found = await repo.restock_enabled_households(tx)
    assert [r["id"] for r in found] == [HOUSEHOLD_ID]


async def test_a_day_s_run_is_claimed_once(kitchen: RealDb) -> None:
    _restock(kitchen, HOUSEHOLD_ID, {"enabled": True, "weekday": 1})
    async with run(OWNER) as tx:
        assert await repo.claim_restock_run(tx, HOUSEHOLD_ID, "2026-11-30")
        assert not await repo.claim_restock_run(tx, HOUSEHOLD_ID, "2026-11-30")
        assert not await repo.claim_restock_run(tx, HOUSEHOLD_ID, "2026-11-29")
        await repo.set_restock_added(tx, HOUSEHOLD_ID, 3)
        assert await repo.claim_restock_run(tx, HOUSEHOLD_ID, "2026-12-07")
    restock = kitchen.scalar(
        "select household_preferences->'restock' from public.households where id = %s",
        (HOUSEHOLD_ID,),
    )
    assert restock == {
        "enabled": True,
        "weekday": 1,
        "lastRunOn": "2026-12-07",
        "lastRunAdded": 3,
    }


async def test_a_claim_makes_the_restock_object_when_there_is_none(
    kitchen: RealDb,
) -> None:
    async with run(OWNER) as tx:
        assert await repo.claim_restock_run(tx, HOUSEHOLD_ID, "2026-11-30")
    assert kitchen.scalar(
        "select household_preferences->'restock' from public.households where id = %s",
        (HOUSEHOLD_ID,),
    ) == {"lastRunOn": "2026-11-30"}


async def test_the_other_section_ids_are_the_seeded_ones(kitchen: RealDb) -> None:
    # Guards the fixtures the tests above lean on.
    async with run(OWNER) as tx:
        others = [
            r["id"]
            for store in (STORE, SECOND_STORE)
            for r in await repo.list_sections(tx, store)
            if r["is_other"]
        ]
    assert others == [OTHER_SECTION, SECOND_OTHER]
