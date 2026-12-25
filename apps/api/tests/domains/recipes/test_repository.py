"""recipes/repository.py: the advisory locks a recipe write takes are TypeScript's,
key for key and in TypeScript's order (``tests/fixtures/advisory_locks.json``), so a
write on either server waits for the other's instead of deadlocking. A recipe a tool's
handler makes is marked as the agent's, on insert, and no later edit changes the
mark."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest
from fastmcp import FastMCP

from foodable_api.core import db as core_db
from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.db import run
from foodable_api.core.mcp import RecordedTool, SentAsRecorded
from foodable_api.domains.recipes import repository as repo
from foodable_api.domains.recipes import service
from foodable_api.registry import DOMAINS
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    served,
)
from tests.domains.household.conftest import _as  # pyright: ignore[reportPrivateUsage]
from tests.domains.kitchen.conftest import EGGS, kitchen
from tests.domains.recipes.conftest import OWNER
from tests.domains.recipes.test_service import (
    _draft_shared_doc,  # pyright: ignore[reportPrivateUsage]
    _flag_on,  # pyright: ignore[reportPrivateUsage]
    _shared_line,  # pyright: ignore[reportPrivateUsage]
)

__all__ = ["kitchen"]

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
        held = sorted((r["mode"], r["key"]) for r in await tx.fetch(HELD))
    assert held == sorted(
        [
            ("ShareLock", _fixture("recipe-align:", "xact_shared")["hash"]),
        ]
    )
    async with run(OWNER) as tx:
        await repo.lock_align(tx, RECIPE)
        await repo.read_override_for_ingredient(
            tx, HOUSEHOLD_ID, RECIPE, OWNER_ID, INGREDIENT
        )
        await service.add_missing_to_groceries(OWNER, HOUSEHOLD_ID, [])
        held = sorted((r["mode"], r["key"]) for r in await tx.fetch(HELD))
    assert held == sorted(
        [
            ("ExclusiveLock", _fixture("recipe-align:")["hash"]),
            ("ExclusiveLock", _fixture("recipe-version:")["hash"]),
            ("ExclusiveLock", _fixture("plan-missing:")["hash"]),
        ]
    )


async def test_the_missing_foods_add_takes_the_households_plan_missing_lock(
    kitchen: RealDb, taken: list[tuple[str, str]]
) -> None:
    taken.clear()
    await service.add_missing_to_groceries(OWNER, HOUSEHOLD_ID, [])
    assert ("xact", repo.plan_lock_key("plan-missing", HOUSEHOLD_ID)) in taken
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


# ---- who made it: the mark set on insert while a tool's handler runs

HOUSEHOLD = HouseholdActor(HOUSEHOLD_ID)

type Args = Mapping[str, Any]


async def tool(
    actor: UserActor | HouseholdActor, name: str, arguments: Args
) -> dict[str, Any]:
    mcp = FastMCP("every domain")
    for domain in DOMAINS:
        if domain.register_tools is not None:
            domain.register_tools(mcp)
    found = await mcp.get_tool(name)
    assert isinstance(found, RecordedTool)
    with _as(actor):
        answered = await found.run(dict(arguments))
    return (
        cast("SentAsRecorded", answered)
        .to_mcp_result()
        .model_dump(mode="json", by_alias=True, exclude_none=True)
    )


async def rest(real: RealDb, method: str, path: str, body: Any = None) -> Any:
    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(method, path, json=body)


def marks(real: RealDb, table: str) -> dict[str, bool]:
    return {
        str(name): bool(mark)
        for name, mark in real.rows(f"select name, ai_made from public.{table}")  # noqa: S608
    }


def _shared_args() -> dict[str, Any]:
    doc = _draft_shared_doc(_shared_line("Shared Leeks"))
    return {"document": json.dumps(doc)}


# Each way a tool makes a recipe: the tool and its arguments, and the recipe it makes.
CASES: dict[str, tuple[str, Args, str]] = {
    "create_recipe": (
        "create_recipe",
        {"name": "Marked Stew", "yield_portions": 2},
        "Marked Stew",
    ),
    "import_recipe_from_text": (
        "import_recipe_from_text",
        {
            "text": "Marked Bread\n2 cups Marked Flour\nBake it.",
            "name": "Marked Bread",
            "yield_portions": 2,
            "instructions": "Bake it.",
            "ingredients": [{"name": "Marked Flour", "amount": 2, "unit": "cup"}],
            "on_similar": "create",
        },
        "Marked Bread",
    ),
    "import_recipe_from_url": (
        "import_recipe_from_url",
        {
            "url": "https://www.tiktok.com/@cook/video/7000000000000000001",
            "text": "Marked Pancakes\n2 cups Marked Batter\n1. Fry the batter.\n2. Serve.",
        },
        "Marked Pancakes",
    ),
    "import_shared_recipe": ("import_shared_recipe", _shared_args(), "Lentil soup"),
}


@pytest.mark.parametrize("who", ["a person's token", "the household's token"])
@pytest.mark.parametrize("case", sorted(CASES))
async def test_a_recipe_a_tool_makes_is_marked_with_the_foods_it_made(
    kitchen: RealDb, case: str, who: str
) -> None:
    name, arguments, recipe = CASES[case]
    actor = HOUSEHOLD if who.startswith("the") else OWNER
    if actor is HOUSEHOLD:
        arguments = {**arguments, "user_id": OWNER_ID}
    foods_before = set(marks(kitchen, "foods"))
    result = await tool(actor, name, arguments)
    assert result.get("isError") is not True, result
    assert marks(kitchen, "recipes") == {recipe: True}
    new_foods = {
        food: mark
        for food, mark in marks(kitchen, "foods").items()
        if food not in foods_before
    }
    # A recipe typed by hand has no lines to make a food; an import has.
    assert bool(new_foods) is (name != "create_recipe"), new_foods
    assert all(new_foods.values()), new_foods


async def test_an_ingredient_added_by_a_tool_to_a_persons_recipe_marks_its_food_and_not_the_recipe(
    kitchen: RealDb,
) -> None:
    made = await rest(
        kitchen,
        "POST",
        "/api/v1/recipes/recipes",
        {"name": "Mine", "yield_portions": 1},
    )
    assert made.status_code == 201, made.text
    added = await tool(
        OWNER,
        "add_recipe_ingredient",
        {
            "recipe_id": made.json()["id"],
            "name": "Marked Dill",
            "amount": 5,
            "unit": "g",
            "new_food": True,
        },
    )
    assert added.get("isError") is not True, added
    assert marks(kitchen, "recipes") == {"Mine": False}
    assert marks(kitchen, "foods")["Marked Dill"] is True


async def test_a_recipe_a_request_makes_is_not_marked(kitchen: RealDb) -> None:
    _flag_on(kitchen, "mcp-share-links")
    foods_before = set(marks(kitchen, "foods"))
    made = await rest(
        kitchen,
        "POST",
        "/api/v1/recipes/recipes",
        {"name": "Mine", "yield_portions": 1},
    )
    assert made.status_code == 201, made.text
    shared = await rest(
        kitchen,
        "POST",
        "/api/v1/recipes/imports/shared",
        {"document": _shared_args()["document"]},
    )
    assert shared.status_code == 201, shared.text
    await tool(OWNER, "create_recipe", {"name": "Control stew", "yield_portions": 2})
    assert marks(kitchen, "recipes") == {
        "Mine": False,
        "Lentil soup": False,
        "Control stew": True,
    }
    new_foods = {
        f: m for f, m in marks(kitchen, "foods").items() if f not in foods_before
    }
    assert new_foods
    assert not any(new_foods.values()), new_foods


async def test_no_edit_by_a_person_or_an_agent_changes_a_recipe_s_mark(
    kitchen: RealDb,
) -> None:
    agent = await tool(
        OWNER, "create_recipe", {"name": "Agent stew", "yield_portions": 2}
    )
    person = await rest(
        kitchen,
        "POST",
        "/api/v1/recipes/recipes",
        {"name": "Person stew", "yield_portions": 2},
    )
    assert agent.get("isError") is not True
    assert person.status_code == 201
    ids = dict(kitchen.rows("select name, id::text from public.recipes"))
    # An agent edits the person's recipe, a person edits the agent's.
    edited = await tool(
        OWNER, "update_recipe", {"id": ids["Person stew"], "notes": "by an agent"}
    )
    assert edited.get("isError") is not True, edited
    patched = await rest(
        kitchen,
        "PATCH",
        f"/api/v1/recipes/recipes/{ids['Agent stew']}",
        {"notes": "by a person"},
    )
    assert patched.status_code == 200, patched.text
    assert marks(kitchen, "recipes") == {"Agent stew": True, "Person stew": False}


async def test_no_tool_result_or_recipe_row_names_the_mark(kitchen: RealDb) -> None:
    await tool(OWNER, "create_recipe", {"name": "Agent stew", "yield_portions": 2})
    ids = dict(kitchen.rows("select name, id::text from public.recipes"))
    assert marks(kitchen, "recipes")["Agent stew"] is True
    for name, arguments in (
        ("list_recipes", {}),
        ("get_recipe", {"id": ids["Agent stew"]}),
    ):
        answered = await tool(OWNER, name, arguments)
        assert answered.get("isError") is not True, (name, answered)
        assert "ai_made" not in json.dumps(answered), name
        assert "ai_icon" not in json.dumps(answered), name
    got = await rest(kitchen, "GET", "/api/v1/recipes/recipe-rows")
    assert "ai_made" not in got.text
