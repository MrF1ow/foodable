"""The household service on the real schema: a person leaving, handing over
ownership, invites, creating a household, the bot token, AI connections and the
config's stored shape; and the rows each server writes, read back by the other."""

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, LiteralString

import psycopg
import pytest

from foodable_api.core import db, person_removal
from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.auth import accounts
from foodable_api.core.auth.bearer import BearerHousehold, lookup_bearer
from foodable_api.core.db import Tx
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.person_removal import NamedRemoval, PersonRemoval, RowsDelete
from foodable_api.domains.household import service
from foodable_api.domains.rules import service as rules
from foodable_api.domains.settings import service as settings
from foodable_api.domains.water import service as water
from foodable_api.domains.weight import service as weight
from foodable_api.registry import DOMAINS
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
    seed_household,
)
from tests.support.ts_server import run_ts, user_actor

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
MEMBER = UserActor(MEMBER_ID, HOUSEHOLD_ID)
BOT = HouseholdActor(HOUSEHOLD_ID)
HOUSEHOLD_HOOKS = [NamedRemoval("household", service.PERSON_REMOVAL)]
# Every hook the api is built with, in registry order.
APP_HOOKS = [
    NamedRemoval(d.name, d.person_removal) for d in DOMAINS if d.person_removal
]
PASSWORD = "correct horse battery"


@pytest.fixture
def seeded(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    return real_db


def count(real: RealDb, query: str, *params: Any) -> int:
    return int(real.rows(query, params)[0][0])


# ---- a person leaving: the hook mechanism


def _lock_probe(real: RealDb, seen: list[tuple[str, str, str]], stage: str) -> Any:
    """A stage that records whether another session could lock the person's member
    row and their users row at that moment."""

    def state(other: psycopg.Connection[Any], query: LiteralString, uid: str) -> str:
        try:
            with other.transaction():
                other.execute(query, (uid,))
            return "free"
        except psycopg.errors.LockNotAvailable:
            return "locked"

    async def probe(_tx: Tx, user_id: str) -> None:
        with psycopg.connect(real.owner_url, autocommit=True) as other:
            member = state(
                other,
                "select 1 from public.household_members where user_id = %s "
                "for update nowait",
                user_id,
            )
            user = state(
                other,
                "select 1 from public.users where id = %s for update nowait",
                user_id,
            )
        seen.append((stage, member, user))

    return probe


def _probed_hooks(real: RealDb, seen: list[tuple[str, str, str]]) -> list[NamedRemoval]:
    return [
        NamedRemoval(
            "first",
            PersonRemoval(
                before_lock=_lock_probe(real, seen, "first.before_lock"),
                deletes=(RowsDelete("meals", _lock_probe(real, seen, "first.meals")),),
                before_user=_lock_probe(real, seen, "first.before_user"),
            ),
        ),
        NamedRemoval(
            "second",
            PersonRemoval(
                before_lock=_lock_probe(real, seen, "second.before_lock"),
                deletes=(
                    RowsDelete(
                        "water_log", _lock_probe(real, seen, "second.water_log")
                    ),
                ),
            ),
        ),
        *HOUSEHOLD_HOOKS,
    ]


@pytest.mark.parametrize("path", ["delete_account", "remove_member"])
async def test_removal_hooks_run_before_lock_first_and_deletes_in_typescript_order(
    seeded: RealDb, path: str
) -> None:
    """``before_lock`` stages in registry order ahead of every lock; the member row
    locked next when the owner removes someone; the deletes in deleteAllUserData's
    order whatever the registry's; ``before_user`` stages after them (deleteAuthUser's
    slot); the users row only by the final delete."""
    seen: list[tuple[str, str, str]] = []
    hooks = _probed_hooks(seeded, seen)
    if path == "delete_account":
        await service.delete_account(MEMBER_ID, HOUSEHOLD_ID, hooks=hooks)
    else:
        await service.remove_member(HOUSEHOLD_ID, MEMBER_ID, hooks=hooks)
    member = "free" if path == "delete_account" else "locked"
    assert seen == [
        ("first.before_lock", "free", "free"),
        ("second.before_lock", "free", "free"),
        ("second.water_log", member, "free"),
        ("first.meals", member, "free"),
        ("first.before_user", member, "free"),
    ]
    assert (
        count(seeded, "select count(*) from public.users where id = %s", MEMBER_ID) == 0
    )


# deleteAllUserData's statement order in apps/server/src/db/nutrition.ts at d3bb0311,
# read from its source when the TS server was removed.
TS_REMOVAL_ORDER = [
    "tool_analytics",
    "water_log",
    "weight_log",
    "nutrition_goals",
    "profiles",
    "recipe_portions",
    "meals",
    "oauth_tokens",
    "refresh_tokens",
    "auth_codes",
]


def test_the_removal_order_is_the_typescript_one() -> None:
    """``REMOVAL_ORDER`` is deleteAllUserData's statement order."""
    assert list(person_removal.REMOVAL_ORDER) == TS_REMOVAL_ORDER


def test_a_delete_outside_the_typescript_order_is_refused() -> None:
    async def stage(_tx: Tx, _user_id: str) -> None:
        return None

    stray = NamedRemoval("stray", PersonRemoval(deletes=(RowsDelete("foods", stage),)))
    with pytest.raises(ValueError, match="foods is not in REMOVAL_ORDER"):
        person_removal.install([*HOUSEHOLD_HOOKS, stray])


async def test_a_failing_hook_rolls_the_whole_removal_back(seeded: RealDb) -> None:
    seeded.execute(
        "insert into public.tool_analytics (user_id, tool_name, success, duration_ms) "
        "values (%s, 'get_water', true, 1)",
        (MEMBER_ID,),
    )

    async def fails(_tx: Tx, _user_id: str) -> None:
        raise RuntimeError("the recipes hook failed")

    hooks = [
        *HOUSEHOLD_HOOKS,
        NamedRemoval("later", PersonRemoval(deletes=(RowsDelete("meals", fails),))),
    ]
    with pytest.raises(RuntimeError, match="the recipes hook failed"):
        await service.delete_account(MEMBER_ID, HOUSEHOLD_ID, hooks=hooks)
    # The analytics went first (deleteAllUserData's first step); the failure undid it.
    assert (
        count(seeded, "select count(*) from public.users where id = %s", MEMBER_ID) == 1
    )
    assert (
        count(
            seeded,
            "select count(*) from public.tool_analytics where user_id = %s",
            MEMBER_ID,
        )
        == 1
    )
    assert (
        count(
            seeded,
            "select count(*) from public.household_members where user_id = %s",
            MEMBER_ID,
        )
        == 1
    )


async def test_create_app_installs_the_registry_s_hooks_in_its_order(
    seeded: RealDb,
) -> None:
    auth_app(seeded)
    expected = [d.name for d in DOMAINS if d.person_removal is not None]
    assert [h.domain for h in person_removal.installed()] == expected
    assert expected == [
        "profile",
        "water",
        "weight",
        "nutrition",
        "recipes",
        "household",
    ]


async def test_a_members_own_rows_go_with_the_person_by_cascade(
    seeded: RealDb,
) -> None:
    await water.insert_water(MEMBER, MEMBER_ID, 250, None, None, None)
    await weight.insert_weight(MEMBER, MEMBER_ID, 70000, None, None, None)
    await rules.add_person_rule(MEMBER, HOUSEHOLD_ID, MEMBER_ID, "No late snacks")
    await rules.add_allergen(MEMBER, HOUSEHOLD_ID, MEMBER_ID, "peanut", None)
    await rules.add_dislike(MEMBER, HOUSEHOLD_ID, MEMBER_ID, "Olives")
    await settings.set_setting(
        MEMBER, HOUSEHOLD_ID, (MEMBER_ID, "member"), "running_low", False
    )
    seeded.execute(
        "insert into public.profiles (user_id, timezone) values (%s, 'UTC')",
        (MEMBER_ID,),
    )
    seeded.execute(
        "insert into public.oauth_tokens (token, user_id, expires_at, client_id) "
        "values ('tok-member', %s, now() + interval '1 day', 'app')",
        (MEMBER_ID,),
    )
    tables = [
        "water_log",
        "weight_log",
        "person_rules",
        "member_allergens",
        "member_dislikes",
        "notification_prefs",
        "profiles",
        "oauth_tokens",
    ]

    def held() -> dict[str, int]:
        return {
            table: count(
                seeded,
                f"select count(*) from public.{table} where user_id = %s",  # noqa: S608 - a table name from the list above
                MEMBER_ID,
            )
            for table in tables
        }

    assert held() == dict.fromkeys(tables, 1)
    await service.delete_account(MEMBER_ID, HOUSEHOLD_ID, hooks=HOUSEHOLD_HOOKS)
    assert held() == dict.fromkeys(tables, 0)
    # The household's own rows stay.
    assert count(seeded, "select count(*) from public.household_members where household_id = %s", HOUSEHOLD_ID) == 2  # fmt: skip


@pytest.mark.parametrize("path", ["delete_account", "remove_member"])
async def test_a_hook_sees_the_person_s_household_rows_on_either_path(
    seeded: RealDb, path: str
) -> None:
    """A household-scoped table (recipe_portions: RLS by household) is as visible to
    a hook when the person deletes their own account as when the owner removes them."""
    recipe = "00000000-0000-4000-8000-00000000a001"
    seeded.execute(
        "insert into public.recipes (id, household_id, name, creator_id, yield_portions) "
        "values (%s, %s, 'Soup', %s, 2)",
        (recipe, HOUSEHOLD_ID, OWNER_ID),
    )
    seeded.execute(
        "insert into public.recipe_portions "
        "(recipe_id, household_id, user_id, portion_count) values (%s, %s, %s, 1)",
        (recipe, HOUSEHOLD_ID, MEMBER_ID),
    )

    async def portions(tx: Tx, user_id: str) -> None:
        await tx.execute(
            "delete from public.recipe_portions where user_id = %s", (user_id,)
        )

    hooks = [
        *HOUSEHOLD_HOOKS,
        NamedRemoval(
            "recipes",
            PersonRemoval(deletes=(RowsDelete("recipe_portions", portions),)),
        ),
    ]
    if path == "delete_account":
        await service.delete_account(MEMBER_ID, HOUSEHOLD_ID, hooks=hooks)
    else:
        await service.remove_member(HOUSEHOLD_ID, MEMBER_ID, hooks=hooks)
    assert count(seeded, "select count(*) from public.recipe_portions where user_id = %s", MEMBER_ID) == 0  # fmt: skip
    assert count(seeded, "select count(*) from public.recipes where id = %s", recipe) == 1  # fmt: skip


# deleteAllUserData's statements, in its order (apps/server/src/db/nutrition.ts).
_TS_CHILD_STEPS = (
    "tool_analytics",
    "water_log",
    "weight_log",
    "nutrition_goals",
    "profiles",
    "recipe_portions",
    "meals",
)
_TS_TOKEN_STEPS = ("oauth_tokens", "refresh_tokens", "auth_codes")


def _wait_until_blocked(real: RealDb, pid: int | None = None) -> None:
    """Until some session other than ``pid`` waits on a lock (5 s at most)."""
    deadline = time.monotonic() + 5
    with psycopg.connect(real.owner_url, autocommit=True) as watcher:
        while time.monotonic() < deadline:
            waiting = watcher.execute(
                "select count(*) from pg_stat_activity "
                "where wait_event_type = 'Lock' and pid <> coalesce(%s, 0)",
                (pid,),
            ).fetchone()
            if waiting and waiting[0]:
                return
            time.sleep(0.02)
    raise AssertionError("the api removal never waited on the TypeScript one")


async def _race_the_typescript_removal(seeded: RealDb, path: str, held: int) -> None:
    """TS's removal of the member (``path``'s) runs up to and through its first
    ``held`` child steps and holds those locks; the api's removal of the same person
    starts and waits; then TS finishes. Neither may be aborted as a deadlock."""
    ts = psycopg.connect(seeded.owner_url)
    ts_pid = ts.info.backend_pid
    try:
        # TypeScript's removal of the same person, up to its held locks.
        if path == "remove_member":
            ts.execute(
                "select role from public.household_members "
                "where household_id = %s and user_id = %s for update",
                (HOUSEHOLD_ID, MEMBER_ID),
            )
        for table in _TS_CHILD_STEPS[:held]:
            ts.execute(
                f"delete from public.{table} where user_id = %s",  # noqa: S608 - a table name from the list above
                (MEMBER_ID,),
            )
        api = asyncio.create_task(
            service.delete_account(MEMBER_ID, HOUSEHOLD_ID, hooks=APP_HOOKS)
            if path == "delete_account"
            else service.remove_member(HOUSEHOLD_ID, MEMBER_ID, hooks=APP_HOOKS)
        )
        await asyncio.to_thread(_wait_until_blocked, seeded, ts_pid)

        def finish_ts() -> None:
            for table in (*_TS_CHILD_STEPS[held:], *_TS_TOKEN_STEPS):
                ts.execute(
                    f"delete from public.{table} where user_id = %s",  # noqa: S608 - a table name from the lists above
                    (MEMBER_ID,),
                )
            ts.execute("delete from public.users where id = %s", (MEMBER_ID,))
            ts.commit()

        await asyncio.wait_for(asyncio.to_thread(finish_ts), timeout=10)
        outcome = await asyncio.gather(api, return_exceptions=True)
    finally:
        ts.close()
    # TypeScript's removal went through; the api's found the person gone, as a second
    # TypeScript removal would, and neither was aborted as a deadlock.
    assert not isinstance(outcome[0], psycopg.errors.DeadlockDetected), outcome
    assert "deadlock" not in str(outcome[0]).lower(), outcome
    assert (
        count(seeded, "select count(*) from public.users where id = %s", MEMBER_ID) == 0
    )


@pytest.mark.parametrize("path", ["delete_account", "remove_member"])
async def test_a_removal_never_deadlocks_with_the_typescript_one_of_the_same_person(
    seeded: RealDb, path: str
) -> None:
    """The api removal takes its locks in TS's order (the member row first when the
    owner removes someone, then deleteAllUserData's child rows, the users row last),
    so the same removal on both servers at once waits instead of deadlocking."""
    # No analytics row, so TS's first held lock is on the water log.
    await water.insert_water(MEMBER, MEMBER_ID, 250, None, None, None)
    seeded.execute(
        "insert into public.oauth_tokens (token, user_id, expires_at, client_id) "
        "values ('tok-member', %s, now() + interval '1 day', 'app')",
        (MEMBER_ID,),
    )
    await _race_the_typescript_removal(seeded, path, held=2)


@pytest.mark.parametrize("path", ["delete_account", "remove_member"])
async def test_a_removal_of_a_person_with_goals_never_deadlocks_with_the_typescript_one(
    seeded: RealDb, path: str
) -> None:
    """Goals and a profile, and nothing TS deletes before the goals: TS holds the
    goals row and then wants the profile. The api deletes the goals in TS's slot, so
    it waits on that row; reached only by the users cascade, last, it would hold the
    profile and wait on the goals."""
    seeded.execute(
        "insert into public.nutrition_goals (user_id, daily_calories) values (%s, 2000)",
        (MEMBER_ID,),
    )
    seeded.execute(
        "insert into public.profiles (user_id) values (%s) on conflict do nothing",
        (MEMBER_ID,),
    )
    await _race_the_typescript_removal(
        seeded, path, held=_TS_CHILD_STEPS.index("nutrition_goals") + 1
    )


async def test_an_owner_leaving_hands_the_household_to_an_admin(seeded: RealDb) -> None:
    await service.delete_account(OWNER_ID, HOUSEHOLD_ID, hooks=HOUSEHOLD_HOOKS)
    assert seeded.rows(
        "select user_id::text, role from public.household_members "
        "where household_id = %s order by role",
        (HOUSEHOLD_ID,),
    ) == [(MEMBER_ID, "member"), (ADMIN_ID, "owner")]


async def test_removing_a_member_needs_a_non_owner_of_that_household(
    seeded: RealDb,
) -> None:
    for household, person in (
        (HOUSEHOLD_ID, OWNER_ID),
        (HOUSEHOLD_ID, OTHER_OWNER_ID),
        (OTHER_HOUSEHOLD_ID, MEMBER_ID),
    ):
        with pytest.raises(ApiError) as refused:
            await service.remove_member(household, person, hooks=HOUSEHOLD_HOOKS)
        assert refused.value.detail == service.OWNER_NOT_REMOVABLE
    assert count(seeded, "select count(*) from public.users") == 5


async def test_a_removal_without_installed_hooks_is_refused(seeded: RealDb) -> None:
    person_removal.install([])
    try:
        person_removal._installed = None  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(person_removal.HooksNotInstalledError):
            await service.delete_account(MEMBER_ID, HOUSEHOLD_ID)
    finally:
        person_removal.install(HOUSEHOLD_HOOKS)
    assert (
        count(seeded, "select count(*) from public.users where id = %s", MEMBER_ID) == 1
    )


# ---- members and roles


async def test_a_hand_over_keeps_the_old_owner_an_admin(seeded: RealDb) -> None:
    await service.transfer_ownership(HOUSEHOLD_ID, OWNER_ID, MEMBER_ID)
    roles = dict(
        seeded.rows(
            "select user_id::text, role from public.household_members "
            "where household_id = %s",
            (HOUSEHOLD_ID,),
        )
    )
    assert roles == {OWNER_ID: "admin", ADMIN_ID: "admin", MEMBER_ID: "owner"}


async def test_a_role_change_never_touches_the_owner_row(seeded: RealDb) -> None:
    with pytest.raises(ApiError) as refused:
        await service.set_role(HOUSEHOLD_ID, OWNER_ID, "member")
    assert refused.value.detail == service.NOT_CHANGEABLE
    await service.set_role(HOUSEHOLD_ID, MEMBER_ID, "admin")
    assert seeded.rows(
        "select role from public.household_members where user_id = %s", (MEMBER_ID,)
    ) == [("admin",)]


async def test_adding_a_member_creates_their_login_and_role_in_one_step(
    seeded: RealDb,
) -> None:
    draft = service.parse_member_input(" Kim ", " KIM.lee ", PASSWORD)
    assert draft.login_email == "kim.lee@household.invalid"
    added = await service.add_member(HOUSEHOLD_ID, draft, "admin")
    assert seeded.rows(
        "select role, display_name from public.household_members where user_id = %s",
        (added,),
    ) == [("admin", "Kim")]
    assert (
        await accounts.sign_in(accounts.auth_email_for_sign_in("kim.lee"), PASSWORD)
        == added
    )
    # The same login again is refused, and leaves no second login behind.
    with pytest.raises(ApiError) as refused:
        await service.add_member(HOUSEHOLD_ID, draft, "member")
    assert refused.value.detail == service.LOGIN_IN_USE
    assert count(seeded, "select count(*) from public.users") == 6


async def test_the_new_member_s_password_is_hashed_before_the_add_s_transaction(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The slow argon2 hash holds no transaction and no pooled connection."""
    hashed_inside: list[bool] = []
    real_hash = accounts.hash_password

    async def watched(password: str) -> str:
        hashed_inside.append(db.in_transaction())
        return await real_hash(password)

    monkeypatch.setattr(accounts, "hash_password", watched)
    draft = service.parse_member_input("Kim", "kim", PASSWORD)
    added = await service.add_member(HOUSEHOLD_ID, draft, "member")
    assert hashed_inside == [False]
    assert count(seeded, "select count(*) from public.household_members where user_id = %s", added) == 1  # fmt: skip


async def test_a_failed_add_leaves_no_login_behind(
    seeded: RealDb,
) -> None:
    draft = service.parse_member_input("Kim", "kim@example.invalid", PASSWORD)
    seeded.execute("drop function public.add_household_member(uuid, uuid, text)")
    with pytest.raises(ApiError):
        await service.add_member(HOUSEHOLD_ID, draft, "member")
    assert count(seeded, "select count(*) from public.users") == 5


async def test_a_failed_role_step_is_a_refusal_and_leaves_no_login_behind(
    seeded: RealDb,
) -> None:
    # The database's words never reach the person (TS answered the same refusal).
    draft = service.parse_member_input("Kim", "kim@example.invalid", PASSWORD)
    seeded.execute(
        "create function public.test_refuse_role() returns trigger language plpgsql "
        "as $$ begin raise exception 'boom from the database'; end $$"
    )
    seeded.execute(
        "create trigger test_refuse_role before update of role "
        "on public.household_members for each row "
        "execute function public.test_refuse_role()"
    )
    with pytest.raises(ApiError) as refused:
        await service.add_member(HOUSEHOLD_ID, draft, "admin")
    assert refused.value.detail == "Could not add the household member."
    assert count(seeded, "select count(*) from public.users") == 5


@pytest.mark.parametrize(
    ("name", "login", "password", "message"),
    [
        ("", "kim", PASSWORD, "Enter a name."),
        ("x" * 81, "kim", PASSWORD, "Name must be at most 80 characters."),
        ("Kim", " ", PASSWORD, "Enter an email or username."),
        ("Kim", "kim", "short", "Password must be at least 12 characters."),
        ("Kim", "a@", PASSWORD, "Enter a valid email address."),
        ("Kim", "k", PASSWORD, "Enter a valid username."),
    ],
)
def test_member_input_is_refused_in_the_typescript_order(
    name: str, login: str, password: str, message: str
) -> None:
    with pytest.raises(ApiError) as refused:
        service.parse_member_input(name, login, password)
    assert refused.value.detail == message


# ---- invites


async def test_an_invite_joins_its_own_household_once(seeded: RealDb) -> None:
    _, code = await service.create_invite(OWNER, HOUSEHOLD_ID, OWNER_ID)
    joined = await accounts.register("new@example.invalid", PASSWORD, code, "invite")
    assert seeded.rows(
        "select household_id::text from public.household_members where user_id = %s",
        (joined,),
    ) == [(HOUSEHOLD_ID,)]
    # Reused: refused, and no login is made.
    with pytest.raises(ApiError) as reused:
        await accounts.register("again@example.invalid", PASSWORD, code, "invite")
    assert reused.value.code is Code.invalid_invite
    assert count(seeded, "select count(*) from public.users") == 6


async def test_an_expired_or_revoked_invite_is_refused(seeded: RealDb) -> None:
    invite, expired = await service.create_invite(OWNER, HOUSEHOLD_ID, OWNER_ID)
    seeded.execute(
        "update public.household_invites set expires_at = now() - interval '1 minute' "
        "where id = %s",
        (invite["id"],),
    )
    revoked_invite, revoked = await service.create_invite(OWNER, HOUSEHOLD_ID, OWNER_ID)
    assert await service.revoke_invite(OWNER, HOUSEHOLD_ID, revoked_invite["id"])
    for code in (expired, revoked):
        with pytest.raises(ApiError) as refused:
            await accounts.register("new@example.invalid", PASSWORD, code, "invite")
        assert refused.value.code is Code.invalid_invite
    assert count(seeded, "select count(*) from public.users") == 5


async def test_an_invite_is_not_for_someone_who_already_has_a_login(
    seeded: RealDb,
) -> None:
    _, code = await service.create_invite(OWNER, HOUSEHOLD_ID, OWNER_ID)
    with pytest.raises(ApiError) as refused:
        await accounts.register("member@example.invalid", PASSWORD, code, "invite")
    assert refused.value.code is Code.invalid_credentials
    # The invite was not spent on them.
    assert count(seeded, "select count(*) from public.household_invites where used_at is null") == 1  # fmt: skip


async def test_another_household_s_invite_cannot_be_seen_or_revoked(
    seeded: RealDb,
) -> None:
    other = UserActor(OTHER_OWNER_ID, OTHER_HOUSEHOLD_ID)
    invite, _ = await service.create_invite(OWNER, HOUSEHOLD_ID, OWNER_ID)
    assert await service.list_invites(other, OTHER_HOUSEHOLD_ID) == []
    assert not await service.revoke_invite(other, OTHER_HOUSEHOLD_ID, invite["id"])
    assert not await service.revoke_invite(other, HOUSEHOLD_ID, invite["id"])
    assert not await service.revoke_invite(OWNER, HOUSEHOLD_ID, "not-a-uuid")
    assert [i["id"] for i in await service.list_invites(OWNER, HOUSEHOLD_ID)] == [
        invite["id"]
    ]


async def test_a_used_invite_cannot_be_revoked(seeded: RealDb) -> None:
    invite, code = await service.create_invite(OWNER, HOUSEHOLD_ID, OWNER_ID)
    await accounts.register("new@example.invalid", PASSWORD, code, "invite")
    assert not await service.revoke_invite(OWNER, HOUSEHOLD_ID, invite["id"])


# ---- creating a household


@pytest.mark.parametrize("policy", ["closed", "invite", "open"])
async def test_a_member_cannot_create_a_second_household(
    seeded: RealDb, policy: accounts.SignupPolicy
) -> None:
    with pytest.raises(ApiError) as refused:
        await service.create_household(MEMBER_ID, "Two", "Max", policy)
    assert refused.value.code is Code.already_in_household
    assert count(seeded, "select count(*) from public.households") == 2


@pytest.mark.parametrize(
    ("policy", "creates"), [("closed", False), ("invite", False), ("open", True)]
)
async def test_a_person_with_no_household_creates_one_as_the_policy_allows(
    seeded: RealDb, policy: accounts.SignupPolicy, creates: bool
) -> None:
    if not creates:
        with pytest.raises(ApiError) as refused:
            await service.create_household(LONER_ID, " Nest ", " Lo ", policy)
        assert refused.value.code is Code.household_exists
        assert count(seeded, "select count(*) from public.households") == 2
        return
    created = await service.create_household(LONER_ID, " Nest ", " Lo ", policy)
    assert seeded.rows(
        "select h.name, m.role, m.display_name from public.households h "
        "join public.household_members m on m.household_id = h.id where h.id = %s",
        (created,),
    ) == [("Nest", "owner", "Lo")]


@pytest.mark.parametrize("policy", ["closed", "invite", "open"])
async def test_the_first_household_of_an_empty_deploy_is_created_under_any_policy(
    real_db: RealDb, policy: accounts.SignupPolicy
) -> None:
    real_db.execute(
        "insert into public.users (id, email) values (%s, 'first@example.invalid')",
        (LONER_ID,),
    )
    created = await service.create_household(LONER_ID, "Home", "Lo", policy)
    assert count(real_db, "select count(*) from public.households where id = %s", created) == 1  # fmt: skip


async def test_a_household_needs_a_name_and_the_person_s_name(seeded: RealDb) -> None:
    with pytest.raises(ApiError) as refused:
        await service.create_household(LONER_ID, " ", "Lo", "open")
    assert refused.value.detail == "Enter a household name and your name."


# ---- the bot token


async def test_a_rotated_token_is_the_household_s_bearer_and_the_old_one_stops(
    seeded: RealDb,
) -> None:
    first, _ = await service.rotate_token(HOUSEHOLD_ID, OWNER_ID)
    second, issued_at = await service.rotate_token(HOUSEHOLD_ID, OWNER_ID)
    assert second.startswith("nt_hh_")
    assert len(second) == len("nt_hh_") + 43
    assert issued_at
    assert await lookup_bearer(second) == BearerHousehold(HOUSEHOLD_ID)
    assert not isinstance(await lookup_bearer(first), BearerHousehold)


# ---- AI connections


async def test_an_app_whose_access_token_ran_out_is_listed_while_it_can_refresh(
    seeded: RealDb,
) -> None:
    seeded.execute(
        "insert into public.oauth_tokens "
        "(token, user_id, expires_at, client_id, last_used_at) values "
        "('tok-old', %s, now() - interval '1 minute', 'idle-app', "
        "now() - interval '2 hours')",
        (MEMBER_ID,),
    )
    seeded.execute(
        "insert into public.refresh_tokens "
        "(token, user_id, expires_at, client_id, access_token) "
        "values ('ref-live', %s, now() + interval '29 days', 'idle-app', 'tok-old')",
        (MEMBER_ID,),
    )
    listed = await service.connections(MEMBER_ID)
    assert [c["client_id"] for c in listed] == ["idle-app"]
    assert listed[0]["last_used_at"] is not None
    assert await service.revoke_connection(MEMBER_ID, "idle-app") > 0
    assert await service.connections(MEMBER_ID) == []
    assert seeded.rows("select token from public.refresh_tokens") == []


async def test_a_person_disconnects_only_their_own_app(seeded: RealDb) -> None:
    for token, user_id, client in (
        ("tok-1", MEMBER_ID, "app-a"),
        ("tok-2", MEMBER_ID, None),
        ("tok-3", OWNER_ID, "app-a"),
    ):
        seeded.execute(
            "insert into public.oauth_tokens (token, user_id, expires_at, client_id) "
            "values (%s, %s, now() + interval '1 day', %s)",
            (token, user_id, client),
        )
    listed = await service.connections(MEMBER_ID)
    assert sorted(str(c["client_id"]) for c in listed) == ["None", "app-a"]
    assert await service.revoke_connection(MEMBER_ID, " app-a ") == 1
    assert await service.revoke_connection(MEMBER_ID, "unknown") == 1
    assert await service.connections(MEMBER_ID) == []
    assert [c["client_id"] for c in await service.connections(OWNER_ID)] == ["app-a"]
    for bad in ("", "x" * 201, "a\x00b", "a\u0085b"):
        with pytest.raises(ApiError) as refused:
            await service.revoke_connection(MEMBER_ID, bad)
        assert refused.value.detail == service.CHOOSE_APP


# ---- the agents' switches


async def test_a_member_cannot_turn_their_switch_on_while_the_household_s_is_off(
    seeded: RealDb,
) -> None:
    await service.set_household_switch(OWNER, HOUSEHOLD_ID, False)
    with pytest.raises(ApiError) as refused:
        await service.set_member_switch(MEMBER, HOUSEHOLD_ID, MEMBER_ID, "member", True)
    assert refused.value.detail == service.SWITCH_OFF_REFUSAL
    # The owner's own switch stays theirs to move.
    await service.set_member_switch(OWNER, HOUSEHOLD_ID, OWNER_ID, "owner", True)
    assert await service.agent_permissions(OWNER, HOUSEHOLD_ID, OWNER_ID) == {
        "household_allowed": False,
        "member_allowed": True,
    }


# d3bb0311's ``domain/settings.test.ts``: the household's switch is on unless
# stored as exactly false; each member's is off until set, per person.


@pytest.mark.parametrize(
    ("prefs", "allowed"),
    [
        (None, True),
        ([], True),
        ({}, True),
        ({"agents.destructive_allowed": True}, True),
        ({"agents.destructive_allowed": "false"}, True),
        ({"agents.destructive_allowed": 0}, True),
        ({"agents.destructive_allowed": None}, True),
        ({"agents.destructive_allowed": "off"}, True),
        ({"agents.destructive_allowed": False}, False),
    ],
)
def test_the_agents_switch_is_allowed_unless_stored_as_exactly_false(
    prefs: object, allowed: bool
) -> None:
    assert service.household_switch(prefs) is allowed


async def test_each_member_s_switch_is_off_until_set_and_apart_from_the_household_s(
    seeded: RealDb,
) -> None:
    async def member(user_id: str) -> bool:
        return (await service.agent_permissions(OWNER, HOUSEHOLD_ID, user_id))[
            "member_allowed"
        ]

    assert await member(MEMBER_ID) is False
    await service.set_member_switch(MEMBER, HOUSEHOLD_ID, MEMBER_ID, "member", True)
    assert await member(MEMBER_ID) is True
    # Per person, and apart from the household's own switch.
    assert await member(OWNER_ID) is False
    await service.set_household_switch(OWNER, HOUSEHOLD_ID, False)
    assert await member(MEMBER_ID) is True
    await service.set_member_switch(MEMBER, HOUSEHOLD_ID, MEMBER_ID, "member", False)
    assert await member(MEMBER_ID) is False
    assert (await service.agent_permissions(OWNER, HOUSEHOLD_ID, OWNER_ID))[
        "household_allowed"
    ] is False


# ---- the config


async def test_a_config_save_keeps_the_keys_it_does_not_own(seeded: RealDb) -> None:
    seeded.execute(
        "update public.households set household_preferences = %s::jsonb where id = %s",
        (
            json.dumps(
                {
                    "restock": {
                        "enabled": True,
                        "lastRunOn": "2026-11-28",
                        "lastRunAdded": 3,
                    },
                    "grocery.use_usual_store": True,
                    "agents.destructive_allowed": False,
                    "socialReaders": {"tiktok": True},
                }
            ),
            HOUSEHOLD_ID,
        ),
    )
    patch = service.parse_config_patch(
        {"name": " Nest ", "restock_weekday": 2.0, "timezone": "Europe/Kyiv"}
    )
    wire = await service.update_config(OWNER, HOUSEHOLD_ID, patch)
    assert wire["restock_weekday"] == 2
    assert isinstance(wire["restock_weekday"], int)
    stored = seeded.rows(
        "select name, household_preferences from public.households where id = %s",
        (HOUSEHOLD_ID,),
    )[0]
    assert stored[0] == "Nest"
    prefs = stored[1]
    assert prefs["restock"] == {
        "enabled": True,
        "weekday": 2,
        "time": "07:00",
        "lastRunOn": "2026-11-28",
        "lastRunAdded": 3,
    }
    assert prefs["grocery.use_usual_store"] is True
    assert prefs["agents.destructive_allowed"] is False
    assert prefs["socialReaders"] == {"tiktok": True, "facebook": False}
    assert prefs["timezone"] == "Europe/Kyiv"


@pytest.mark.parametrize(
    ("patch", "message"),
    [
        ({"name": "  "}, service.NAME_ERROR),
        (
            {"recipe_search_places": [{"name": "x", "kind": "shop"}]},
            service.PLACE_ERROR,
        ),
        ({"preferences": {"constraints": [1]}}, service.CONSTRAINTS_ERROR),
        ({"preferences": {"budget": 5}}, service.TEXT_ERROR),
        ({"timezone": "Mars/Base"}, service.TZ_ERROR),
        ({"restock_enabled": "yes"}, service.RESTOCK_ENABLED_ERROR),
        ({"restock_weekday": 7}, service.RESTOCK_WEEKDAY_ERROR),
        ({"restock_weekday": 1.5}, service.RESTOCK_WEEKDAY_ERROR),
        ({"restock_weekday": True}, service.RESTOCK_WEEKDAY_ERROR),
        ({"restock_time": "7:00"}, service.RESTOCK_TIME_ERROR),
        ({"restock_time": "0" + chr(0x667) + ":00"}, service.RESTOCK_TIME_ERROR),
        ({"plurals_same_food": 1}, service.PLURALS_ERROR),
        # The first rule broken is the one named.
        ({"name": "", "timezone": "Mars/Base"}, service.NAME_ERROR),
    ],
)
def test_a_config_patch_is_refused_as_typescript_refuses_it(
    patch: dict[str, Any], message: str
) -> None:
    with pytest.raises(ApiError) as refused:
        service.parse_config_patch(patch)
    assert refused.value.detail == message


async def test_the_effective_timezone_falls_back_to_the_owner_s_then_utc(
    seeded: RealDb,
) -> None:
    assert (await service.config_wire(BOT, HOUSEHOLD_ID))["effective_timezone"] == "UTC"
    seeded.execute(
        "insert into public.profiles (user_id, timezone) values (%s, 'Asia/Tokyo')",
        (OWNER_ID,),
    )
    wire = await service.config_wire(MEMBER, HOUSEHOLD_ID)
    assert (wire["timezone"], wire["effective_timezone"]) == (None, "Asia/Tokyo")


# ---- pictures


def _png(width: int, height: int) -> bytes:
    return (
        bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A])
        + (13).to_bytes(4, "big")
        + b"IHDR"
        + width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
        + bytes(5)
    )


def _jpeg(width: int, height: int) -> bytes:
    return (
        b"\xff\xd8\xff\xe0\x00\x04ab\xff\xc0\x00\x11\x08"
        + height.to_bytes(2, "big")
        + width.to_bytes(2, "big")
        + bytes(10)
    )


def _webp_vp8x(width: int, height: int) -> bytes:
    return (
        b"RIFF\x00\x00\x00\x00WEBPVP8X\x0a\x00\x00\x00"
        + bytes(4)
        + (width - 1).to_bytes(3, "little")
        + (height - 1).to_bytes(3, "little")
    )


@pytest.mark.parametrize(
    ("data", "outcome"),
    [
        (_png(64, 64), "image/png"),
        (_jpeg(256, 256), "image/jpeg"),
        (_webp_vp8x(32, 32), "image/webp"),
        (b"", "empty"),
        (_png(64, 64) + bytes(65536), "too_large_bytes"),
        (b"GIF89a" + bytes(30), "unsupported_type"),
        (_png(64, 64)[:20], "malformed"),
        (_png(64, 32), "not_square"),
        (_jpeg(257, 257), "too_large_dimensions"),
    ],
)
def test_a_picture_is_judged_by_its_own_bytes(data: bytes, outcome: str) -> None:
    checked = service.validate_avatar(data)
    got = checked if isinstance(checked, str) else checked.reason
    assert got == outcome


# ---- across the two servers


def ts(real: RealDb, tmp_path: Path, body: str, user_id: str = OWNER_ID) -> Any:
    return run_ts(
        real.owner_url,
        real.app_url,
        tmp_path,
        body,
        actor=user_actor(user_id, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        ownerId=OWNER_ID,
        memberId=MEMBER_ID,
        adminId=ADMIN_ID,
    )


async def test_the_config_each_server_saves_reads_back_through_the_other(
    seeded: RealDb, tmp_path: Path
) -> None:
    patch = service.parse_config_patch(
        {
            "name": "Nest",
            "recipe_search_places": [
                {"name": "Ny", "kind": "recipe_site", "url": " https://x.test "}
            ],
            "preferences": {"constraints": [" halal "], "budget": "low"},
            "restock_enabled": True,
            "restock_weekday": 3,
            "restock_time": "08:30",
            "plurals_same_food": True,
        }
    )
    await service.update_config(OWNER, HOUSEHOLD_ID, patch)
    await service.set_location(OWNER, HOUSEHOLD_ID, " Kyiv ")
    read = ts(
        seeded,
        tmp_path,
        """
        const h = await import(src + "/db/household.ts");
        const s = await import(src + "/db/settings.ts");
        return {
            config: await h.getHouseholdConfig(input.householdId),
            plurals: await h.getPluralsSameFood(input.householdId),
            location: await s.liveSettingsStore().getLocation(input.householdId),
        };
        """,
    )
    assert read == {
        "config": {
            "name": "Nest",
            "recipeSearchPlaces": [
                {"name": "Ny", "kind": "recipe_site", "url": "https://x.test"}
            ],
            "preferences": {
                "constraints": ["halal"],
                "budget": "low",
                "shoppingCadence": None,
                "timezone": None,
                "restock": {
                    "enabled": True,
                    "weekday": 3,
                    "time": "08:30",
                    "lastRunOn": None,
                },
                "socialReaders": {"tiktok": False, "facebook": False},
            },
        },
        "plurals": True,
        "location": "Kyiv",
    }
    ts(
        seeded,
        tmp_path,
        """
        const h = await import(src + "/db/household.ts");
        const { mergeHouseholdConfig, parseHouseholdConfigPatch } = await import(src + "/household.ts");
        const parsed = parseHouseholdConfigPatch({ name: "Den", restock_enabled: false, timezone: "Europe/Kyiv" });
        await h.updateHouseholdConfigLocked(input.householdId, (c) => mergeHouseholdConfig(c, parsed.value));
        await h.setPluralsSameFood(input.householdId, false);
        return null;
        """,
    )
    wire = await service.config_wire(MEMBER, HOUSEHOLD_ID)
    assert (wire["name"], wire["timezone"], wire["restock_enabled"]) == (
        "Den",
        "Europe/Kyiv",
        False,
    )
    assert (wire["restock_weekday"], wire["restock_time"]) == (3, "08:30")
    assert wire["plurals_same_food"] is False
    assert wire["preferences"]["constraints"] == ["halal"]


async def test_members_each_server_changes_read_back_through_the_other(
    seeded: RealDb, tmp_path: Path
) -> None:
    await service.set_role(HOUSEHOLD_ID, MEMBER_ID, "admin")
    await service.update_display_name(HOUSEHOLD_ID, MEMBER_ID, " Maxi ")
    await service.set_member_switch(MEMBER, HOUSEHOLD_ID, MEMBER_ID, "member", True)
    added = await service.add_member(
        HOUSEHOLD_ID, service.parse_member_input("Kim", "kim", PASSWORD), "member"
    )
    read = ts(
        seeded,
        tmp_path,
        """
        const h = await import(src + "/db/household.ts");
        const s = await import(src + "/db/settings.ts");
        const m = await h.getHouseholdMembership(input.memberId, input.householdId);
        return {
            member: m,
            switch: await s.liveSettingsStore().getMemberAgentsCanDelete(input.householdId, input.memberId),
            members: (await h.listHouseholdMembers(input.householdId)).map((x) => x.displayName),
        };
        """,
    )
    assert read["member"]["role"] == "admin"
    assert read["member"]["displayName"] == "Maxi"
    assert read["switch"] is True
    assert read["members"] == ["Ada", "Kim", "Maxi", "Olive"]
    assert added
    ts(
        seeded,
        tmp_path,
        """
        const h = await import(src + "/db/household.ts");
        const s = await import(src + "/db/settings.ts");
        await h.transferHouseholdOwnership(input.householdId, input.ownerId, input.memberId);
        await h.updateMemberDisplayName(input.householdId, input.adminId, "Adele");
        await s.liveSettingsStore().setAgentDestructiveAllowed(input.householdId, false);
        return null;
        """,
    )
    members = {m["user_id"]: m for m in await service.list_members(OWNER, HOUSEHOLD_ID)}
    assert members[MEMBER_ID]["role"] == "owner"
    assert members[OWNER_ID]["role"] == "admin"
    assert members[ADMIN_ID]["display_name"] == "Adele"
    perms = await service.agent_permissions(MEMBER, HOUSEHOLD_ID, MEMBER_ID)
    assert perms == {"household_allowed": False, "member_allowed": True}


def _fixed_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """The api's invite codes and tokens made of fixed bytes: TypeScript's answer to
    one is recorded (``ts_recorded``), so the code it is asked about stays the same."""

    def token_bytes(n: int) -> bytes:
        return bytes(range(n))

    monkeypatch.setattr(service, "secrets", SimpleNamespace(token_bytes=token_bytes))


async def test_invites_each_server_writes_read_back_through_the_other(
    seeded: RealDb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_secrets(monkeypatch)
    invite, code = await service.create_invite(OWNER, HOUSEHOLD_ID, OWNER_ID)
    read = run_ts(
        seeded.owner_url,
        seeded.app_url,
        tmp_path,
        """
        const i = await import(src + "/db/invites.ts");
        return {
            listed: (await i.listHouseholdInvites(input.householdId)).map((x) => x.id),
            peek: await i.peekInviteCode(input.code),
        };
        """,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        code=code,
    )
    assert read["listed"] == [invite["id"]]
    assert read["peek"] not in (None, False)
    created = run_ts(
        seeded.owner_url,
        seeded.app_url,
        tmp_path,
        """
        const i = await import(src + "/db/invites.ts");
        const made = await i.createHouseholdInvite(input.householdId, input.ownerId);
        return { id: made.invite.id, code: made.code };
        """,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        ownerId=OWNER_ID,
    )
    assert created["id"] in [
        i["id"] for i in await service.list_invites(OWNER, HOUSEHOLD_ID)
    ]
    joined = await accounts.register(
        "ts@example.invalid", PASSWORD, created["code"], "invite"
    )
    assert joined
    assert await service.revoke_invite(OWNER, HOUSEHOLD_ID, invite["id"])


async def test_a_token_either_server_rotates_is_the_bearer_for_the_other(
    seeded: RealDb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_secrets(monkeypatch)
    token, _ = await service.rotate_token(HOUSEHOLD_ID, OWNER_ID)
    found = run_ts(
        seeded.owner_url,
        seeded.app_url,
        tmp_path,
        """
        const t = await import(src + "/db/tokens.ts");
        return await t.lookupBearer(input.token);
        """,
        actor={"kind": "system"},
        token=token,
    )
    assert (found["kind"], found["householdId"]) == ("household", HOUSEHOLD_ID)
    minted = run_ts(
        seeded.owner_url,
        seeded.app_url,
        tmp_path,
        """
        const h = await import(src + "/db/household.ts");
        const k = await import(src + "/household-token.ts");
        const token = k.generateHouseholdToken();
        await h.rotateHouseholdMcpToken({
            householdId: input.householdId,
            tokenHashHex: k.householdTokenHashHex(k.hashHouseholdToken(token)),
            issuedBy: input.ownerId,
        });
        return token;
        """,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        ownerId=OWNER_ID,
    )
    assert await lookup_bearer(minted) == BearerHousehold(HOUSEHOLD_ID)
    assert not isinstance(await lookup_bearer(token), BearerHousehold)


async def test_a_picture_each_server_saves_reads_back_through_the_other(
    seeded: RealDb, tmp_path: Path
) -> None:
    await service.set_avatar(MEMBER, HOUSEHOLD_ID, MEMBER_ID, _png(64, 64))
    read = ts(
        seeded,
        tmp_path,
        """
        const a = await import(src + "/db/avatars.ts");
        const got = await a.getAvatar(input.householdId, input.memberId);
        return { type: got.contentType, bytes: Array.from(got.bytes) };
        """,
        user_id=MEMBER_ID,
    )
    assert read == {"type": "image/png", "bytes": list(_png(64, 64))}
    ts(
        seeded,
        tmp_path,
        """
        const a = await import(src + "/db/avatars.ts");
        await a.setAvatar(input.householdId, input.ownerId, "image/jpeg", new Uint8Array(input.jpeg));
        return null;
        """.replace("input.jpeg", json.dumps(list(_jpeg(8, 8)))),
    )
    found = await service.avatar(MEMBER, HOUSEHOLD_ID, OWNER_ID)
    assert found is not None
    assert (found["content_type"], bytes(found["bytes"])) == ("image/jpeg", _jpeg(8, 8))


async def test_a_member_the_typescript_server_adds_is_listed_by_the_api(
    seeded: RealDb, tmp_path: Path
) -> None:
    added = run_ts(
        seeded.owner_url,
        seeded.app_url,
        tmp_path,
        """
        const h = await import(src + "/db/household.ts");
        const { parseMemberInput } = await import(src + "/household.ts");
        const draft = parseMemberInput({ display_name: "Kim", login: "kim", password: input.password });
        const done = await h.addHouseholdMemberForHousehold(input.householdId, draft.value);
        return done.userId;
        """,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        password=PASSWORD,
    )
    names = [m["display_name"] for m in await service.list_members(OWNER, HOUSEHOLD_ID)]
    assert names == ["Ada", "Kim", "Max", "Olive"]
    assert (
        await accounts.sign_in(accounts.auth_email_for_sign_in("kim"), PASSWORD)
        == added
    )
