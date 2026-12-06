"""``/api/v1/water``: the signed-in person's water."""

from typing import Any

import pytest

from foodable_api.core.actor import UserActor
from foodable_api.core.auth.site_sessions import create_session
from tests.core.conftest import (
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    seed_household,
    served,
)

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
AT = "2026-11-30T08:15:00.000Z"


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


# ---- /api/v1/water


async def test_a_logged_entry_is_listed_on_its_day_with_the_total(
    seeded: RealDb,
) -> None:
    created = await call(
        seeded, OWNER_ID, "POST", "/api/v1/water/entries",
        {"amount_ml": 250, "logged_at": AT, "notes": "tea"},
    )  # fmt: skip
    assert created.status_code == 201
    entry = created.json()
    assert (entry["amount_ml"], entry["notes"]) == (250, "tea")
    listed = await call(
        seeded, OWNER_ID, "GET", "/api/v1/water/entries?date=2026-11-30"
    )
    assert listed.status_code == 200
    day = listed.json()
    assert (day["start"], day["end"], day["total_ml"]) == (
        "2026-11-30",
        "2026-11-30",
        250,
    )
    assert [e["id"] for e in day["entries"]] == [entry["id"]]


async def test_the_same_write_twice_is_one_entry_written_201_then_found_200(
    seeded: RealDb,
) -> None:
    """A write answers with the entry (I8); the status says whether it was written
    now (201) or an idempotent replay found it (200)."""
    body = {"amount_ml": 300, "logged_at": AT}
    first = await call(seeded, OWNER_ID, "POST", "/api/v1/water/entries", body)
    again = await call(seeded, OWNER_ID, "POST", "/api/v1/water/entries", body)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json() == first.json()
    assert set(first.json()) == {
        "id", "user_id", "amount_ml", "logged_at", "notes", "created_at",
        "idempotency_key",
    }  # fmt: skip
    assert seeded.scalar("select count(*) from public.water_log") == 1


async def test_an_entry_is_deleted_once_and_then_is_not_found(seeded: RealDb) -> None:
    created = await call(
        seeded, OWNER_ID, "POST", "/api/v1/water/entries", {"amount_ml": 200}
    )
    entry_id = created.json()["id"]
    path = f"/api/v1/water/entries/{entry_id}"
    assert (await call(seeded, OWNER_ID, "DELETE", path)).status_code == 204
    gone = await call(seeded, OWNER_ID, "DELETE", path)
    assert gone.status_code == 404
    assert gone.json()["detail"] == f"No water entry found with id {entry_id}."


async def test_a_person_cannot_delete_someone_else_s_entry(seeded: RealDb) -> None:
    created = await call(
        seeded, OWNER_ID, "POST", "/api/v1/water/entries", {"amount_ml": 200}
    )
    entry_id = created.json()["id"]
    res = await call(seeded, MEMBER_ID, "DELETE", f"/api/v1/water/entries/{entry_id}")
    assert res.status_code == 404
    assert seeded.scalar("select count(*) from public.water_log") == 1


async def test_someone_with_no_household_has_no_water(seeded: RealDb) -> None:
    res = await call(seeded, LONER_ID, "GET", "/api/v1/water/entries")
    assert res.status_code == 403
    assert res.json()["code"] == "no_household"


async def test_a_bad_amount_is_refused(seeded: RealDb) -> None:
    res = await call(
        seeded, OWNER_ID, "POST", "/api/v1/water/entries", {"amount_ml": 0}
    )
    assert res.status_code == 422


async def test_a_malformed_entry_id_is_invalid_input_not_a_server_error(
    seeded: RealDb,
) -> None:
    res = await call(seeded, OWNER_ID, "DELETE", "/api/v1/water/entries/not-a-uuid")
    assert res.status_code == 422
    assert res.json()["code"] == "invalid_input"


async def test_a_range_is_listed_a_page_at_a_time_with_the_whole_range_s_total(
    seeded: RealDb,
) -> None:
    for at, ml in (
        ("2026-11-28T08:00:00.000Z", 100),
        ("2026-11-29T08:00:00.000Z", 200),
        ("2026-11-29T08:00:00.000Z", 300),
        ("2026-11-30T08:00:00.000Z", 400),
    ):
        await call(
            seeded, OWNER_ID, "POST", "/api/v1/water/entries",
            {"amount_ml": ml, "logged_at": at},
        )  # fmt: skip
    path = "/api/v1/water/entries?from=2026-11-28&to=2026-11-30&limit=3"
    first = (await call(seeded, OWNER_ID, "GET", path)).json()
    assert [e["amount_ml"] for e in first["entries"]][:1] == [100]
    assert len(first["entries"]) == 3
    assert first["total_ml"] == 1000
    assert first["next_cursor"]
    rest = await call(seeded, OWNER_ID, "GET", f"{path}&cursor={first['next_cursor']}")
    page = rest.json()
    assert [e["amount_ml"] for e in page["entries"]] == [400]
    assert (page["total_ml"], page["next_cursor"]) == (1000, None)
    seen = [e["id"] for e in first["entries"] + page["entries"]]
    assert len(set(seen)) == 4
    whole = await call(
        seeded, OWNER_ID, "GET", "/api/v1/water/entries?from=2026-11-28&to=2026-11-30"
    )
    assert len(whole.json()["entries"]) == 4
    assert whole.json()["next_cursor"] is None


async def test_a_page_of_exactly_the_limit_has_no_next_page(seeded: RealDb) -> None:
    """C269: TS answered no cursor when a range held exactly ``limit`` drinks."""
    for at, ml in (
        ("2026-11-28T08:00:00.000Z", 100),
        ("2026-11-29T08:00:00.000Z", 200),
        ("2026-11-30T08:00:00.000Z", 400),
    ):
        await call(
            seeded, OWNER_ID, "POST", "/api/v1/water/entries",
            {"amount_ml": ml, "logged_at": at},
        )  # fmt: skip
    path = "/api/v1/water/entries?from=2026-11-28&to=2026-11-30&limit=3"
    page = (await call(seeded, OWNER_ID, "GET", path)).json()
    assert [e["amount_ml"] for e in page["entries"]] == [100, 200, 400]
    assert (page["total_ml"], page["next_cursor"]) == (700, None)


@pytest.mark.parametrize("query", ["limit=0", "limit=501", "cursor=nope"])
async def test_a_bad_page_is_invalid_input(seeded: RealDb, query: str) -> None:
    res = await call(seeded, OWNER_ID, "GET", f"/api/v1/water/entries?{query}")
    assert res.status_code == 422
    assert res.json()["code"] == "invalid_input"


# ---- values TypeScript reads as JavaScript, which Postgres or zod refuse


@pytest.mark.parametrize(
    "body",
    [
        '{"amount_ml": 3000000000}',
        '{"amount_ml": Infinity}',
        '{"amount_ml": "Infinity"}',
        '{"amount_ml": "1_000"}',
        '{"amount_ml": 100, "notes": "a\\u0000b"}',
    ],
)
async def test_an_amount_or_text_postgres_cannot_hold_is_invalid_input_not_a_500(
    seeded: RealDb, body: str
) -> None:
    res = await call_raw(seeded, OWNER_ID, "POST", "/api/v1/water/entries", body)
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "invalid_input"


async def test_an_amount_is_read_as_javascript_s_number_and_a_lone_surrogate_as_u_fffd(
    seeded: RealDb,
) -> None:
    # z.coerce.number(): "1e3" is 1000. Bun.sql writes a lone surrogate as U+FFFD.
    res = await call_raw(
        seeded,
        OWNER_ID,
        "POST",
        "/api/v1/water/entries",
        '{"amount_ml": "1e3", "notes": "a\\ud800b", "logged_at": "' + AT + '"}',
    )
    assert res.status_code == 201, res.text
    assert (res.json()["amount_ml"], res.json()["notes"]) == (1000, "a\ufffdb")


async def test_a_day_out_of_the_calendar_s_range_is_invalid_input(
    seeded: RealDb,
) -> None:
    """A day Postgres cannot place (past year 9999, or one ``Date.UTC`` rolls far
    out) is the caller's input: 422, never a 500 (as /nutrition/meals answers)."""
    days = ["99999-01-01", "10000-01-01", "275760-09-13", "1e5-01-01",
            "-271821-04-20", "-271822-01-01"]  # fmt: skip
    for day in days:
        for query in (f"date={day}", f"from={day}&to=2026-11-30",
                      f"from=2026-11-30&to={day}"):  # fmt: skip
            res = await call(seeded, OWNER_ID, "GET", f"/api/v1/water/entries?{query}")
            assert (res.status_code, res.json()["code"]) == (
                422, "invalid_input"), (query, res.text)  # fmt: skip
