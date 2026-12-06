"""``/api/v1/weight``: the signed-in person's weigh-ins."""

from datetime import UTC, datetime
from typing import Any

import pytest

from foodable_api.core.actor import UserActor
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.clock import PARITY_NOW_ENV
from foodable_api.domains.weight import service
from tests.core.conftest import (
    HOUSEHOLD_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    seed_household,
    served,
)

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
AT = "2026-11-30T07:30:00.000Z"


@pytest.fixture
def seeded(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    return real_db


async def call(
    real: RealDb, user_id: str, method: str, path: str, body: Any = None
) -> Any:
    token = await create_session(user_id, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(method, path, json=body)


async def call_raw(
    real: RealDb, user_id: str, method: str, path: str, body: str
) -> Any:
    """A request whose JSON body is written out: ``Infinity``, ``\\u0000`` and a lone
    surrogate's escape are JSON a client can send that ``json=`` cannot."""
    token = await create_session(user_id, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(
            method, path, content=body, headers={"content-type": "application/json"}
        )


# ---- /api/v1/weight


async def test_a_weigh_in_needs_a_unit_until_the_person_has_one(
    seeded: RealDb,
) -> None:
    res = await call(seeded, OWNER_ID, "POST", "/api/v1/weight/entries", {"weight": 80})
    assert res.status_code == 422
    assert res.json()["detail"] == service.NO_UNIT
    seeded.execute(
        "insert into public.profiles (user_id, preferred_weight_unit) values (%s, 'lb')",
        (OWNER_ID,),
    )
    res = await call(
        seeded, OWNER_ID, "POST", "/api/v1/weight/entries",
        {"weight": 180, "logged_at": AT},
    )  # fmt: skip
    assert res.status_code == 201
    assert res.json()["weight_g"] == 81647
    listed = await call(
        seeded, OWNER_ID, "GET", "/api/v1/weight/entries?date=2026-11-30"
    )
    assert listed.json()["unit"] == "lb"
    assert [e["weight_g"] for e in listed.json()["entries"]] == [81647]


async def test_an_implausible_weigh_in_is_refused_with_the_likely_unit(
    seeded: RealDb,
) -> None:
    res = await call(
        seeded, OWNER_ID, "POST", "/api/v1/weight/entries", {"weight": 30, "unit": "lb"}
    )
    assert res.status_code == 422
    assert res.json()["detail"] == (
        "30 lb is outside the plausible body-weight range (20\u2013500 kg / 44\u20131102 lb)."
        " Double-check the number and unit. If you meant 30 kg, pass unit: 'kg'."
    )


async def test_a_weigh_in_is_changed_and_deleted_by_its_person_only(
    seeded: RealDb,
) -> None:
    created = await call(
        seeded, OWNER_ID, "POST", "/api/v1/weight/entries",
        {"weight": 82.5, "unit": "kg", "logged_at": AT},
    )  # fmt: skip
    entry_id = created.json()["id"]
    path = f"/api/v1/weight/entries/{entry_id}"
    changed = await call(
        seeded, OWNER_ID, "PATCH", path, {"weight": 82.4, "unit": "kg", "notes": "x"}
    )
    assert changed.status_code == 200
    assert (changed.json()["weight_g"], changed.json()["notes"]) == (82400, "x")
    other = await call(seeded, MEMBER_ID, "PATCH", path, {"notes": "mine"})
    assert other.status_code == 404
    assert other.json()["detail"] == service.ENTRY_NOT_FOUND
    assert (await call(seeded, MEMBER_ID, "DELETE", path)).status_code == 404
    assert (await call(seeded, OWNER_ID, "DELETE", path)).status_code == 204
    assert seeded.scalar("select count(*) from public.weight_log") == 0


@pytest.mark.parametrize(
    ("method", "body"), [("PATCH", {"notes": "x"}), ("DELETE", None)]
)
async def test_a_malformed_entry_id_is_invalid_input_not_a_server_error(
    seeded: RealDb, method: str, body: Any
) -> None:
    res = await call(seeded, OWNER_ID, method, "/api/v1/weight/entries/nope", body)
    assert res.status_code == 422
    assert res.json()["code"] == "invalid_input"


async def test_a_replayed_weigh_in_answers_with_the_entry_200(seeded: RealDb) -> None:
    body = {"weight": 80, "unit": "kg", "logged_at": AT}
    first = await call(seeded, OWNER_ID, "POST", "/api/v1/weight/entries", body)
    again = await call(seeded, OWNER_ID, "POST", "/api/v1/weight/entries", body)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json() == first.json()
    assert first.json()["weight_g"] == 80000


async def test_weigh_ins_are_listed_a_page_at_a_time(seeded: RealDb) -> None:
    for day in ("28", "29", "30"):
        await call(
            seeded, OWNER_ID, "POST", "/api/v1/weight/entries",
            {"weight": 80, "unit": "kg", "logged_at": f"2026-11-{day}T08:00:00.000Z"},
        )  # fmt: skip
    path = "/api/v1/weight/entries?from=2026-11-28&to=2026-11-30&limit=2"
    first = (await call(seeded, OWNER_ID, "GET", path)).json()
    assert [e["logged_at"][:10] for e in first["entries"]] == [
        "2026-11-28",
        "2026-11-29",
    ]
    rest = await call(seeded, OWNER_ID, "GET", f"{path}&cursor={first['next_cursor']}")
    assert [e["logged_at"][:10] for e in rest.json()["entries"]] == ["2026-11-30"]
    assert rest.json()["next_cursor"] is None
    bad = await call(seeded, OWNER_ID, "GET", "/api/v1/weight/entries?cursor=%21")
    assert bad.status_code == 422


async def test_a_page_of_exactly_the_limit_has_no_next_page(seeded: RealDb) -> None:
    """C269: TS answered no cursor when a range held exactly ``limit`` weigh-ins."""
    for day in ("28", "29", "30"):
        await call(
            seeded, OWNER_ID, "POST", "/api/v1/weight/entries",
            {"weight": 80, "unit": "kg", "logged_at": f"2026-11-{day}T08:00:00.000Z"},
        )  # fmt: skip
    path = "/api/v1/weight/entries?from=2026-11-28&to=2026-11-30&limit=3"
    page = (await call(seeded, OWNER_ID, "GET", path)).json()
    assert len(page["entries"]) == 3
    assert page["next_cursor"] is None


# ---- values TypeScript reads as JavaScript, which Postgres or zod refuse


@pytest.mark.parametrize(
    "body",
    [
        '{"weight": Infinity, "unit": "kg"}',
        '{"weight": "Infinity", "unit": "kg"}',
        '{"weight": 1e308, "unit": "kg"}',
        '{"weight": 80, "unit": "kg", "notes": "a\\u0000b"}',
    ],
)
async def test_a_weight_or_text_postgres_cannot_hold_is_invalid_input_not_a_500(
    seeded: RealDb, body: str
) -> None:
    res = await call_raw(seeded, OWNER_ID, "POST", "/api/v1/weight/entries", body)
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "invalid_input"


async def test_a_weigh_in_with_no_time_is_stamped_now_to_the_millisecond(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """d3bb0311's ``insertWeight`` stamped ``clockNow().toISOString()``: the instant
    of the call, not a day or a minute off it."""
    now = "2026-11-30T07:30:12.345Z"
    monkeypatch.setenv(PARITY_NOW_ENV, now)
    res = await call(
        seeded, OWNER_ID, "POST", "/api/v1/weight/entries", {"weight": 80, "unit": "kg"}
    )
    assert res.status_code == 201
    assert datetime.fromisoformat(res.json()["logged_at"]) == datetime(
        2026, 11, 30, 7, 30, 12, 345000, tzinfo=UTC
    )
    stored = seeded.scalar(
        "select to_char(logged_at at time zone 'UTC', "
        '\'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"\') from public.weight_log where user_id = %s',
        (OWNER_ID,),
    )
    assert stored == now
