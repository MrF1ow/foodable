"""recipes/repository.py: the advisory locks a recipe write takes are TypeScript's,
key for key and in TypeScript's order (``tests/fixtures/advisory_locks.json``), so a
write on either server waits for the other's instead of deadlocking."""

import json
from pathlib import Path
from typing import Any

import pytest

from foodable_api.core import db as core_db
from foodable_api.core.db import run
from foodable_api.domains.recipes import repository as repo
from foodable_api.domains.recipes import service
from tests.core.conftest import ADMIN_ID, HOUSEHOLD_ID, OWNER_ID, RealDb
from tests.domains.kitchen.conftest import EGGS
from tests.domains.recipes.conftest import OWNER

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
HELD = (
    "select mode, ((classid::bigint << 32) | objid::bigint)::text as key "
    "from pg_locks where locktype = 'advisory' and pid = pg_backend_pid() "
    "order by 2, 1"
)
RECIPE = "00000000-0000-4000-8000-090000000001"
INGREDIENT = "00000000-0000-4000-8000-0a0000000001"


def _fixture(prefix: str, form: str = "xact") -> dict[str, Any]:
    entries = json.loads((FIXTURES / "advisory_locks.json").read_text())["hashed"]
    (entry,) = [e for e in entries if e["key"].startswith(prefix) and e["form"] == form]
    return entry


def test_every_recipe_lock_key_is_typescripts() -> None:
    assert (
        repo.version_lock_key(RECIPE, OWNER_ID, INGREDIENT)
        == (_fixture("recipe-version:")["key"])
    )
    assert repo.align_lock_key(RECIPE) == _fixture("recipe-align:")["key"]
    assert repo.align_lock_key(RECIPE.upper()) == _fixture("recipe-align:")["key"]
    assert (
        repo.plan_lock_key("plan-recipe", HOUSEHOLD_ID)
        == (_fixture("plan-recipe:")["key"])
    )
    assert (
        repo.plan_lock_key("plan-missing", HOUSEHOLD_ID)
        == (_fixture("plan-missing:")["key"])
    )
    assert (
        f"shared-recipe-import:{HOUSEHOLD_ID}"
        == (_fixture("shared-recipe-import:")["key"])
    )


@pytest.fixture
def taken(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Every advisory lock the recipes domain asks for, in the order it asks."""
    seen: list[tuple[str, str]] = []
    exclusive, shared = core_db.advisory_xact_lock, core_db.advisory_xact_lock_shared

    async def take(tx: Any, key: str) -> None:
        seen.append(("xact", key))
        await exclusive(tx, key)

    async def take_shared(tx: Any, key: str) -> None:
        seen.append(("xact_shared", key))
        await shared(tx, key)

    for module in (repo, service):
        monkeypatch.setattr(module, "advisory_xact_lock", take)
        if hasattr(module, "advisory_xact_lock_shared"):
            monkeypatch.setattr(module, "advisory_xact_lock_shared", take_shared)
    return seen


async def _held() -> list[tuple[str, str]]:
    async with run(OWNER) as tx:
        return [(r["mode"], r["key"]) for r in await tx.fetch(HELD)]


async def _recipe_with_eggs(kitchen: RealDb) -> tuple[str, str]:
    db = service.Db(OWNER)
    recipe = await service.create_recipe(
        db,
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        name="Eggs",
        yield_portions=1,
    )
    line = await service.add_ingredient_by_id(
        db, HOUSEHOLD_ID, recipe.id, EGGS, amount=2, unit="each"
    )
    return recipe.id, line.id


async def test_a_version_change_takes_the_align_lock_shared_then_its_row_lock(
    kitchen: RealDb, taken: list[tuple[str, str]]
) -> None:
    recipe_id, line_id = await _recipe_with_eggs(kitchen)
    taken.clear()
    async with run(OWNER) as tx:
        await service.set_recipe_variant(
            service.Db(OWNER, tx),
            household_id=HOUSEHOLD_ID,
            recipe_id=recipe_id,
            user_id=OWNER_ID,
            action="amount",
            ingredient_id=line_id,
            amount=3,
            unit="each",
        )
        held = [(r["mode"], r["key"]) for r in await tx.fetch(HELD)]
    # TypeScript's saveOverride: the align lock shared, then the version lock.
    assert taken == [
        ("xact_shared", repo.align_lock_key(recipe_id)),
        ("xact", repo.version_lock_key(recipe_id, OWNER_ID, line_id)),
    ]
    assert {mode for mode, _ in held} == {"ShareLock", "ExclusiveLock"}


async def test_a_base_edit_takes_the_align_lock_shared_first(
    kitchen: RealDb, taken: list[tuple[str, str]]
) -> None:
    recipe_id, _line = await _recipe_with_eggs(kitchen)
    taken.clear()
    await service.update_recipe(
        service.Db(OWNER), HOUSEHOLD_ID, recipe_id, name="Scrambled eggs"
    )
    assert taken[0] == ("xact_shared", repo.align_lock_key(recipe_id))


async def test_the_fixture_recipe_locks_hold_typescripts_bigints(
    kitchen: RealDb,
) -> None:
    async with run(OWNER) as tx:
        await repo.lock_versions(tx, RECIPE)
        await repo.lock_household_plans(tx, HOUSEHOLD_ID)
        held = sorted((r["mode"], r["key"]) for r in await tx.fetch(HELD))
    assert held == sorted(
        [
            ("ShareLock", _fixture("recipe-align:", "xact_shared")["hash"]),
            ("ExclusiveLock", _fixture("plan-recipe:")["hash"]),
        ]
    )
    async with run(OWNER) as tx:
        await repo.lock_align(tx, RECIPE)
        await repo.read_override_for_ingredient(
            tx, HOUSEHOLD_ID, RECIPE, OWNER_ID, INGREDIENT
        )
        await service.plan_transaction(
            service.Db(OWNER, tx), "plan-missing", HOUSEHOLD_ID
        )(_nothing)
        held = sorted((r["mode"], r["key"]) for r in await tx.fetch(HELD))
    assert held == sorted(
        [
            ("ExclusiveLock", _fixture("recipe-align:")["hash"]),
            ("ExclusiveLock", _fixture("recipe-version:")["hash"]),
            ("ExclusiveLock", _fixture("plan-missing:")["hash"]),
        ]
    )


async def _nothing() -> None:
    return None


async def test_a_plan_write_takes_the_households_plan_lock(
    kitchen: RealDb, taken: list[tuple[str, str]]
) -> None:
    from tests.domains.recipes.conftest import api_step, plan_day, today

    await _recipe_with_eggs(kitchen)
    taken.clear()
    step = {
        "op": "plan",
        "recipe": "Eggs",
        "date": plan_day(),
        "slot": "lunch",
        "today": today(),
    }
    assert await api_step(step) == "ok"
    assert ("xact", repo.plan_lock_key("plan-recipe", HOUSEHOLD_ID)) in taken
    assert await _held() == []


async def test_a_410_stays_gone_and_a_404_or_refusal_reads_until_it_expires(
    kitchen: RealDb,
) -> None:
    gone, missing = "a" * 64, "b" * 64
    now, later = "2026-12-01T00:00:00.000Z", "2026-12-31T00:00:00.000Z"
    async with run(OWNER) as tx:
        await repo.record_dead_link(
            tx, HOUSEHOLD_ID, gone, "https://x.example/a", 410, now, None
        )
        # A later 404 on a 410 link keeps it gone for good.
        await repo.record_dead_link(
            tx, HOUSEHOLD_ID, gone, "https://x.example/a", 404, now, later
        )
        await repo.record_dead_link(
            tx, HOUSEHOLD_ID, missing, "https://x.example/b", 404, now, later
        )
        await repo.record_refusal(tx, HOUSEHOLD_ID, "x.example", 403, now, later)
    async with run(OWNER) as tx:
        far = "2027-06-01T00:00:00.000Z"
        assert (await repo.get_dead_link(tx, HOUSEHOLD_ID, gone, far) or {}).get(
            "status"
        ) == 410
        assert await repo.get_dead_link(tx, HOUSEHOLD_ID, missing, far) is None
        assert await repo.get_dead_link(tx, HOUSEHOLD_ID, missing, now) is not None
        assert await repo.get_refusal(tx, HOUSEHOLD_ID, "x.example", far) is None
        assert await repo.get_refusal(tx, HOUSEHOLD_ID, "x.example", now) is not None
        assert await repo.sweep_fetch_memory(tx, far, 500) == 2
    assert kitchen.rows("select url_hash, status from public.dead_links") == [
        (gone, 410)
    ]


async def test_an_align_and_a_reset_take_the_align_lock_exclusive_first(
    kitchen: RealDb,
    taken: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recipe_id, line_id = await _recipe_with_eggs(kitchen)
    for action, amount in (("amount", 3), ("amount", 4)):
        await service.set_recipe_variant(
            service.Db(OWNER),
            household_id=HOUSEHOLD_ID,
            recipe_id=recipe_id,
            user_id=OWNER_ID if amount == 3 else ADMIN_ID,
            action=action,
            ingredient_id=line_id,
            amount=amount,
            unit="each",
        )
    lock_row, delete_row = repo.lock_base_ingredient, repo.delete_override_if_unchanged

    async def lock_base(tx: Any, household_id: str, ingredient_id: str) -> bool:
        taken.append(("row", ingredient_id))
        return await lock_row(tx, household_id, ingredient_id)

    async def delete(tx: Any, household_id: str, row: Any) -> bool:
        taken.append(("delete", row["user_id"]))
        return await delete_row(tx, household_id, row)

    monkeypatch.setattr(repo, "lock_base_ingredient", lock_base)
    monkeypatch.setattr(repo, "delete_override_if_unchanged", delete)
    rows = await service.Db(OWNER).list_overrides(HOUSEHOLD_ID, recipe_id)
    (mine,) = [r for r in rows if r.user_id == OWNER_ID]
    taken.clear()
    await service.align_change(
        OWNER,
        household_id=HOUSEHOLD_ID,
        recipe_id=recipe_id,
        user_id=OWNER_ID,
        ref=line_id,
        row_key=service.override_key(mine),
    )
    align = repo.align_lock_key(recipe_id)
    # recipeAlignTransaction: the align lock exclusive (then the recipe row), the
    # base ingredient's row before any override is touched, then the person's own
    # row first; every later take of the align lock is shared.
    assert taken[:4] == [
        ("xact", align),
        ("row", line_id),
        ("delete", OWNER_ID),
        ("xact_shared", align),
    ]
    assert ("xact", align) not in taken[1:]
    assert await _held() == []
    (theirs,) = await service.Db(OWNER).list_overrides(HOUSEHOLD_ID, recipe_id)
    taken.clear()
    assert (
        await service.reset_variant(
            OWNER,
            household_id=HOUSEHOLD_ID,
            recipe_id=recipe_id,
            user_id=ADMIN_ID,
            row_keys=[service.override_key(theirs)],
        )
        == 1
    )
    assert taken == [("xact", align), ("delete", ADMIN_ID), ("xact_shared", align)]
