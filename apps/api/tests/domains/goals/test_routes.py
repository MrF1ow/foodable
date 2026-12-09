"""``/api/v1/goals``: the signed-in person's standing goals."""

from typing import Any

from foodable_api.core.auth.site_sessions import create_session
from tests.core.conftest import MEMBER_ID, OWNER_ID, RealDb, auth_app, served

PATH = "/api/v1/goals/daily-goals/me"


async def call(
    real: RealDb, user_id: str, method: str, path: str, body: Any = None
) -> Any:
    token = await create_session(user_id, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(method, path, json=body)


async def test_no_goals_until_set_then_only_what_was_sent(seeded: RealDb) -> None:
    empty = await call(seeded, OWNER_ID, "GET", PATH)
    assert empty.status_code == 200
    assert empty.json()["goals"] is None
    res = await call(
        seeded, OWNER_ID, "PATCH", PATH,
        {"daily_calories": 2100.6, "daily_sugar_g": 0, "goal_name": "  Cut  "},
    )  # fmt: skip
    assert res.status_code == 200, res.text
    goals = res.json()["goals"]
    # Calories are whole; a 0 sugar limit is a real limit; the name is trimmed.
    assert (goals["daily_calories"], goals["daily_sugar_g"], goals["goal_name"]) == (
        2101, 0, "Cut")  # fmt: skip
    assert goals["daily_protein_g"] is None
    assert goals["goals_set_on"] is not None
    assert res.json()["for_date"]["daily_calories"] == 2101
    cleared = await call(seeded, OWNER_ID, "PATCH", PATH, {"daily_sugar_g": None})
    assert cleared.json()["goals"]["daily_sugar_g"] is None
    assert cleared.json()["goals"]["daily_calories"] == 2101


async def test_each_person_has_their_own_goals(seeded: RealDb) -> None:
    await call(seeded, OWNER_ID, "PATCH", PATH, {"daily_calories": 2500})
    mine = await call(seeded, MEMBER_ID, "GET", PATH)
    assert mine.json()["goals"] is None
    assert seeded.scalar("select count(*) from public.nutrition_goals") == 1


async def test_a_goal_out_of_range_is_invalid_input(seeded: RealDb) -> None:
    res = await call(seeded, OWNER_ID, "PATCH", PATH, {"daily_calories": 20001})
    assert (res.status_code, res.json()["code"]) == (422, "invalid_input")
    long = await call(seeded, OWNER_ID, "PATCH", PATH, {"goal_name": "x" * 41})
    assert long.status_code == 422


async def test_probe_huge_water(seeded: RealDb) -> None:
    """Water is capped where its integer column ends (the web's MAX_WATER_ML)."""
    res = await call(seeded, OWNER_ID, "PATCH", PATH, {"daily_water_ml": 1e12})
    assert (res.status_code, res.json()["code"]) == (422, "invalid_input"), res.text
    top = await call(seeded, OWNER_ID, "PATCH", PATH, {"daily_water_ml": 2147483647})
    assert top.status_code == 200, top.text


async def test_probe_tiny_weight(seeded: RealDb) -> None:
    """A target weight outside the plausible body-weight range (20-500 kg, what
    set_nutrition_goals allows) is refused, never left to the column's check."""
    await call(seeded, OWNER_ID, "PATCH", PATH, {"daily_calories": 2000})
    for grams in (0.001, 19_999, 500_001, 1e12):
        res = await call(seeded, OWNER_ID, "PATCH", PATH, {"target_weight_g": grams})
        assert (res.status_code, res.json()["code"]) == (422, "invalid_input"), (
            grams,
            res.text,
        )
    ok = await call(
        seeded, OWNER_ID, "PATCH", PATH,
        {"daily_calories": 2000, "target_weight_g": 72_500},
    )  # fmt: skip
    assert ok.json()["goals"]["target_weight_g"] == 72_500, ok.text


async def test_probe_clear_every_target(seeded: RealDb) -> None:
    """The web's rule: a goals row with no active target left is refused."""
    await call(seeded, OWNER_ID, "PATCH", PATH, {"daily_calories": 2000})
    res = await call(seeded, OWNER_ID, "PATCH", PATH, {"daily_calories": None})
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "invalid_input"
    assert "Set at least one daily target." in res.text
    kept = await call(seeded, OWNER_ID, "GET", PATH)
    assert kept.json()["goals"]["daily_calories"] == 2000
    # A floor of 0 is no target; a ceiling of 0 (a sugar limit) is one.
    zero = await call(seeded, OWNER_ID, "PATCH", PATH, {"daily_calories": 0})
    assert zero.status_code == 422, zero.text
    limit = await call(
        seeded, OWNER_ID, "PATCH", PATH, {"daily_calories": None, "daily_sugar_g": 0}
    )
    assert limit.status_code == 200, limit.text
    # A first save with no target at all is refused too; a name alone is not one.
    first = await call(seeded, MEMBER_ID, "PATCH", PATH, {"goal_name": "Cut"})
    assert first.status_code == 422, first.text
    assert (
        seeded.scalar(
            "select count(*) from public.nutrition_goals where user_id = %s",
            (MEMBER_ID,),
        )
        == 0
    )


async def test_probe_set_on_unchanged(seeded: RealDb) -> None:
    """goals_set_on moves only when a target changes, after the store's rounding."""
    await call(seeded, OWNER_ID, "PATCH", PATH, {"daily_calories": 2000})
    seeded.execute("update public.nutrition_goals set goals_set_on = '2020-01-01'")
    for same in ({"daily_calories": 2000}, {"daily_calories": 2000.4},
                 {"daily_protein_g": None}, {"goal_name": "Cut"}):  # fmt: skip
        res = await call(seeded, OWNER_ID, "PATCH", PATH, same)
        assert res.json()["goals"]["goals_set_on"] == "2020-01-01", (same, res.text)
    moved = await call(seeded, OWNER_ID, "PATCH", PATH, {"daily_calories": 2001})
    assert moved.json()["goals"]["goals_set_on"] != "2020-01-01"


async def test_a_nul_in_the_goal_name_or_note_is_invalid_input(
    seeded: RealDb,
) -> None:
    """Postgres text cannot hold a NUL: the route refuses it as it refuses one in a
    meal's text, never a 500, and writes nothing."""
    await call(seeded, OWNER_ID, "PATCH", PATH, {"daily_calories": 2000})
    for body in ({"goal_name": "a\u0000b"}, {"goal_note": "a\u0000b"}):
        res = await call(seeded, OWNER_ID, "PATCH", PATH, body)
        assert (res.status_code, res.json()["code"]) == (422, "invalid_input"), body
    assert seeded.rows("select goal_name, goal_note from public.nutrition_goals") == [
        (None, None)
    ]


DAYS = f"{PATH}/days"


def _override(real: RealDb, user_id: str, date: str, kcal: int) -> None:
    real.execute(
        "insert into public.nutrition_goal_days "
        "(id, household_id, user_id, date, daily_calories) "
        "select gen_random_uuid(), household_id, %s, %s::date, %s "
        "from public.household_members "
        "where user_id = %s",
        (user_id, date, kcal, user_id),
    )


async def test_days_lists_the_persons_own_overrides_oldest_first(
    seeded: RealDb,
) -> None:
    _override(seeded, OWNER_ID, "2026-12-09", 1900)
    _override(seeded, OWNER_ID, "2026-12-08", 1800)
    _override(seeded, MEMBER_ID, "2026-12-08", 1700)
    res = await call(seeded, OWNER_ID, "GET", DAYS)
    assert res.status_code == 200, res.text
    days = res.json()
    assert [(d["date"], d["daily_calories"]) for d in days] == [
        ("2026-12-08", 1800),
        ("2026-12-09", 1900),
    ]
    assert days[0]["daily_protein_g"] is None


async def test_clearing_a_day_removes_only_the_callers_override(
    seeded: RealDb,
) -> None:
    _override(seeded, OWNER_ID, "2026-12-08", 1800)
    _override(seeded, MEMBER_ID, "2026-12-08", 1700)
    res = await call(seeded, OWNER_ID, "DELETE", f"{DAYS}/2026-12-08")
    assert res.status_code == 204, res.text
    assert (await call(seeded, OWNER_ID, "GET", DAYS)).json() == []
    assert len((await call(seeded, MEMBER_ID, "GET", DAYS)).json()) == 1
    bad = await call(seeded, OWNER_ID, "DELETE", f"{DAYS}/2026-13-40")
    assert (bad.status_code, bad.json()["code"]) == (422, "invalid_input")


async def test_clear_all_drops_every_target_and_day_but_keeps_others(
    seeded: RealDb,
) -> None:
    await call(
        seeded, OWNER_ID, "PATCH", PATH, {"daily_calories": 2100, "goal_name": "Cut"}
    )
    await call(seeded, MEMBER_ID, "PATCH", PATH, {"daily_calories": 1900})
    _override(seeded, OWNER_ID, "2026-12-08", 1800)
    res = await call(seeded, OWNER_ID, "DELETE", PATH)
    assert res.status_code == 204, res.text
    goals = (await call(seeded, OWNER_ID, "GET", PATH)).json()["goals"]
    assert goals is not None
    assert all(value is None for value in goals.values())
    assert (await call(seeded, OWNER_ID, "GET", DAYS)).json() == []
    theirs = (await call(seeded, MEMBER_ID, "GET", PATH)).json()["goals"]
    assert theirs["daily_calories"] == 1900
