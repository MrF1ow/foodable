"""``/api/v1/nutrition``: the signed-in person's meals and day totals."""

from typing import Any

from foodable_api.core.auth.site_sessions import create_session
from tests.core.conftest import (
    LONER_ID,
    MEMBER_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    served,
)
from tests.domains.nutrition.conftest import EGGS, MYSTERY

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
