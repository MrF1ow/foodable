"""The shell reads each table once for the person it is for (``request_reads``): the
answer is the one it always gave, it asks the database less, and nothing it keeps
reaches another household, another person or the next request."""

import asyncio
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

import psycopg
import pytest

from foodable_api.core import request_reads
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.clock import PARITY_NOW_ENV
from tests.core.conftest import (
    HOUSEHOLD_ID,
    MEMBER_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    served,
)
from tests.domains.kitchen.conftest import FLOUR
from tests.support.shell_scenarios import SCENARIOS, THEIR_ITEM

SHELL = "/api/v1/views/app-pages/shell"
NOW = "2026-11-30T12:00:00.000Z"


@pytest.fixture(autouse=True)
def at_now(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, NOW)


async def read_shell(real: RealDb, *user_ids: str) -> list[Any]:
    """The shell as each person asks for it, in order, as the api answered it."""
    async with served(auth_app(real), real) as client:
        found: list[Any] = []
        for user_id in user_ids:
            client.cookies.clear()
            client.cookies.set("nm_session", await create_session(user_id, None, None))
            found.append(await client.get(SHELL))
        return found


async def read_shell_counted(real: RealDb, user_id: str) -> tuple[Any, list[str]]:
    """One read of the shell as ``user_id``, after a first that syncs, and every
    statement the api sent the database for it."""
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", await create_session(user_id, None, None))
        await client.get(SHELL)
        with counting_statements() as seen:
            res = await client.get(SHELL)
    return res, seen


@contextmanager
def counting_statements() -> Generator[list[str]]:
    """Every statement the api sends the database while it runs (a transaction's
    first is its ``set_config`` line)."""
    seen: list[str] = []
    real: Any = psycopg.AsyncConnection.execute

    async def counting(self: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(query if isinstance(query, str) else repr(query))
        return await real(self, query, *args, **kwargs)

    patch = pytest.MonkeyPatch()
    patch.setattr(psycopg.AsyncConnection, "execute", counting)
    try:
        yield seen
    finally:
        patch.undo()


def transactions(statements: list[str]) -> int:
    return sum("set_config" in s for s in statements)


def reads_of(statements: list[str], table: str) -> int:
    return sum(table in s and not s.lstrip().startswith("update") for s in statements)


@contextmanager
def without_the_memo(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    @contextmanager
    def nothing_kept(_actor: Any, _household_id: str) -> Generator[None]:
        yield

    with monkeypatch.context() as patch:
        patch.setattr(request_reads, "request_reads", nothing_kept)
        yield


# ---- The same answer


@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_the_shell_answers_the_same_with_and_without_the_memo(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    SCENARIOS[name](kitchen)
    # The first read brings the stored notifications up to date; after it every
    # read is of the same rows, so the memo's answer and the plain one can be set
    # side by side.
    first = await read_shell(kitchen, OWNER_ID, MEMBER_ID)
    kept = await read_shell(kitchen, OWNER_ID, MEMBER_ID)
    with without_the_memo(monkeypatch):
        plain = await read_shell(kitchen, OWNER_ID, MEMBER_ID)
    assert [r.status_code for r in (*first, *kept, *plain)] == [200] * 6
    assert [r.text for r in kept] == [r.text for r in plain]
    assert [r.text for r in first] == [r.text for r in plain]


async def test_the_shell_s_first_read_syncs_and_the_bell_reads_after_it(
    kitchen: RealDb,
) -> None:
    """The dot is read after the sync wrote the rows it counts: not from anything
    the memo kept before it."""
    SCENARIOS["fridge_expires"](kitchen)
    assert kitchen.scalar("select count(*) from public.notifications") == 0
    [owner] = await read_shell(kitchen, OWNER_ID)
    page = owner.json()["page"]
    assert [n["code"] for n in page["notices"]] == ["fridge.expired", "fridge.expiring"]
    assert page["notifications_unread"] is True
    assert kitchen.scalar("select count(*) from public.notifications") > 0


async def test_a_member_s_dot_follows_their_own_notifications_only(
    kitchen: RealDb,
) -> None:
    SCENARIOS["fridge_expires"](kitchen)
    await read_shell(kitchen, OWNER_ID)
    kitchen.execute(
        "update public.notifications set read_at = now() where recipient_user_id = %s",
        (OWNER_ID,),
    )
    owner, member = await read_shell(kitchen, OWNER_ID, MEMBER_ID)
    assert owner.json()["page"]["notifications_unread"] is False
    assert member.json()["page"]["notifications_unread"] is True


# ---- Fewer statements


async def test_the_shell_reads_each_table_once_where_it_read_it_several_times(
    kitchen: RealDb,
) -> None:
    SCENARIOS["everything_at_once"](kitchen)
    owner, seen = await read_shell_counted(kitchen, OWNER_ID)
    assert owner.status_code == 200
    # Once for the shell (the grocery lines are two reads: the lines and their
    # foods; the dismissals one more for the bell).
    assert reads_of(seen, "role, display_name from public.household_members") == 1
    assert reads_of(seen, "from public.fridge_items") == 1
    assert reads_of(seen, "from public.grocery_lines") <= 2
    assert reads_of(seen, "from public.notice_dismissals") <= 2
    assert reads_of(seen, "public.weight_log") == 1
    # The bell's rows and choices are read after the sync, every time.
    assert reads_of(seen, "from public.notifications") >= 1
    assert reads_of(seen, "from public.notification_prefs") == 1


# Statements and transactions of one shell read, with the viewer's own (its session,
# the person, their household and the clock's config), on a kitchen with nothing to
# say and on one with every kind of notice. What they were before the memo: 74 and
# 18, 98 and 22. Raise a ceiling only for a read the shell cannot do without.
CEILINGS = {
    "nothing_to_say": (61, 15),
    "everything_at_once": (74, 16),
}


@pytest.mark.parametrize("name", sorted(CEILINGS))
async def test_the_shell_stays_under_its_statement_ceiling(
    kitchen: RealDb, name: str
) -> None:
    SCENARIOS[name](kitchen)
    owner, seen = await read_shell_counted(kitchen, OWNER_ID)
    assert owner.status_code == 200
    statements, most_transactions = CEILINGS[name]
    assert len(seen) <= statements
    assert transactions(seen) <= most_transactions


async def test_more_planned_recipes_cost_the_shell_no_more_statements(
    kitchen: RealDb,
) -> None:
    SCENARIOS["everything_at_once"](kitchen)
    before, one = await read_shell_counted(kitchen, OWNER_ID)
    assert before.status_code == 200
    for i in range(2, 7):
        name = f"Pilaf {i}"
        recipe_id = kitchen.scalar(
            "insert into public.recipes (household_id, creator_id, name, "
            "yield_portions, verification) values (%s, %s, %s, 4, 'verified') "
            "returning id",
            (HOUSEHOLD_ID, OWNER_ID, name),
        )
        kitchen.execute(
            "insert into public.recipe_ingredients (household_id, recipe_id, kind, "
            "display_name, amount, unit, food_id) values "
            "(%s, %s, 'food', 'Flour', 200, 'g', %s)",
            (HOUSEHOLD_ID, recipe_id, FLOUR),
        )
        meal_id = kitchen.scalar(
            "insert into public.meals (user_id, description, logged_at, calories, "
            "idempotency_key) values (%s, %s, '2026-12-01T18:00:00Z', 0, %s) "
            "returning id",
            (MEMBER_ID, name, f"plan-{i}"),
        )
        kitchen.execute(
            "insert into public.meal_items (meal_id, user_id, household_id, "
            "recipe_id, label, portions, sort_order) values (%s, %s, %s, %s, %s, 2, 0)",
            (meal_id, MEMBER_ID, HOUSEHOLD_ID, recipe_id, name),
        )
    after, six = await read_shell_counted(kitchen, OWNER_ID)
    assert after.status_code == 200
    assert len(six) == len(one)


# ---- Nothing crosses


async def test_the_next_household_sees_nothing_of_the_first_s_shell(
    kitchen: RealDb,
) -> None:
    SCENARIOS["everything_at_once"](kitchen)
    SCENARIOS["another_household_with_notices"](kitchen)
    # Each alone, then one after the other, then both at once, in each order.
    [alone_theirs] = await read_shell(kitchen, OTHER_OWNER_ID)
    [alone_ours] = await read_shell(kitchen, OWNER_ID)
    ours, theirs = await read_shell(kitchen, OWNER_ID, OTHER_OWNER_ID)
    theirs_after, ours_after = await read_shell(kitchen, OTHER_OWNER_ID, OWNER_ID)
    assert [ours.text, ours_after.text] == [alone_ours.text] * 2
    assert [theirs.text, theirs_after.text] == [alone_theirs.text] * 2
    # And what is theirs is only theirs.
    page = alone_theirs.json()["page"]
    assert page["household_name"] == "Elsewhere"
    assert page["member_count"] == 1
    assert [n["subject"]["id"] for n in page["notices"]] == [THEIR_ITEM]
    assert list(page["avatar_versions"]) == [OTHER_OWNER_ID]
    assert page["possible_duplicate_pairs"] == 0
    mine = alone_ours.json()["page"]
    assert mine["household_name"] == "Home"
    assert THEIR_ITEM not in {n["subject"]["id"] for n in mine["notices"]}
    assert OTHER_OWNER_ID not in mine["avatar_versions"]
    assert mine["member_count"] == 3


async def test_two_shells_at_once_do_not_see_each_others_reads(
    kitchen: RealDb,
) -> None:
    SCENARIOS["everything_at_once"](kitchen)
    SCENARIOS["another_household_with_notices"](kitchen)
    [alone_theirs] = await read_shell(kitchen, OTHER_OWNER_ID)
    [alone_ours] = await read_shell(kitchen, OWNER_ID)
    async with served(auth_app(kitchen), kitchen) as client:
        cookies = {
            "ours": await create_session(OWNER_ID, None, None),
            "theirs": await create_session(OTHER_OWNER_ID, None, None),
            "member": await create_session(MEMBER_ID, None, None),
        }
        asked = [
            client.get(SHELL, headers={"cookie": f"nm_session={cookies[who]}"})
            for who in ("ours", "theirs", "member", "theirs", "ours", "ours")
        ]
        got = await asyncio.gather(*asked)
    assert [r.status_code for r in got] == [200] * 6
    assert [got[0].text, got[4].text, got[5].text] == [alone_ours.text] * 3
    assert [got[1].text, got[3].text] == [alone_theirs.text] * 2
    assert got[2].json()["page"]["household_name"] == "Home"


async def test_the_memo_is_empty_once_the_shell_has_answered(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    SCENARIOS["everything_at_once"](kitchen)
    scopes: list[Any] = []
    kept_at_the_end: list[set[str]] = []
    real = request_reads.request_reads

    @contextmanager
    def spying(actor: Any, household_id: str) -> Generator[None]:
        with real(actor, household_id):
            scope = request_reads._scope.get()  # pyright: ignore[reportPrivateUsage]
            assert scope is not None
            scopes.append(scope)
            try:
                yield
            finally:
                kept_at_the_end.append(set(scope.kept))

    monkeypatch.setattr(request_reads, "request_reads", spying)
    got = await read_shell(kitchen, OWNER_ID, MEMBER_ID, OWNER_ID)
    assert [r.status_code for r in got] == [200] * 3
    assert len(scopes) == 3
    # Each shell did keep what it read, and every scope is empty now: none is
    # kept past its request, nor handed to the next.
    for names in kept_at_the_end:
        assert {
            request_reads.MEMBERS,
            request_reads.FRIDGE_ITEMS,
            request_reads.GROCERY_LINES,
            request_reads.GROCERY_CONTEXT,
            request_reads.DISMISSALS,
            request_reads.WEIGH_INS,
        } <= names
        # The bell's reads are never among them.
        assert not {n for n in names if "notification" in n or "pref" in n}
    assert all(scope.kept == {} for scope in scopes)
    assert len({id(scope) for scope in scopes}) == 3
    assert request_reads._scope.get() is None  # pyright: ignore[reportPrivateUsage]


async def test_a_read_outside_the_shell_keeps_nothing(kitchen: RealDb) -> None:
    """The notices routes, the tools and the restock job read as before: no scope
    is set, so each of their reads goes to the database."""
    SCENARIOS["fridge_expires"](kitchen)
    with counting_statements() as seen:
        async with served(auth_app(kitchen), kitchen) as client:
            client.cookies.set("nm_session", await create_session(OWNER_ID, None, None))
            res = await client.get("/api/v1/notices/notifications")
    assert res.status_code == 200
    assert request_reads._scope.get() is None  # pyright: ignore[reportPrivateUsage]
    assert reads_of(seen, "from public.fridge_items") >= 1
