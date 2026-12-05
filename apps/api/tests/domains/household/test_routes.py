"""``/api/v1/household``: who may do what, for each kind of viewer, and nothing
crossing from one household to another."""

import asyncio
import json
from typing import Any

import pytest

from foodable_api.core.auth.site_sessions import create_session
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
    served,
)

BASE = "/api/v1/household"
PASSWORD = "correct horse battery"
PNG_64 = (
    bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A])
    + (13).to_bytes(4, "big")
    + b"IHDR"
    + (64).to_bytes(4, "big")
    + (64).to_bytes(4, "big")
    + bytes(5)
)
VIEWERS = {
    "owner": OWNER_ID,
    "admin": ADMIN_ID,
    "member": MEMBER_ID,
    "loner": LONER_ID,
    "other": OTHER_OWNER_ID,
}


@pytest.fixture
def seeded(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    return real_db


async def call(
    real: RealDb,
    who: str,
    method: str,
    path: str,
    body: Any = None,
    **options: Any,
) -> Any:
    token = await create_session(VIEWERS[who], None, None)
    async with served(auth_app(real, **options.pop("env", {})), real) as client:
        client.cookies.set("nm_session", token)
        if isinstance(body, bytes):
            return await client.request(method, path, content=body, **options)
        return await client.request(method, path, json=body, **options)


def roles(real: RealDb) -> dict[str, str]:
    return dict(
        real.rows(
            "select user_id::text, role from public.household_members "
            "where household_id = %s",
            (HOUSEHOLD_ID,),
        )
    )


SEED_ROLES = {OWNER_ID: "owner", ADMIN_ID: "admin", MEMBER_ID: "member"}

# What each viewer gets from each route: the TS route's guard (requireMember,
# requireManager, requireOwner, requireAction) as an api status.
MATRIX: list[tuple[str, str, Any, dict[str, int]]] = [
    ("GET", "/settings", None, {"owner": 200, "admin": 200, "member": 200, "loner": 403}),
    ("PATCH", "/settings", {"name": "Den"}, {"owner": 200, "admin": 200, "member": 403, "loner": 403}),
    ("PUT", "/social-readers/tiktok", {"enabled": False}, {"owner": 200, "admin": 403, "member": 403, "loner": 403}),
    ("GET", "/members", None, {"owner": 200, "admin": 200, "member": 200, "loner": 403}),
    ("GET", "/invites", None, {"owner": 200, "admin": 403, "member": 403, "loner": 403}),
    ("POST", "/invites", None, {"owner": 201, "admin": 403, "member": 403, "loner": 403}),
    ("POST", "/tokens", None, {"owner": 201, "admin": 403, "member": 403, "loner": 403}),
    ("GET", "/ai-connections", None, {"owner": 200, "admin": 200, "member": 200, "loner": 403}),
    ("GET", "/agent-permissions", None, {"owner": 200, "admin": 200, "member": 200, "loner": 403}),
    ("PUT", "/agent-permissions", {"household_allowed": True}, {"owner": 200, "admin": 403, "member": 403, "loner": 403}),
    ("PUT", f"/members/{MEMBER_ID}/role", {"role": "admin"}, {"owner": 200, "admin": 403, "member": 403, "loner": 403}),
    ("POST", f"/members/{MEMBER_ID}/make-owner", None, {"owner": 200, "admin": 403, "member": 403, "loner": 403}),
    ("DELETE", f"/members/{MEMBER_ID}?confirm=true", None, {"owner": 204, "admin": 403, "member": 403, "loner": 403}),
]  # fmt: skip


@pytest.mark.parametrize(
    ("method", "path", "body", "who", "status"),
    [
        pytest.param(method, path, body, who, status, id=f"{method} {path} {who}")
        for method, path, body, expected in MATRIX
        for who, status in expected.items()
    ],
)
async def test_each_route_answers_each_viewer_as_typescript_guards_it(
    seeded: RealDb, method: str, path: str, body: Any, who: str, status: int
) -> None:
    res = await call(seeded, who, method, BASE + path, body)
    assert res.status_code == status, res.text
    if who == "loner":
        assert res.json()["code"] == "no_household"


async def test_another_household_s_owner_cannot_reach_this_household(
    seeded: RealDb,
) -> None:
    # Their own household reads as theirs alone.
    names = await call(seeded, "other", "GET", f"{BASE}/members")
    assert [m["display_name"] for m in names.json()["members"]] == ["Otto"]
    settings = await call(
        seeded, "other", "PATCH", f"{BASE}/settings", {"name": "Mine"}
    )
    assert settings.json()["name"] == "Mine"
    # This household's people are not theirs to name.
    for method, path, body in (
        ("GET", f"/members/{MEMBER_ID}", None),
        ("PUT", f"/members/{MEMBER_ID}/role", {"role": "admin"}),
        ("POST", f"/members/{MEMBER_ID}/make-owner", None),
        ("DELETE", f"/members/{MEMBER_ID}?confirm=true", None),
    ):
        res = await call(seeded, "other", method, BASE + path, body)
        assert res.status_code == 404, (method, path)
    assert (await call(seeded, "other", "GET", f"{BASE}/avatars/{MEMBER_ID}")).status_code == 404  # fmt: skip
    assert roles(seeded) == SEED_ROLES
    assert seeded.rows(
        "select name from public.households where id = %s", (HOUSEHOLD_ID,)
    ) == [("Home",)]
    assert seeded.rows(
        "select name from public.households where id = %s", (OTHER_HOUSEHOLD_ID,)
    ) == [("Mine",)]


@pytest.mark.parametrize(
    ("who", "method", "path", "body", "reason"),
    [
        ("member", "PUT", f"/members/{MEMBER_ID}/role", {"role": "admin"}, None),
        ("admin", "PUT", f"/members/{ADMIN_ID}/role", {"role": "admin"}, None),
        ("admin", "PUT", f"/members/{OWNER_ID}/role", {"role": "member"}, None),
        ("admin", "POST", f"/members/{ADMIN_ID}/make-owner", None, None),
        ("admin", "POST", "/tokens", None, None),
        ("admin", "POST", "/members", {"display_name": "Kim", "login": "kim", "password": PASSWORD, "role": "admin"}, "Only the owner can choose a role."),
        ("admin", "POST", "/members", {"display_name": "Kim", "login": "kim", "password": PASSWORD, "role": "boss"}, "Only the owner can choose a role."),
        ("admin", "POST", "/members", {"display_name": "Kim", "login": "kim", "password": PASSWORD, "role": 5}, "Only the owner can choose a role."),
        ("owner", "PUT", f"/members/{OWNER_ID}/role", {"role": "boss"}, "You are the owner. Transfer ownership to change your role."),
        ("owner", "PUT", f"/members/{OWNER_ID}/role", {"role": "member"}, "You are the owner. Transfer ownership to change your role."),
        ("owner", "POST", f"/members/{OWNER_ID}/make-owner", None, "You are already the owner."),
        ("owner", "DELETE", f"/members/{OWNER_ID}?confirm=true", None, "You can't remove yourself. Make someone else the owner first."),
    ],
)  # fmt: skip
async def test_no_one_gains_a_role_they_were_not_given(
    seeded: RealDb,
    who: str,
    method: str,
    path: str,
    body: Any,
    reason: str | None,
) -> None:
    res = await call(seeded, who, method, BASE + path, body)
    assert res.status_code == 403, res.text
    if reason is not None:
        assert res.json()["detail"] == reason
    assert roles(seeded) == SEED_ROLES
    assert seeded.rows("select count(*) from public.household_mcp_tokens") == [(0,)]
    assert seeded.rows("select count(*) from public.users") == [(5,)]


async def test_a_hand_over_through_the_route_keeps_the_old_owner_an_admin(
    seeded: RealDb,
) -> None:
    res = await call(seeded, "owner", "POST", f"{BASE}/members/{MEMBER_ID}/make-owner")
    assert res.status_code == 200
    got = {m["user_id"]: m["role"] for m in res.json()["members"]}
    assert got == {OWNER_ID: "admin", ADMIN_ID: "admin", MEMBER_ID: "owner"}
    assert roles(seeded) == got


async def test_a_doubled_hand_over_refuses_the_loser_with_typescript_s_reason(
    seeded: RealDb,
) -> None:
    # A double click on "Make owner": every post passes the route's own check, then
    # the database function refuses all but the first, as TS's memberActionError
    # shows it (a 400 page there, a 409 here, never a 500).
    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(seeded), seeded) as client:
        client.cookies.set("nm_session", token)
        answers = await asyncio.gather(
            *(client.post(f"{BASE}/members/{MEMBER_ID}/make-owner") for _ in range(3))
        )
    statuses = sorted(res.status_code for res in answers)
    assert statuses == [200, 409, 409]
    assert {res.json()["detail"] for res in answers if res.status_code == 409} == {
        "Failed to transfer ownership: only the household owner may transfer ownership"
    }
    assert roles(seeded) == {OWNER_ID: "admin", ADMIN_ID: "admin", MEMBER_ID: "owner"}


async def test_revoking_an_invite_twice_succeeds_as_typescript_s_revoke_does(
    seeded: RealDb,
) -> None:
    # TS's revoke route ignores whether an unused invite was found and redirects: a
    # second click on "Revoke" is not an error.
    created = await call(seeded, "owner", "POST", f"{BASE}/invites")
    assert created.status_code == 201
    invite_id = created.json()["invite"]["id"]
    for _ in range(2):
        res = await call(seeded, "owner", "DELETE", f"{BASE}/invites/{invite_id}")
        assert (res.status_code, res.text) == (204, "")
    assert seeded.rows(
        "select count(*) from public.household_invites where id = %s", (invite_id,)
    ) == [(0,)]


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/members", {"display_name": "Kim", "login": "kim", "password": PASSWORD, "role": "boss"}),
        ("POST", "/members", {"display_name": "Kim", "login": "kim", "password": PASSWORD, "role": ["admin"]}),
        ("PUT", f"/members/{MEMBER_ID}/role", {"role": "owner"}),
        ("PUT", f"/members/{MEMBER_ID}/role", {"role": None}),
    ],
)  # fmt: skip
async def test_the_owner_choosing_no_known_role_is_told_the_choices(
    seeded: RealDb, method: str, path: str, body: Any
) -> None:
    res = await call(seeded, "owner", method, BASE + path, body)
    assert (res.status_code, res.json()["detail"]) == (422, "Choose admin or member.")
    assert roles(seeded) == SEED_ROLES
    assert seeded.rows("select count(*) from public.users") == [(5,)]


async def test_an_admin_adds_a_member_and_the_owner_an_admin(seeded: RealDb) -> None:
    by_admin = await call(
        seeded,
        "admin",
        "POST",
        f"{BASE}/members",
        {"display_name": "Kim", "login": "kim", "password": PASSWORD},
    )
    assert by_admin.status_code == 201
    assert by_admin.json()["role"] == "member"
    by_owner = await call(
        seeded,
        "owner",
        "POST",
        f"{BASE}/members",
        {"display_name": "Lee", "login": "Lee@Example.Invalid", "password": PASSWORD, "role": "admin"},
    )  # fmt: skip
    assert by_owner.status_code == 201
    assert roles(seeded)[by_owner.json()["user_id"]] == "admin"
    again = await call(
        seeded,
        "owner",
        "POST",
        f"{BASE}/members",
        {"display_name": "Kim 2", "login": "kim", "password": PASSWORD},
    )
    assert again.status_code == 409
    assert again.json()["detail"] == "That login is already in use."


async def test_removing_needs_the_confirmation(seeded: RealDb) -> None:
    res = await call(
        seeded, "owner", "DELETE", f"{BASE}/members/{MEMBER_ID}?confirm=false"
    )
    assert res.status_code == 422
    assert res.json()["detail"] == "Confirm removing Max in the sheet."
    assert roles(seeded) == SEED_ROLES


async def test_a_member_renames_only_themselves(seeded: RealDb) -> None:
    res = await call(
        seeded, "member", "PATCH", f"{BASE}/members/me", {"display_name": " Maxi "}
    )
    assert res.status_code == 200
    assert (res.json()["user_id"], res.json()["display_name"]) == (MEMBER_ID, "Maxi")
    long = await call(
        seeded, "member", "PATCH", f"{BASE}/members/me", {"display_name": "x" * 81}
    )
    assert long.status_code == 422
    assert long.json()["detail"] == "Name must be at most 80 characters."


async def test_settings_change_and_read_back_with_the_location(seeded: RealDb) -> None:
    res = await call(
        seeded,
        "admin",
        "PATCH",
        f"{BASE}/settings",
        {"restock_enabled": True, "restock_weekday": 1, "location": " Kyiv "},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["restock_enabled"], body["restock_weekday"], body["location"]) == (
        True,
        1,
        "Kyiv",
    )
    bad = await call(
        seeded, "owner", "PATCH", f"{BASE}/settings", {"restock_time": "25:00"}
    )
    assert bad.status_code == 422
    assert bad.json()["detail"] == "Enter a time as HH:MM, 24-hour."


async def test_the_settings_say_how_many_lines_the_last_restock_added(
    seeded: RealDb,
) -> None:
    # The Restock page's "Last ran ..., added N": unknown before any counted run.
    before = await call(seeded, "member", "GET", f"{BASE}/settings")
    assert before.json()["restock_last_run_added"] is None
    seeded.execute(
        "update public.households set household_preferences = jsonb_set("
        "coalesce(household_preferences, '{}'::jsonb), '{restock}', "
        '\'{"enabled": true, "weekday": 2, "time": "08:00", '
        '"lastRunOn": "2026-11-30", "lastRunAdded": 3}\'::jsonb)'
    )
    after = await call(seeded, "member", "GET", f"{BASE}/settings")
    assert after.status_code == 200, after.text
    assert (
        after.json()["restock_last_run_on"],
        after.json()["restock_last_run_added"],
    ) == (
        "2026-11-30",
        3,
    )


async def test_turning_a_reader_on_needs_the_terms_confirmed(seeded: RealDb) -> None:
    res = await call(
        seeded, "owner", "PUT", f"{BASE}/social-readers/tiktok", {"enabled": True}
    )
    assert res.status_code == 422
    ok = await call(
        seeded,
        "owner",
        "PUT",
        f"{BASE}/social-readers/facebook",
        {"enabled": True, "confirm": True},
    )
    assert ok.json()["preferences"]["social_readers"] == {
        "tiktok": False,
        "facebook": True,
    }


async def test_the_new_token_is_shown_once_and_never_cached(seeded: RealDb) -> None:
    res = await call(seeded, "owner", "POST", f"{BASE}/tokens")
    assert res.status_code == 201
    assert res.headers["cache-control"] == "no-store"
    assert res.json()["token"].startswith("nt_hh_")


async def test_a_picture_is_served_to_the_household_with_its_own_policy(
    seeded: RealDb,
) -> None:
    put = await call(seeded, "member", "PUT", f"{BASE}/avatars/me", PNG_64)
    assert put.status_code == 200, put.text
    assert put.json()["content_type"] == "image/png"
    got = await call(seeded, "owner", "GET", f"{BASE}/avatars/{MEMBER_ID}")
    assert got.status_code == 200
    assert got.content == PNG_64
    assert got.headers["content-type"] == "image/png"
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert got.headers["content-disposition"] == "inline"
    assert got.headers["content-security-policy"] == "default-src 'none'; sandbox"
    etag = got.headers["etag"]
    same = await call(
        seeded,
        "admin",
        "GET",
        f"{BASE}/avatars/{MEMBER_ID}",
        headers={"if-none-match": etag},
    )
    assert same.status_code == 304
    for path in (f"/avatars/{OWNER_ID}", "/avatars/not-a-uuid"):
        assert (await call(seeded, "owner", "GET", BASE + path)).status_code == 404
    gone = await call(seeded, "member", "DELETE", f"{BASE}/avatars/me")
    assert gone.status_code == 204
    assert (
        await call(seeded, "owner", "GET", f"{BASE}/avatars/{MEMBER_ID}")
    ).status_code == 404


async def test_a_picture_that_breaks_the_rules_is_refused_in_their_words(
    seeded: RealDb,
) -> None:
    flat = await call(
        seeded, "member", "PUT", f"{BASE}/avatars/me", b"GIF89a" + bytes(30)
    )
    assert flat.status_code == 422
    assert flat.json()["detail"] == "Use a JPEG, PNG or WebP picture."
    huge = await call(seeded, "member", "PUT", f"{BASE}/avatars/me", bytes(97 * 1024))
    assert huge.status_code == 413
    assert huge.json()["detail"].startswith("Pictures must be 64 KB or smaller. Pick")


async def test_a_member_s_switch_waits_for_the_household_s(seeded: RealDb) -> None:
    off = await call(
        seeded,
        "owner",
        "PUT",
        f"{BASE}/agent-permissions",
        {"household_allowed": False},
    )
    assert off.json() == {"household_allowed": False, "member_allowed": False}
    refused = await call(
        seeded, "member", "PUT", f"{BASE}/agent-permissions", {"member_allowed": True}
    )
    assert refused.status_code == 409
    assert (
        refused.json()["detail"]
        == "Agents cannot delete while the household switch is off."
    )


async def test_disconnecting_an_app_is_always_the_viewer_s_own(seeded: RealDb) -> None:
    for token, user_id in (("tok-m", MEMBER_ID), ("tok-o", OWNER_ID)):
        seeded.execute(
            "insert into public.oauth_tokens (token, user_id, expires_at, client_id) "
            "values (%s, %s, now() + interval '1 day', 'app-a')",
            (token, user_id),
        )
    listed = await call(seeded, "member", "GET", f"{BASE}/ai-connections")
    assert [c["client_id"] for c in listed.json()["connections"]] == ["app-a"]
    res = await call(seeded, "member", "DELETE", f"{BASE}/ai-connections/app-a")
    assert res.status_code == 204
    assert seeded.rows("select user_id::text from public.oauth_tokens") == [(OWNER_ID,)]


@pytest.mark.parametrize("policy", ["closed", "invite", "open"])
async def test_create_household_follows_the_signup_policy(
    seeded: RealDb, policy: str
) -> None:
    env = {"env": {"FOODABLE_SIGNUP_POLICY": policy}}
    body = {"household_name": "Nest", "display_name": "Lo"}
    member = await call(seeded, "member", "POST", BASE, body, **env)
    assert member.status_code == 403
    assert member.json()["code"] == "already_in_household"
    blank = await call(seeded, "loner", "POST", BASE, {"household_name": " ", "display_name": "Lo"}, **env)  # fmt: skip
    assert blank.status_code == 422
    assert blank.json()["detail"] == "Enter a household name and your name."
    loner = await call(seeded, "loner", "POST", BASE, body, **env)
    if policy == "open":
        assert loner.status_code == 201, loner.text
        assert (await call(seeded, "loner", "GET", f"{BASE}/settings")).json()[
            "name"
        ] == "Nest"
    else:
        assert loner.status_code == 403
        assert loner.json()["code"] == "household_exists"


NUL_REQUESTS: list[tuple[str, str, str, Any]] = [
    ("loner", "POST", "", {"household_name": "Ho\0me", "display_name": "Lo"}),
    ("loner", "POST", "", {"household_name": "Home", "display_name": "L\0o"}),
    ("member", "PATCH", "/members/me", {"display_name": "M\0x"}),
    ("owner", "POST", "/members", {"display_name": "K\0m", "login": "kim", "password": PASSWORD}),
    ("owner", "POST", "/members", {"display_name": "Kim", "login": "k\0m", "password": PASSWORD}),
    ("owner", "PATCH", "/settings", {"name": "D\0n"}),
    ("owner", "PATCH", "/settings", {"timezone": "U\0TC"}),
    ("owner", "PATCH", "/settings", {"restock_time": "0\x009:00"}),
    ("owner", "PATCH", "/settings", {"location": "Pa\0ris"}),
    ("owner", "PATCH", "/settings", {"recipe_search_places": [{"name": "S\0", "kind": "grocery"}]}),
    ("owner", "PATCH", "/settings", {"recipe_search_places": [{"name": "S", "kind": "grocery", "url": "h\0"}]}),
    ("owner", "PATCH", "/settings", {"preferences": {"budget": "lo\0w"}}),
    ("owner", "PATCH", "/settings", {"preferences": {"shopping_cadence": "we\0ekly"}}),
    ("owner", "PATCH", "/settings", {"preferences": {"constraints": ["no\0ne"]}}),
]  # fmt: skip


@pytest.mark.parametrize(("who", "method", "path", "body"), NUL_REQUESTS)
async def test_a_nul_in_any_text_is_refused_as_invalid_input(
    seeded: RealDb, who: str, method: str, path: str, body: Any
) -> None:
    """Postgres text cannot hold a NUL: the request is a 422 naming the field, never a
    failed statement (a 500) or the database's own words, and nothing is written."""
    before = seeded.rows(
        "select row_to_json(h)::text from public.households h order by id"
    )
    response = await call(
        seeded,
        who,
        method,
        f"{BASE}{path}",
        body,
        env={"FOODABLE_SIGNUP_POLICY": "open"},
    )
    assert response.status_code == 422, response.text
    assert "byte sequence" not in response.text
    assert "Text cannot hold a NUL character" in response.text
    assert seeded.rows("select row_to_json(h)::text from public.households h order by id") == before  # fmt: skip
    assert seeded.rows("select count(*) from public.users") == [(5,)]


@pytest.mark.parametrize(
    "body",
    [
        {"recipe_search_places": [{"name": "S\ud800", "kind": "grocery"}]},
        {"recipe_search_places": [{"name": "S", "kind": "grocery", "url": "h\udc00"}]},
        {"preferences": {"budget": "ab\ud800cd"}},
        {"preferences": {"shopping_cadence": "we\udfffekly"}},
        {"preferences": {"constraints": ["none", "\ud800"]}},
    ],
)  # fmt: skip
async def test_a_lone_surrogate_in_the_stored_json_is_refused_as_invalid_input(
    seeded: RealDb, body: Any
) -> None:
    """The places and preferences are stored as jsonb, which cannot hold a lone
    surrogate's escape: a 422 naming the field, as for a NUL, never a 500."""
    before = seeded.rows(
        "select row_to_json(h)::text from public.households h order by id"
    )
    # Escaped as JSON.stringify writes it; httpx's own encoder cannot write one.
    response = await call(
        seeded,
        "owner",
        "PATCH",
        f"{BASE}/settings",
        json.dumps(body).encode(),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 422, response.text
    assert "Text cannot hold a lone surrogate" in response.text
    assert seeded.rows("select row_to_json(h)::text from public.households h order by id") == before  # fmt: skip


@pytest.mark.parametrize("field", ["name", "location"])
async def test_a_lone_surrogate_in_a_text_column_is_stored_as_a_replacement(
    seeded: RealDb, field: str
) -> None:
    # As every REST text since P7 (``PostgresText``): written as U+FFFD, as Bun.sql
    # writes it.
    response = await call(
        seeded,
        "owner",
        "PATCH",
        f"{BASE}/settings",
        json.dumps({field: "ab\ud800cd"}).encode(),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 200, response.text
    assert response.json()[field] == "ab\ufffdcd"


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("PUT", "/members/a%00b/role", {"role": "admin"}),
        ("POST", "/members/a%00b/make-owner", None),
        ("DELETE", "/members/a%00b?confirm=true", None),
        ("GET", "/avatars/a%00b", None),
        ("DELETE", "/ai-connections/a%00b", None),
        ("DELETE", "/invites/a%00b", None),
    ],
)
async def test_a_nul_in_an_id_names_nobody(
    seeded: RealDb, method: str, path: str, body: Any
) -> None:
    response = await call(seeded, "owner", method, f"{BASE}{path}", body)
    assert response.status_code < 500, response.text
    assert "byte sequence" not in response.text
    assert roles(seeded) == SEED_ROLES
