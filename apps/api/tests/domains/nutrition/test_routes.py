"""``/api/v1/nutrition``: the signed-in person's meals and day totals."""

from pathlib import Path
from typing import Any

import pytest

from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.clock import PARITY_NOW_ENV
from tests.core.conftest import (
    LONER_ID,
    MEMBER_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    served,
)
from tests.domains.nutrition.conftest import EGGS, MYSTERY, ts
from tests.domains.nutrition.test_service import archive_of, seed_history

AT = "2026-11-30T12:00:00.000Z"


async def call(
    real: RealDb, user_id: str, method: str, path: str, body: Any = None
) -> Any:
    token = await create_session(user_id, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(method, path, json=body)


async def _create(real: RealDb, user_id: str = OWNER_ID, **body: Any) -> Any:
    return await call(
        real, user_id, "POST", "/api/v1/nutrition/meals",
        {"meal_type": "lunch", "description": "Soup", "calories": 300.4,
         "protein_g": 12, "logged_at": AT, **body},
    )  # fmt: skip


async def test_a_logged_meal_is_listed_on_its_day_and_read_by_id(
    seeded: RealDb,
) -> None:
    created = await _create(seeded)
    assert created.status_code == 201, created.text
    meal = created.json()["meal"]
    assert (meal["description"], meal["calories"], meal["protein_g"]) == (
        "Soup", 300, 12)  # fmt: skip
    assert meal["fiber_g"] is None
    listed = await call(
        seeded, OWNER_ID, "GET", "/api/v1/nutrition/meals?date=2026-11-30"
    )
    assert listed.status_code == 200
    assert [m["id"] for m in listed.json()["meals"]] == [meal["id"]]
    one = await call(seeded, OWNER_ID, "GET", f"/api/v1/nutrition/meals/{meal['id']}")
    assert one.json() == meal


async def test_the_same_meal_twice_is_written_201_then_found_200(
    seeded: RealDb,
) -> None:
    first = await _create(seeded, idempotency_key="k-1")
    again = await _create(seeded, idempotency_key="k-1")
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["deduplicated"] is True
    assert again.json()["meal"]["id"] == first.json()["meal"]["id"]


async def test_a_meal_from_foods_takes_its_totals_from_the_items(
    seeded: RealDb,
) -> None:
    created = await _create(
        seeded,
        description="Eggs and stew",
        items=[
            {"food_id": EGGS, "amount": 2, "unit": "each"},
            {"food_id": MYSTERY, "amount": 1, "unit": "each"},
        ],
    )
    assert created.status_code == 201, created.text
    body = created.json()
    meal = body["meal"]
    # 2 eggs of 50 g at 143 kcal per 100 g; the stew adds nothing it does not know.
    assert meal["calories"] == 143
    assert [i["label"] for i in meal["items"]] == ["Eggs", "Mystery stew"]
    assert meal["items"][1]["calories"] is None
    assert any("ignored" in w for w in body["warnings"])
    assert any("Mystery stew" in w for w in body["warnings"])


async def test_an_edit_changes_only_what_is_sent(seeded: RealDb) -> None:
    meal = (await _create(seeded, notes="hot")).json()["meal"]
    res = await call(
        seeded, OWNER_ID, "PATCH", f"/api/v1/nutrition/meals/{meal['id']}",
        {"description": "Tomato soup", "fiber_g": 3},
    )  # fmt: skip
    assert res.status_code == 200, res.text
    edited = res.json()["meal"]
    assert (edited["description"], edited["fiber_g"], edited["notes"]) == (
        "Tomato soup", 3, "hot")  # fmt: skip
    assert edited["calories"] == meal["calories"]


async def test_a_deleted_meal_is_gone_and_a_second_delete_is_404(
    seeded: RealDb,
) -> None:
    meal = (await _create(seeded)).json()["meal"]
    path = f"/api/v1/nutrition/meals/{meal['id']}"
    assert (await call(seeded, OWNER_ID, "DELETE", path)).status_code == 204
    assert (await call(seeded, OWNER_ID, "DELETE", path)).status_code == 404
    assert (await call(seeded, OWNER_ID, "GET", path)).status_code == 404


async def test_no_one_else_reads_edits_or_deletes_a_person_s_meal(
    seeded: RealDb,
) -> None:
    meal = (await _create(seeded)).json()["meal"]
    path = f"/api/v1/nutrition/meals/{meal['id']}"
    for other in (MEMBER_ID, OTHER_OWNER_ID):
        assert (await call(seeded, other, "GET", path)).status_code == 404
        edit = await call(seeded, other, "PATCH", path, {"description": "Mine"})
        assert edit.status_code == 404
        assert (await call(seeded, other, "DELETE", path)).status_code == 404
        day = await call(
            seeded, other, "GET", "/api/v1/nutrition/meals?date=2026-11-30"
        )
        assert day.json()["meals"] == []
    assert seeded.scalar("select description from public.meals") == "Soup"


async def test_someone_with_no_household_has_no_meals(seeded: RealDb) -> None:
    for method, path, body in (
        ("GET", "/api/v1/nutrition/meals", None),
        ("POST", "/api/v1/nutrition/meals", {"meal_type": "lunch", "description": "x"}),
        ("GET", "/api/v1/nutrition/day-totals", None),
        ("GET", "/api/v1/goals/daily-goals/me", None),
    ):
        res = await call(seeded, LONER_ID, method, path, body)
        assert res.status_code == 403, path
        assert res.json()["code"] == "no_household"
    assert seeded.scalar("select count(*) from public.meals") == 0


async def test_day_totals_leave_a_nutrient_no_meal_recorded_unknown(
    seeded: RealDb,
) -> None:
    await _create(seeded, fiber_g=None)
    await _create(seeded, description="Bread", calories=200, protein_g=7,
                  logged_at="2026-11-30T18:00:00.000Z", fiber_g=2)  # fmt: skip
    await _create(seeded, description="Tea", calories=2, protein_g=0,
                  logged_at="2026-11-29T18:00:00.000Z")  # fmt: skip
    res = await call(
        seeded, OWNER_ID, "GET",
        "/api/v1/nutrition/day-totals?from=2026-11-29&to=2026-11-30",
    )  # fmt: skip
    assert res.status_code == 200, res.text
    days = {d["date"]: d for d in res.json()["days"]}
    assert (days["2026-11-30"]["meal_count"], days["2026-11-30"]["calories"]) == (
        2, 500)  # fmt: skip
    assert days["2026-11-30"]["fiber_g"] == 2
    assert days["2026-11-29"]["fiber_g"] is None
    assert days["2026-11-29"]["protein_g"] == 0


async def test_a_bad_meal_or_id_is_invalid_input(seeded: RealDb) -> None:
    bad = await _create(seeded, calories=-5)
    assert bad.status_code == 422
    res = await call(seeded, OWNER_ID, "GET", "/api/v1/nutrition/meals/not-a-uuid")
    assert (res.status_code, res.json()["code"]) == (422, "invalid_input")


async def test_a_meal_whose_figures_overflow_their_columns_is_invalid_input(
    seeded: RealDb,
) -> None:
    """An amount the route accepts but the meal's columns cannot hold (calories
    is an integer) is refused as invalid input, never a 500, and writes nothing."""
    path = "/api/v1/nutrition/meals"
    items = [{"food_id": EGGS, "amount": 1e12, "unit": "g"}]
    res = await _create(seeded, items=items)
    assert (res.status_code, res.json()["code"]) == (422, "invalid_input"), res.text
    assert seeded.scalar("select count(*) from public.meals") == 0
    meal = (await _create(seeded)).json()["meal"]
    edit = await call(
        seeded, OWNER_ID, "PATCH", f"{path}/{meal['id']}", {"items": items}
    )
    assert (edit.status_code, edit.json()["code"]) == (422, "invalid_input"), edit.text
    kept = await call(seeded, OWNER_ID, "GET", f"{path}/{meal['id']}")
    assert kept.json()["calories"] == 300


async def test_an_item_amount_that_makes_a_total_infinite_is_invalid_input(
    seeded: RealDb,
) -> None:
    """An item amount so large a total overflows to infinity is refused as a
    finite overflow is, on POST and PATCH, never a 500, and writes nothing."""
    path = "/api/v1/nutrition/meals"
    items = [{"food_id": EGGS, "amount": 1e306, "unit": "kg"}]
    res = await _create(seeded, items=items)
    assert (res.status_code, res.json()["code"]) == (422, "invalid_input"), res.text
    assert res.json()["detail"] == "Failed to insert meal: integer out of range"
    assert seeded.scalar("select count(*) from public.meals") == 0
    meal = (await _create(seeded)).json()["meal"]
    edit = await call(
        seeded, OWNER_ID, "PATCH", f"{path}/{meal['id']}", {"items": items}
    )
    assert (edit.status_code, edit.json()["code"]) == (422, "invalid_input"), edit.text
    assert edit.json()["detail"] == "Failed to update meal: integer out of range"
    assert seeded.scalar("select count(*) from public.meal_items") == 0
    kept = await call(seeded, OWNER_ID, "GET", f"{path}/{meal['id']}")
    assert kept.json()["calories"] == 300


async def test_an_item_id_that_is_not_a_uuid_is_invalid_input(
    seeded: RealDb,
) -> None:
    """An item's food or recipe id that Postgres cannot read as a uuid is the
    caller's input: 422 on POST and PATCH, never a 500, and nothing written."""
    path = "/api/v1/nutrition/meals"
    meal = (await _create(seeded)).json()["meal"]
    bad_ids = ["a", "x" * 36, "zzzzzzzz-zzzz-4zzz-8zzz-zzzzzzzzzzzz"]
    for key in ("food_id", "recipe_id"):
        for bad in bad_ids:
            items = [{key: bad, "amount": 1}]
            res = await _create(seeded, items=items)
            assert (res.status_code, res.json()["code"]) == (
                422, "invalid_input"
            ), (key, bad, res.text)  # fmt: skip
            edit = await call(
                seeded, OWNER_ID, "PATCH", f"{path}/{meal['id']}", {"items": items}
            )
            assert (edit.status_code, edit.json()["code"]) == (
                422, "invalid_input"
            ), (key, bad, edit.text)  # fmt: skip
    assert seeded.scalar("select count(*) from public.meals") == 1
    assert seeded.scalar("select count(*) from public.meal_items") == 0


async def test_an_edit_may_not_null_the_description_or_meal_type(
    seeded: RealDb,
) -> None:
    """A meal always has a description and a meal type: null for either is refused
    (as TS's update_meal and web edit refuse it), never a 500 or a typeless meal.
    Null for a field that may be unknown (notes, a nutrient) still clears it."""
    meal = (await _create(seeded, notes="hot")).json()["meal"]
    path = f"/api/v1/nutrition/meals/{meal['id']}"
    for body in ({"description": None}, {"meal_type": None}):
        res = await call(seeded, OWNER_ID, "PATCH", path, body)
        assert (res.status_code, res.json()["code"]) == (422, "invalid_input"), body
    assert seeded.rows("select description, meal_type from public.meals") == [
        ("Soup", "lunch")
    ]
    cleared = await call(
        seeded, OWNER_ID, "PATCH", path,
        {"notes": None, "protein_g": None, "logged_at": None, "items": None},
    )  # fmt: skip
    assert cleared.status_code == 200, cleared.text
    edited = cleared.json()["meal"]
    assert (edited["notes"], edited["protein_g"], edited["meal_type"]) == (
        None, None, "lunch")  # fmt: skip
    assert edited["logged_at"] == meal["logged_at"]


async def test_text_whose_escapes_decode_to_a_nul_is_invalid_input(
    seeded: RealDb,
) -> None:
    """A literal ``\\u0000`` decodes to a NUL Postgres cannot store: refused as a
    NUL sent as is, never a 500, and nothing is written or changed."""
    for field in ("description", "notes"):
        for escape in ("\\u0000", "\\x00", "\\u{0}"):
            res = await _create(seeded, **{field: f"a{escape}b"})
            assert (res.status_code, res.json()["code"]) == (422, "invalid_input"), (
                field, escape, res.text)  # fmt: skip
    assert seeded.scalar("select count(*) from public.meals") == 0
    meal = (await _create(seeded)).json()["meal"]
    path = f"/api/v1/nutrition/meals/{meal['id']}"
    for body in ({"description": "a\\u0000b"}, {"notes": "a\\x00b"}):
        res = await call(seeded, OWNER_ID, "PATCH", path, body)
        assert (res.status_code, res.json()["code"]) == (422, "invalid_input"), body
    assert seeded.rows("select description, notes from public.meals") == [
        ("Soup", None)
    ]


async def test_an_edit_that_makes_a_meal_another_s_twin_is_a_conflict(
    seeded: RealDb,
) -> None:
    """Moving the second of two alike meals onto the first one's time gives it the
    first one's idempotency key: refused with TS's web text, and nothing changes."""
    first = (await _create(seeded)).json()["meal"]
    second = (await _create(seeded, logged_at="2026-11-30T13:00:00.000Z")).json()
    second = second["meal"]
    assert first["id"] != second["id"]
    res = await call(
        seeded, OWNER_ID, "PATCH", f"/api/v1/nutrition/meals/{second['id']}",
        {"logged_at": AT, "fiber_g": 1},
    )  # fmt: skip
    assert (res.status_code, res.json()["code"]) == (409, "conflict"), res.text
    assert res.json()["detail"] == (
        "Failed to update meal: duplicate key value violates unique constraint "
        '"uniq_meals_user_idem"'
    )
    assert seeded.rows(
        "select (logged_at at time zone 'UTC')::text, fiber_g from public.meals "
        "order by logged_at"
    ) == [("2026-11-30 12:00:00", None), ("2026-11-30 13:00:00", None)]


async def test_a_day_out_of_the_calendar_s_range_is_invalid_input(
    seeded: RealDb,
) -> None:
    """A day Postgres cannot place (past year 9999, or one ``Date.UTC`` rolls far
    out) is the caller's input: 422 on every date of both lists, never a 500."""
    days = ["99999-01-01", "10000-01-01", "275760-09-13", "1e5-01-01",
            "-271821-04-20", "-271822-01-01"]  # fmt: skip
    for path in ("/api/v1/nutrition/meals", "/api/v1/nutrition/day-totals"):
        for day in days:
            for query in (f"date={day}", f"from={day}&to=2026-11-30",
                          f"from=2026-11-30&to={day}"):  # fmt: skip
                res = await call(seeded, OWNER_ID, "GET", f"{path}?{query}")
                assert (res.status_code, res.json()["code"]) == (
                    422, "invalid_input"), (path, query, res.text)  # fmt: skip


# ---- Settings > Export: ``POST /settings/export``'s twin


TS_SPEND = """
const limits = await import(src + "/rate-limit.ts");
const { setRateLimitStore, createPostgresRateLimitStore, checkRateLimit } = limits;
setRateLimitStore(createPostgresRateLimitStore());
const out = [];
for (let i = 0; i < input.times; i++) out.push(await checkRateLimit(input.userId));
return out.map((r) => [r.allowed, r.remaining, r.retryAfterSeconds ?? null]);
"""


async def test_an_export_link_the_api_issues_downloads_the_archive(
    seeded: RealDb,
) -> None:
    seed_history(seeded)
    res = await call(seeded, OWNER_ID, "POST", "/api/v1/nutrition/exports")
    assert res.status_code == 200, res.text
    made = res.json()
    path = made["download_path"]
    assert path.startswith("/exports/e1.")
    assert made["url"] == f"http://api.test{path}"
    assert made["counts"] == {
        "meals": 2, "water": 1, "weight": 1, "meal_items": 2, "goal_days": 2,
    }  # fmt: skip
    assert (made["goals"], made["profile"]) == (True, True)
    archive = archive_of(seeded, OWNER_ID)
    async with served(auth_app(seeded), seeded) as client:
        from_api = await client.get(path)
    assert (from_api.status_code, from_api.content) == (200, archive)


async def test_an_account_with_nothing_gets_no_link_and_no_archive(
    seeded: RealDb,
) -> None:
    """TS's page says "Nothing to export yet." for it; the answer carries no link."""
    res = await call(seeded, LONER_ID, "POST", "/api/v1/nutrition/exports")
    assert res.status_code == 200, res.text
    assert res.json()["download_path"] is None
    assert res.json()["url"] is None
    assert seeded.scalar("select count(*) from public.export_archives") == 0
    async with served(auth_app(seeded), seeded) as client:
        anonymous = await client.post("/api/v1/nutrition/exports")
    assert anonymous.status_code == 401


async def test_the_export_spends_the_person_s_rate_limit_as_typescript_does(
    seeded: RealDb, tmp_path: Path
) -> None:
    """One ``user:<id>`` bucket, 60 a minute, shared with TS: TS spends 59, the api's
    export takes the 60th, the next is refused by both, and makes no archive."""
    seed_history(seeded)
    spent = ts(seeded, tmp_path, TS_SPEND, times=59)
    assert [allowed for allowed, _, _ in spent] == [True] * 59
    allowed = await call(seeded, OWNER_ID, "POST", "/api/v1/nutrition/exports")
    assert allowed.status_code == 200
    seeded.execute("delete from public.export_archives")
    refused = await call(seeded, OWNER_ID, "POST", "/api/v1/nutrition/exports")
    assert refused.status_code == 429
    assert refused.json()["code"] == "rate_limited"
    assert 1 <= int(refused.headers["retry-after"]) <= 60
    assert seeded.scalar("select count(*) from public.export_archives") == 0
    ((ts_allowed, ts_remaining, ts_retry),) = ts(seeded, tmp_path, TS_SPEND, times=1)
    assert (ts_allowed, ts_remaining) == (False, 0)
    assert 1 <= ts_retry <= 60


# ---- Again, copy yesterday and the edit sheet (P18)
#
# The Today page's meal writes on ``/api/v1/nutrition`` (P18): Again, copy
# yesterday, the edit sheet, and a log-sheet meal whose description comes from its
# items. Each was a TS route over the stores; the web now only forwards the form.


# A Tuesday evening in New York, already Wednesday in UTC: the day boundary that a
# UTC "yesterday" would get wrong.
NOW = "2026-12-02T03:30:00.000Z"
NY = "America/New_York"


@pytest.fixture
def at_now(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, NOW)


def _in_new_york(real: RealDb, user_id: str = OWNER_ID) -> None:
    real.execute(
        "insert into public.profiles (user_id, timezone) values (%s, %s)",
        (user_id, NY),
    )


async def _meal(real: RealDb, **body: Any) -> dict[str, Any]:
    created = await call(
        real, OWNER_ID, "POST", "/api/v1/nutrition/meals",
        {"meal_type": "lunch", **body},
    )  # fmt: skip
    assert created.status_code == 201, created.text
    return created.json()["meal"]


async def test_a_log_sheet_meal_takes_its_description_from_its_items(
    seeded: RealDb,
) -> None:
    meal = await _meal(seeded, items=[{"food_id": EGGS, "amount": 2, "unit": "each"}])
    assert meal["description"] == "2 each Eggs"
    assert meal["calories"] == 143


async def test_a_meal_with_neither_items_nor_a_description_is_invalid_input(
    seeded: RealDb,
) -> None:
    res = await call(
        seeded, OWNER_ID, "POST", "/api/v1/nutrition/meals", {"meal_type": "lunch"}
    )
    assert res.status_code == 422


async def test_again_relogs_a_food_meal_now_from_today_s_catalog_figures(
    seeded: RealDb, at_now: None
) -> None:
    meal = await _meal(
        seeded,
        items=[{"food_id": EGGS, "amount": 2, "unit": "each"}],
        logged_at="2026-11-30T12:00:00.000Z",
    )
    seeded.execute("update public.foods set calories = 200 where id = %s", (EGGS,))
    res = await call(
        seeded, OWNER_ID, "POST", f"/api/v1/nutrition/meals/{meal['id']}/again", {}
    )
    assert res.status_code == 201, res.text
    again = res.json()["meal"]
    assert again["id"] != meal["id"]
    assert (again["description"], again["calories"]) == ("2 each Eggs", 200)
    assert again["logged_at"].startswith("2026-12-02T03:30:00")
    assert [i["food_id"] for i in again["items"]] == [EGGS]


async def test_again_keeps_an_archived_food_s_logged_figures(
    seeded: RealDb, at_now: None
) -> None:
    meal = await _meal(
        seeded,
        items=[{"food_id": EGGS, "amount": 2, "unit": "each"}],
        logged_at="2026-11-30T12:00:00.000Z",
    )
    seeded.execute(
        "update public.foods set calories = 200, archived_at = now() where id = %s",
        (EGGS,),
    )
    res = await call(
        seeded, OWNER_ID, "POST", f"/api/v1/nutrition/meals/{meal['id']}/again", {}
    )
    assert res.status_code == 201, res.text
    assert res.json()["meal"]["calories"] == 143


async def test_a_second_tap_on_one_again_form_logs_nothing_more(
    seeded: RealDb, at_now: None
) -> None:
    meal = await _meal(seeded, description="Soup", calories=300)
    path = f"/api/v1/nutrition/meals/{meal['id']}/again"
    first = await call(seeded, OWNER_ID, "POST", path, {"submit_key": "k1"})
    second = await call(seeded, OWNER_ID, "POST", path, {"submit_key": "k1"})
    assert (first.status_code, second.status_code) == (201, 200)
    assert second.json()["meal"]["id"] == first.json()["meal"]["id"]
    assert first.json()["meal"]["calories"] == 300


async def test_again_on_a_past_day_logs_on_that_day(
    seeded: RealDb, at_now: None
) -> None:
    _in_new_york(seeded)
    meal = await _meal(seeded, description="Soup", calories=300)
    res = await call(
        seeded, OWNER_ID, "POST", f"/api/v1/nutrition/meals/{meal['id']}/again",
        {"date": "2026-11-28"},
    )  # fmt: skip
    assert res.status_code == 201, res.text
    # Noon-less: a bare day resolves to that local day in New York.
    assert res.json()["meal"]["logged_at"].startswith("2026-11-28")


async def test_no_one_logs_another_person_s_meal_again(
    seeded: RealDb, at_now: None
) -> None:
    meal = await _meal(seeded, description="Soup", calories=300)
    path = f"/api/v1/nutrition/meals/{meal['id']}/again"
    assert (await call(seeded, MEMBER_ID, "POST", path, {})).status_code == 404
    bad = "/api/v1/nutrition/meals/not-a-uuid/again"
    assert (await call(seeded, OWNER_ID, "POST", bad, {})).status_code == 404


async def test_copy_yesterday_merges_the_slot_of_the_local_yesterday(
    seeded: RealDb, at_now: None
) -> None:
    _in_new_york(seeded)
    # Monday evening in New York (Tuesday in UTC): yesterday to a Tuesday-evening
    # viewer in New York, though not to UTC's Wednesday.
    await _meal(
        seeded, description="Soup", calories=300,
        logged_at="2026-12-01T01:00:00.000Z",
    )  # fmt: skip
    await _meal(
        seeded, description="Bread", calories=100,
        logged_at="2026-12-01T02:00:00.000Z",
    )  # fmt: skip
    res = await call(
        seeded, OWNER_ID, "POST", "/api/v1/nutrition/meals/copy-yesterday",
        {"slot": "lunch"},
    )  # fmt: skip
    assert res.status_code == 201, res.text
    copied = res.json()["meal"]
    assert (copied["description"], copied["calories"]) == ("Soup + Bread", 400)
    assert copied["meal_type"] == "lunch"
    again = await call(
        seeded, OWNER_ID, "POST", "/api/v1/nutrition/meals/copy-yesterday",
        {"slot": "lunch"},
    )  # fmt: skip
    assert again.status_code == 200
    assert again.json()["meal"]["id"] == copied["id"]


async def test_copy_yesterday_with_nothing_in_the_slot_is_not_found(
    seeded: RealDb, at_now: None
) -> None:
    res = await call(
        seeded, OWNER_ID, "POST", "/api/v1/nutrition/meals/copy-yesterday",
        {"slot": "dinner"},
    )  # fmt: skip
    assert res.status_code == 404


async def test_the_edit_sheet_recomputes_an_item_whose_amount_changed(
    seeded: RealDb, at_now: None
) -> None:
    meal = await _meal(seeded, items=[{"food_id": EGGS, "amount": 2, "unit": "each"}])
    item = meal["items"][0]["id"]
    res = await call(
        seeded, OWNER_ID, "POST", f"/api/v1/nutrition/meals/{meal['id']}/sheet-edit",
        {"meal_type": "dinner", "date": "2026-12-01", "logged_time": "03:30",
         "item_amounts": {item: 3}},
    )  # fmt: skip
    assert res.status_code == 200, res.text
    edited = res.json()["meal"]
    assert (edited["meal_type"], edited["calories"]) == ("dinner", 215)
    assert edited["description"] == "3 each Eggs"


async def test_the_edit_sheet_scales_a_quick_meal_by_its_servings(
    seeded: RealDb, at_now: None
) -> None:
    meal = await _meal(seeded, description="Soup", calories=300, protein_g=10)
    path = f"/api/v1/nutrition/meals/{meal['id']}/sheet-edit"
    body = {"meal_type": "lunch", "date": "2026-12-01", "logged_time": "03:30"}
    res = await call(seeded, OWNER_ID, "POST", path, {**body, "servings": 2})
    assert res.status_code == 200, res.text
    edited = res.json()["meal"]
    assert (edited["calories"], edited["protein_g"], edited["servings"]) == (600, 20, 2)
    # A second save at 2 does not double again.
    res = await call(seeded, OWNER_ID, "POST", path, {**body, "servings": 2})
    assert res.json()["meal"]["calories"] == 600


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"meal_type": "brunch"}, "Choose a meal type."),
        ({"logged_time": "25:00"}, "Enter a valid time."),
        ({"servings": 0}, "Enter servings greater than zero."),
    ],
)
async def test_the_edit_sheet_refuses_in_the_words_the_sheet_shows(
    seeded: RealDb, at_now: None, change: dict[str, Any], message: str
) -> None:
    meal = await _meal(seeded, description="Soup", calories=300)
    res = await call(
        seeded, OWNER_ID, "POST", f"/api/v1/nutrition/meals/{meal['id']}/sheet-edit",
        {"meal_type": "lunch", "date": "2026-12-01", "logged_time": "03:30", **change},
    )  # fmt: skip
    assert res.status_code == 422
    assert res.json()["detail"] == message


async def test_an_item_amount_of_zero_is_refused(seeded: RealDb, at_now: None) -> None:
    meal = await _meal(seeded, items=[{"food_id": EGGS, "amount": 2, "unit": "each"}])
    item = meal["items"][0]["id"]
    res = await call(
        seeded, OWNER_ID, "POST", f"/api/v1/nutrition/meals/{meal['id']}/sheet-edit",
        {"meal_type": "lunch", "date": "2026-12-01", "logged_time": "03:30",
         "item_amounts": {item: 0}},
    )  # fmt: skip
    assert res.status_code == 422
    assert res.json()["detail"] == "Enter an amount greater than zero."


async def test_copy_yesterday_copies_only_the_slot_asked_for(
    seeded: RealDb, at_now: None
) -> None:
    await _meal(
        seeded, meal_type="breakfast", description="Oats", calories=200,
        logged_at="2026-12-01T12:00:00.000Z",
    )  # fmt: skip
    await _meal(
        seeded, description="Soup", calories=300,
        logged_at="2026-12-01T13:00:00.000Z",
    )  # fmt: skip
    res = await call(
        seeded, OWNER_ID, "POST", "/api/v1/nutrition/meals/copy-yesterday",
        {"slot": "lunch"},
    )  # fmt: skip
    assert res.status_code == 201, res.text
    copied = res.json()["meal"]
    assert (copied["description"], copied["calories"]) == ("Soup", 300)


async def test_again_keeps_the_meal_s_notes(seeded: RealDb, at_now: None) -> None:
    earlier = "2026-11-30T12:00:00.000Z"
    quick = await _meal(
        seeded, description="Soup", calories=300, notes="no salt", logged_at=earlier
    )
    eggs = await _meal(
        seeded,
        items=[{"food_id": EGGS, "amount": 2, "unit": "each"}],
        notes="soft boiled",
        logged_at=earlier,
    )
    for meal, notes in ((quick, "no salt"), (eggs, "soft boiled")):
        res = await call(
            seeded, OWNER_ID, "POST", f"/api/v1/nutrition/meals/{meal['id']}/again",
            {},
        )  # fmt: skip
        assert res.status_code == 201, res.text
        assert res.json()["meal"]["notes"] == notes


async def test_a_sheet_saved_as_it_opened_writes_nothing(
    seeded: RealDb, at_now: None
) -> None:
    # Logged with the unit left out: the stored line holds the default, so a digest
    # rebuilt from it would move the meal's key and stop a replay deduping.
    meal = await _meal(seeded, items=[{"food_id": EGGS, "amount": 2}])
    item = meal["items"][0]["id"]

    def version() -> Any:
        return seeded.rows(
            "select xmin::text, idempotency_key from public.meals where id = %s",
            (meal["id"],),
        )

    before = version()
    res = await call(
        seeded, OWNER_ID, "POST", f"/api/v1/nutrition/meals/{meal['id']}/sheet-edit",
        {"meal_type": "lunch", "date": "2026-12-02", "logged_time": "03:30",
         "item_amounts": {item: "2"}},
    )  # fmt: skip
    assert res.status_code == 200, res.text
    assert version() == before


async def test_the_sheet_reads_an_unchanged_time_in_the_person_s_zone(
    seeded: RealDb, at_now: None
) -> None:
    # 15:15 in New York: saved at 15:15, the meal keeps its instant to the
    # millisecond; read in UTC (20:15) it would be moved to 15:15:00 local.
    _in_new_york(seeded)
    meal = await _meal(
        seeded, description="Soup", calories=300,
        logged_at="2026-12-01T20:15:37.123Z",
    )  # fmt: skip
    res = await call(
        seeded, OWNER_ID, "POST", f"/api/v1/nutrition/meals/{meal['id']}/sheet-edit",
        {"meal_type": "dinner", "date": "2026-12-01", "logged_time": "15:15",
         "servings": "1"},
    )  # fmt: skip
    assert res.status_code == 200, res.text
    edited = res.json()["meal"]
    assert edited["meal_type"] == "dinner"
    assert edited["logged_at"] == meal["logged_at"]


async def test_typed_servings_are_rounded_to_two_places_before_they_scale(
    seeded: RealDb, at_now: None
) -> None:
    meal = await _meal(seeded, description="Soup", calories=300)
    path = f"/api/v1/nutrition/meals/{meal['id']}/sheet-edit"
    body = {"meal_type": "lunch", "date": "2026-12-02", "logged_time": "03:30"}
    # 1.004 is the 1 the meal opened at: nothing is scaled.
    res = await call(seeded, OWNER_ID, "POST", path, {**body, "servings": "1.004"})
    assert res.status_code == 200, res.text
    assert (res.json()["meal"]["calories"], res.json()["meal"]["servings"]) == (
        300, None)  # fmt: skip
    res = await call(seeded, OWNER_ID, "POST", path, {**body, "servings": "2.333"})
    assert (res.json()["meal"]["calories"], res.json()["meal"]["servings"]) == (
        699, 2.33)  # fmt: skip
