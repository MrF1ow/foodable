"""``/api/v1/kitchen``: the fridge, the grocery list and the stores, for each kind of
signed-in person (I8: limit and cursor on lists, writes return the resource; every
fridge change goes through the ledger, as the tools' do)."""

import base64
from pathlib import Path
from typing import Any

import psycopg
import pytest

from foodable_api.core.auth.site_sessions import create_session
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    served,
)
from tests.domains.kitchen.conftest import (
    DAIRY,
    EGGS,
    FRIDGE,
    MILK,
    OTHER_FRIDGE,
    PANTRY,
    SECOND_STORE,
    STORE,
    Twins,
    kitchen_rows,
    ledger_holds,
)
from tests.support.ts_server import run_ts, user_actor

API = "/api/v1/kitchen"


async def call(
    real: RealDb, user_id: str, method: str, path: str, body: Any = None
) -> Any:
    token = await create_session(user_id, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(method, f"{API}{path}", json=body)


async def add_eggs(real: RealDb, person: str = OWNER_ID, amount: float = 6) -> Any:
    res = await call(
        real,
        person,
        "POST",
        "/fridge-items",
        {"location_id": FRIDGE, "kind": "food", "food_id": EGGS, "amount": amount},
    )
    assert res.status_code == 201, res.text
    return res.json()


# ---- the fridge


@pytest.mark.parametrize(
    "person", [OWNER_ID, ADMIN_ID, MEMBER_ID], ids=["owner", "admin", "member"]
)
async def test_every_member_adds_a_fridge_item_and_eats_some(
    kitchen: RealDb, person: str
) -> None:
    item = await add_eggs(kitchen, person)
    assert {k: item[k] for k in ("display_name", "amount", "unit", "food_id")} == {
        "display_name": "Eggs",
        "amount": 6,
        "unit": "each",
        "food_id": EGGS,
    }
    eaten = await call(
        kitchen, person, "POST", f"/fridge-items/{item['id']}/eat", {"amount": 2}
    )
    assert eaten.status_code == 200, eaten.text
    body = eaten.json()
    assert body["item"]["amount"] == 4
    assert body["meal_id"] is not None
    assert body["shortfall"] is None
    meals = kitchen.rows(
        "select user_id::text, description from public.meals where id = %s",
        (body["meal_id"],),
    )
    assert meals == [(person, "2 each Eggs")]
    assert await ledger_holds() == []


async def test_the_fridge_lists_a_page_at_a_time_with_each_item_s_place(
    kitchen: RealDb,
) -> None:
    for amount in (1, 2, 3):
        await add_eggs(kitchen, amount=amount)
    await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/fridge-items",
        {
            "location_id": PANTRY,
            "kind": "food",
            "food_id": MILK,
            "amount": 1,
            "unit": "l",
        },
    )
    first = await call(kitchen, MEMBER_ID, "GET", "/fridge-items?limit=1")
    assert first.status_code == 200, first.text
    page = first.json()
    assert len(page["items"]) == 1
    rest = await call(
        kitchen,
        MEMBER_ID,
        "GET",
        f"/fridge-items?limit=10&cursor={page['next_cursor']}",
    )
    listed = page["items"] + rest.json()["items"]
    assert rest.json()["next_cursor"] is None
    # Adds of one food at one place merge into one item, as the ledger files them.
    assert [(i["display_name"], i["amount"], i["location"]) for i in listed] == [
        ("Eggs", 6, "Fridge"),
        ("Milk", 1, "Pantry"),
    ]
    places = await call(kitchen, MEMBER_ID, "GET", "/fridge-locations")
    assert [p["name"] for p in places.json()["locations"]] == ["Fridge", "Pantry"]


async def test_the_next_page_follows_once_the_row_that_ended_a_page_is_gone(
    kitchen: RealDb,
) -> None:
    """A cursor carries its place in the list, so the next page still answers
    after the last row handed out is eaten or deleted."""
    eggs = await add_eggs(kitchen)
    await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/fridge-items",
        {
            "location_id": PANTRY,
            "kind": "food",
            "food_id": MILK,
            "amount": 1,
            "unit": "l",
        },
    )
    lines = [
        (
            await call(
                kitchen,
                OWNER_ID,
                "POST",
                "/grocery-lines",
                {"kind": "food", "food_id": food},
            )
        ).json()["id"]
        for food in (EGGS, MILK)
    ]

    async def eat_eggs() -> None:
        res = await call(
            kitchen, OWNER_ID, "POST", f"/fridge-items/{eggs['id']}/eat", {}
        )
        assert res.status_code == 200, res.text

    async def delete_line() -> None:
        res = await call(kitchen, OWNER_ID, "DELETE", f"/grocery-lines/{lines[0]}")
        assert res.status_code == 204, res.text

    async def delete_place() -> None:
        kitchen.execute("delete from public.fridge_locations where id = %s", (FRIDGE,))

    async def delete_store() -> None:
        kitchen.execute("delete from public.grocery_stores where id = %s", (STORE,))

    for path, key, name, gone, then in (
        ("/fridge-items", "items", "display_name", eat_eggs, ["Milk"]),
        ("/grocery-lines", "lines", "display_name", delete_line, ["Milk"]),
        ("/fridge-locations", "locations", "name", delete_place, ["Pantry"]),
        ("/stores", "stores", "name", delete_store, ["Market"]),
    ):
        first = await call(kitchen, MEMBER_ID, "GET", f"{path}?limit=1")
        assert first.status_code == 200, first.text
        cursor = first.json()["next_cursor"]
        assert cursor is not None, path
        await gone()
        res = await call(kitchen, MEMBER_ID, "GET", f"{path}?limit=1&cursor={cursor}")
        assert res.status_code == 200, (path, res.text)
        assert [r[name] for r in res.json()[key]] == then, path
        assert res.json()["next_cursor"] is None, path


@pytest.mark.parametrize(
    "cursor",
    [
        "nope",
        # a bare id, a negative or non-integer place, an id that is not a uuid
        base64.urlsafe_b64encode(EGGS.encode()).decode().rstrip("="),
        base64.urlsafe_b64encode(f'[-1,"{EGGS}"]'.encode()).decode().rstrip("="),
        base64.urlsafe_b64encode(f'[true,"{EGGS}"]'.encode()).decode().rstrip("="),
        base64.urlsafe_b64encode(b'[1,"eggs"]').decode().rstrip("="),
    ],
)
async def test_a_bad_cursor_is_invalid_input(kitchen: RealDb, cursor: str) -> None:
    res = await call(kitchen, OWNER_ID, "GET", f"/fridge-items?cursor={cursor}")
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "invalid_input"


async def test_an_item_is_changed_moved_tossed_and_deleted_through_the_ledger(
    kitchen: RealDb,
) -> None:
    item = await add_eggs(kitchen)
    path = f"/fridge-items/{item['id']}"
    changed = await call(kitchen, OWNER_ID, "PATCH", path, {"amount": 10})
    assert changed.status_code == 200, changed.text
    assert changed.json()["amount"] == 10
    moved = await call(kitchen, OWNER_ID, "PATCH", path, {"location_id": PANTRY})
    assert moved.json()["location_id"] == PANTRY
    tossed = await call(kitchen, OWNER_ID, "POST", f"{path}/discard", {"amount": 3})
    assert tossed.status_code == 200, tossed.text
    assert tossed.json()["item"]["amount"] == 7
    gone = await call(kitchen, OWNER_ID, "DELETE", path)
    assert gone.status_code == 204
    again = await call(kitchen, OWNER_ID, "DELETE", path)
    assert again.status_code == 404
    assert await ledger_holds() == []
    reasons = kitchen.rows(
        "select reason, delta::float8 from public.stock_movements order by created_at"
    )
    assert reasons == [
        ("adjust", 6.0),
        ("adjust", 4.0),
        ("discard", -3.0),
        ("adjust", -7.0),
    ]


async def test_a_change_that_is_refused_changes_nothing(kitchen: RealDb) -> None:
    """A 4xx means nothing changed: an amount sent with an unknown place is refused
    before the amount is written (the web form, unlike this, saves the amount and
    then shows the error)."""
    item = await add_eggs(kitchen)
    path = f"/fridge-items/{item['id']}"
    before = kitchen.rows(
        "select amount::float8, location_id::text from public.fridge_items"
    )
    for body in (
        {"amount": 2, "location_id": "00000000-0000-4000-8000-0b00000000ff"},
        {"amount": 2, "location_id": OTHER_FRIDGE},
        {"amount": -1, "location_id": PANTRY},
        {"amount": 2, "unit": "ml", "location_id": PANTRY},
    ):
        res = await call(kitchen, OWNER_ID, "PATCH", path, body)
        assert res.status_code == 422, (body, res.text)
        assert (
            kitchen.rows(
                "select amount::float8, location_id::text from public.fridge_items"
            )
            == before
        ), body
    assert kitchen.scalar("select count(*) from public.stock_movements") == 1
    assert await ledger_holds() == []


async def test_tossing_everything_removes_the_item(kitchen: RealDb) -> None:
    item = await add_eggs(kitchen)
    tossed = await call(
        kitchen, OWNER_ID, "POST", f"/fridge-items/{item['id']}/discard"
    )
    assert tossed.json() == {"item": None, "shortfall": None}


async def test_a_fridge_item_with_no_change_or_a_bad_amount_is_invalid_input(
    kitchen: RealDb,
) -> None:
    item = await add_eggs(kitchen)
    empty = await call(kitchen, OWNER_ID, "PATCH", f"/fridge-items/{item['id']}", {})
    assert empty.status_code == 422
    zero = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/fridge-items",
        {"location_id": FRIDGE, "kind": "food", "food_id": EGGS, "amount": 0},
    )
    assert zero.status_code == 422
    assert zero.json()["detail"] == "Enter an amount greater than zero."


async def test_a_name_like_a_catalog_food_asks_first(kitchen: RealDb) -> None:
    body = {"location_id": FRIDGE, "kind": "food", "name": "egg", "amount": 2}
    asked = await call(kitchen, OWNER_ID, "POST", "/fridge-items", body)
    assert asked.status_code == 409, asked.text
    assert asked.json()["code"] == "conflict"
    made = await call(
        kitchen, OWNER_ID, "POST", "/fridge-items", {**body, "new_food": True}
    )
    assert made.status_code == 201, made.text
    assert made.json()["food_id"] != EGGS


@pytest.mark.parametrize(
    ("person", "status"),
    [(OWNER_ID, 201), (ADMIN_ID, 201), (MEMBER_ID, 403)],
    ids=["owner", "admin", "member"],
)
async def test_only_a_manager_adds_a_place(
    kitchen: RealDb, person: str, status: int
) -> None:
    """As the web's ``POST /household/places`` (``requireManager``): an owner or an
    admin adds a place, a member is refused and nothing is added."""
    res = await call(kitchen, person, "POST", "/fridge-locations", {"name": "Freezer"})
    assert res.status_code == status, res.text
    names = [
        p["name"]
        for p in (await call(kitchen, person, "GET", "/fridge-locations")).json()[
            "locations"
        ]
    ]
    if status == 201:
        assert res.json()["name"] == "Freezer"
        assert names == ["Fridge", "Pantry", "Freezer"]
    else:
        assert res.json()["code"] == "forbidden"
        assert names == ["Fridge", "Pantry"]


# ---- the grocery list


async def test_a_line_is_added_ticked_and_cleared(kitchen: RealDb) -> None:
    added = await call(
        kitchen, MEMBER_ID, "POST", "/grocery-lines", {"kind": "food", "food_id": EGGS}
    )
    assert added.status_code == 201, added.text
    line = added.json()
    assert (line["store_id"], line["section_id"], line["display_name"]) == (
        STORE,
        DAIRY,
        "Eggs",
    )
    listed = await call(kitchen, MEMBER_ID, "GET", "/grocery-lines")
    assert [(x["id"], x["store"]) for x in listed.json()["lines"]] == [
        (line["id"], "Corner shop")
    ]
    ticked = await call(
        kitchen, MEMBER_ID, "PATCH", f"/grocery-lines/{line['id']}", {"checked": True}
    )
    assert ticked.status_code == 200, ticked.text
    assert ticked.json()["checked"] is True
    cleared = await call(kitchen, MEMBER_ID, "POST", "/grocery-lines/clear-checked")
    assert cleared.json() == {"deleted": 1}
    assert (await call(kitchen, MEMBER_ID, "GET", "/grocery-lines")).json()[
        "lines"
    ] == []


async def test_put_away_files_lines_into_the_fridge_through_the_ledger(
    kitchen: RealDb,
) -> None:
    ids: list[str] = []
    for food in (EGGS, MILK):
        res = await call(
            kitchen,
            OWNER_ID,
            "POST",
            "/grocery-lines",
            {"kind": "food", "food_id": food},
        )
        ids.append(res.json()["id"])
    one = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"/grocery-lines/{ids[0]}/put-away",
        {"location_id": FRIDGE, "amount": 12, "unit": "each"},
    )
    assert one.status_code == 200, one.text
    assert [r["display_name"] for r in one.json()["put_away"]] == ["Eggs"]
    # The Eggs line is gone: the batch is refused whole, the Milk line stays.
    refused = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/grocery-lines/put-away",
        {"line_ids": [ids[1], ids[0]], "location_id": PANTRY},
    )
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"] == "Unknown grocery line."
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 1
    rest = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/grocery-lines/put-away",
        {"line_ids": [ids[1]], "location_id": PANTRY},
    )
    assert rest.status_code == 200, rest.text
    assert [r["display_name"] for r in rest.json()["put_away"]] == ["Milk"]
    assert rest.json()["failed"] == []
    fridge = (await call(kitchen, OWNER_ID, "GET", "/fridge-items")).json()["items"]
    assert sorted((i["display_name"], i["location"]) for i in fridge) == [
        ("Eggs", "Fridge"),
        ("Milk", "Pantry"),
    ]
    assert await ledger_holds() == []


# The web's bulk put-away (``POST /kitchen/groceries/put-away``) calls
# ``putAwayGroceryLines`` once with every line and the sheet's per-line choices.

_MILK_LINE = "00000000-0000-4000-8000-0d00000000c1"
_EGG_LINE = "00000000-0000-4000-8000-0d00000000c2"
_FARM_EGGS = "00000000-0000-4000-8000-0600000000f1"

_TS_BULK = """
const { putAwayGroceryLines } = await import(src + "/domain/stock.ts");
const { liveGroceryStore } = await import(src + "/db/grocery.ts");
const { liveFridgeStore } = await import(src + "/db/fridge.ts");
const { liveStockStore } = await import(src + "/db/stock.ts");
const { liveFoodsStore } = await import(src + "/db/foods.ts");
try {
    await putAwayGroceryLines(liveGroceryStore(), liveFridgeStore(), liveStockStore(),
        liveFoodsStore(), { householdId: input.householdId, lineIds: input.lineIds,
        actorUserId: input.userId, ...input.options });
    return "ok";
} catch (e) { return e.constructor.name + ": " + e.message; }
"""


def _seed_bulk(url: str) -> None:
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "insert into public.foods (id, household_id, kind, name, "
            "normalized_name, default_unit, grams_per_each, generic_food_id) values "
            "(%(farm)s, %(h)s, 'food', 'Farm eggs', 'farm eggs', 'each', 60, %(e)s)",
            {"farm": _FARM_EGGS, "h": HOUSEHOLD_ID, "e": EGGS},
        )
        conn.execute(
            "insert into public.grocery_lines (id, household_id, store_id, "
            "section_id, kind, display_name, amount, unit, food_id, checked, source, "
            "note) values "
            "(%(milk_line)s, %(h)s, %(s)s, %(d)s, 'food', 'Milk', 1, 'l', %(m)s, "
            "true, 'manual', null), "
            "(%(egg_line)s, %(h)s, %(s)s, %(d)s, 'food', 'Eggs', 1, 'each', %(e)s, "
            "true, 'manual', 'free range, a dozen')",
            {
                "milk_line": _MILK_LINE,
                "egg_line": _EGG_LINE,
                "h": HOUSEHOLD_ID,
                "s": STORE,
                "d": DAIRY,
                "m": MILK,
                "e": EGGS,
            },
        )


def _bulk_state(url: str) -> tuple[list[tuple[Any, ...]], dict[str, Any]]:
    with psycopg.connect(url, autocommit=True) as conn:
        lines = conn.execute(
            "select display_name from public.grocery_lines order by 1"
        ).fetchall()
    return lines, kitchen_rows(url)


async def _both_put_away(
    twins: Twins, tmp_path: Path, ts_options: dict[str, Any], body: dict[str, Any]
) -> tuple[str, Any]:
    for url in (twins.mixed.owner_url, twins.ts_owner_url):
        _seed_bulk(url)
    by_ts = run_ts(
        twins.ts_owner_url,
        twins.ts_app_url,
        tmp_path,
        _TS_BULK,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        userId=OWNER_ID,
        lineIds=body["line_ids"],
        options=ts_options,
    )
    by_api = await call(twins.mixed, OWNER_ID, "POST", "/grocery-lines/put-away", body)
    return by_ts, by_api


async def test_a_bulk_put_away_with_a_line_it_refuses_writes_nothing(
    twins: Twins, tmp_path: Path
) -> None:
    """A "to taste" line with no amount refuses the whole batch on the web, before
    anything is written; the api answers 422 and writes nothing either."""
    by_ts, by_api = await _both_put_away(
        twins,
        tmp_path,
        {"perLine": {}},
        {"line_ids": [_MILK_LINE, _EGG_LINE], "location_id": FRIDGE},
    )
    refusal = "Eggs is 'to taste' on the list; give the amount you bought."
    assert by_ts == f"NotedGroceryLineAmountRequiredError: {refusal}"
    assert by_api.status_code == 422, by_api.text
    assert by_api.json()["detail"] == refusal
    untouched: tuple[list[tuple[str]], dict[str, list[Any]]] = (
        [("Eggs",), ("Milk",)],
        {"items": [], "movements": []},
    )
    assert _bulk_state(twins.ts_owner_url) == untouched
    assert _bulk_state(twins.mixed.owner_url) == untouched


async def test_a_bulk_put_away_takes_each_line_s_amount_place_expiry_and_product(
    twins: Twins, tmp_path: Path
) -> None:
    by_ts, by_api = await _both_put_away(
        twins,
        tmp_path,
        {
            "perLine": {
                _MILK_LINE: {"locationId": PANTRY, "expiresOn": "2027-01-05"},
                _EGG_LINE: {"locationId": FRIDGE},
            },
            "productFoodIds": {_EGG_LINE: _FARM_EGGS},
            "amountOverrides": {_EGG_LINE: {"amount": 12}},
        },
        {
            "line_ids": [_MILK_LINE, _EGG_LINE],
            "location_id": FRIDGE,
            "lines": [
                {
                    "line_id": _MILK_LINE,
                    "location_id": PANTRY,
                    "expires_on": "2027-01-05",
                },
                {"line_id": _EGG_LINE, "product_food_id": _FARM_EGGS, "amount": 12},
            ],
        },
    )
    assert by_ts == "ok"
    assert by_api.status_code == 200, by_api.text
    assert [
        (r["display_name"], r["product_food_id"]) for r in by_api.json()["put_away"]
    ] == [("Milk", MILK), ("Eggs", _FARM_EGGS)]
    assert by_api.json()["failed"] == []
    api_state = _bulk_state(twins.mixed.owner_url)
    assert api_state == _bulk_state(twins.ts_owner_url)
    assert api_state[0] == []
    assert api_state[1]["items"] == [
        (MILK, PANTRY, "food", "Milk", 1.0, "l", "2027-01-05"),
        (_FARM_EGGS, FRIDGE, "food", "Farm eggs", 12.0, "each", None),
    ]


_SECOND_MILK_LINE = "00000000-0000-4000-8000-0d00000000c3"

_TS_LIST_AND_TAKE = """
const { applyMovement } = await import(src + "/domain/stock.ts");
const { liveFridgeStore } = await import(src + "/db/fridge.ts");
const { liveStockStore } = await import(src + "/db/stock.ts");
const { liveFoodsStore } = await import(src + "/db/foods.ts");
const listed = (await liveFridgeStore().listItems(input.householdId)).map(i => i.id);
const taken = await applyMovement(liveFridgeStore(), liveStockStore(),
    liveFoodsStore(), { householdId: input.householdId, foodId: input.food,
    delta: -500, unit: "ml", reason: "eat" });
return { listed, drawn: taken.movements.map(m => m.fridgeItemId) };
"""


def _seed_two_milks(url: str) -> None:
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "insert into public.grocery_lines (id, household_id, store_id, "
            "section_id, kind, display_name, amount, unit, food_id, checked, source) "
            "values (%(a)s, %(h)s, %(s)s, %(d)s, 'food', 'Milk', 1, 'l', %(m)s, true, "
            "'manual'), (%(b)s, %(h)s, %(s)s, %(d)s, 'food', 'Milk', 1, 'l', %(m)s, "
            "true, 'manual')",
            {
                "a": _MILK_LINE,
                "b": _SECOND_MILK_LINE,
                "h": HOUSEHOLD_ID,
                "s": STORE,
                "d": DAIRY,
                "m": MILK,
            },
        )


def _move_first_carton_to_the_fridge(url: str) -> dict[str, str]:
    """Which carton each line filed (by its purchase movement), after the first one
    moves from the Pantry into the Fridge as ``updateItem`` writes it."""
    with psycopg.connect(url, autocommit=True) as conn:
        filed = dict(
            conn.execute(
                "select grocery_line_id::text, fridge_item_id::text "
                "from public.stock_movements where grocery_line_id is not null"
            ).fetchall()
        )
        conn.execute(
            "update public.fridge_items set location_id = %s, updated_at = now() "
            "where id = %s",
            (FRIDGE, filed[_MILK_LINE]),
        )
    return {item: line for line, item in filed.items()}


async def test_a_bulk_put_away_files_its_cartons_in_typescripts_order(
    twins: Twins, tmp_path: Path
) -> None:
    """TypeScript inserts each carton on its own, so each gets its own
    ``created_at``; the api's one transaction stamps each row too. After the first
    carton moves, both databases still list it first and draw it first."""
    per_line = {_MILK_LINE: PANTRY, _SECOND_MILK_LINE: FRIDGE}
    for url in (twins.mixed.owner_url, twins.ts_owner_url):
        _seed_two_milks(url)
    by_ts = run_ts(
        twins.ts_owner_url,
        twins.ts_app_url,
        tmp_path,
        _TS_BULK,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        userId=OWNER_ID,
        lineIds=list(per_line),
        options={"perLine": {k: {"locationId": v} for k, v in per_line.items()}},
    )
    assert by_ts == "ok"
    by_api = await call(
        twins.mixed,
        OWNER_ID,
        "POST",
        "/grocery-lines/put-away",
        {
            "line_ids": list(per_line),
            "lines": [{"line_id": k, "location_id": v} for k, v in per_line.items()],
        },
    )
    assert by_api.status_code == 200, by_api.text
    seen: dict[str, Any] = {}
    for name, url, app in (
        ("ts", twins.ts_owner_url, twins.ts_app_url),
        ("api", twins.mixed.owner_url, twins.mixed.app_url),
    ):
        line_of = _move_first_carton_to_the_fridge(url)
        out = run_ts(
            url,
            app,
            tmp_path,
            _TS_LIST_AND_TAKE,
            actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
            householdId=HOUSEHOLD_ID,
            food=MILK,
        )
        seen[name] = {k: [line_of[i] for i in out[k]] for k in ("listed", "drawn")}
    first = {"listed": [_MILK_LINE, _SECOND_MILK_LINE], "drawn": [_MILK_LINE]}
    assert seen == {"ts": first, "api": first}


async def test_a_line_put_away_alone_that_fails_is_invalid_input(
    kitchen: RealDb,
) -> None:
    line = await call(
        kitchen, OWNER_ID, "POST", "/grocery-lines", {"kind": "food", "food_id": EGGS}
    )
    res = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"/grocery-lines/{line.json()['id']}/put-away",
        {"location_id": OTHER_FRIDGE},
    )
    assert res.status_code == 422, res.text
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 1
    assert kitchen.scalar("select count(*) from public.fridge_items") == 0


async def test_a_line_the_household_does_not_hold_is_not_found_for_put_away(
    kitchen: RealDb,
) -> None:
    theirs = await call(
        kitchen,
        OTHER_OWNER_ID,
        "POST",
        "/grocery-lines",
        {"kind": "food", "name": "Oats", "new_food": True},
    )
    assert theirs.status_code == 201, theirs.text
    for line_id in ("00000000-0000-4000-8000-0d0000000099", theirs.json()["id"]):
        res = await call(
            kitchen,
            OWNER_ID,
            "POST",
            f"/grocery-lines/{line_id}/put-away",
            {"location_id": FRIDGE},
        )
        assert res.status_code == 404, (line_id, res.text)
        assert res.json()["code"] == "not_found"
    assert kitchen.scalar("select count(*) from public.fridge_items") == 0


async def test_every_rest_write_records_who_moved_the_stock(kitchen: RealDb) -> None:
    """As the web routes do (``actorUserId: userId``): each movement a route writes
    names the signed-in person."""
    item = await add_eggs(kitchen, MEMBER_ID)
    path = f"/fridge-items/{item['id']}"
    for method, sub, body in (
        ("PATCH", "", {"amount": 10}),
        ("POST", "/eat", {"amount": 1}),
        ("POST", "/discard", {"amount": 1}),
        ("DELETE", "", None),
    ):
        res = await call(kitchen, MEMBER_ID, method, f"{path}{sub}", body)
        assert res.status_code in (200, 204), (method, sub, res.text)
    lines = [
        (
            await call(
                kitchen,
                MEMBER_ID,
                "POST",
                "/grocery-lines",
                {"kind": "food", "food_id": food},
            )
        ).json()["id"]
        for food in (MILK, EGGS)
    ]
    one = await call(
        kitchen,
        MEMBER_ID,
        "POST",
        f"/grocery-lines/{lines[0]}/put-away",
        {"location_id": FRIDGE, "amount": 500, "unit": "ml"},
    )
    assert one.status_code == 200, one.text
    rest = await call(
        kitchen, MEMBER_ID, "POST", "/grocery-lines/put-away", {"line_ids": [lines[1]]}
    )
    assert rest.json()["failed"] == [], rest.text
    moves = kitchen.rows(
        "select reason, actor_user_id::text from public.stock_movements "
        "order by created_at"
    )
    assert moves == [
        ("adjust", MEMBER_ID),
        ("adjust", MEMBER_ID),
        ("eat", MEMBER_ID),
        ("discard", MEMBER_ID),
        ("adjust", MEMBER_ID),
        ("purchase", MEMBER_ID),
        ("purchase", MEMBER_ID),
    ]
    assert await ledger_holds() == []


async def test_a_deleted_line_is_gone(kitchen: RealDb) -> None:
    added = await call(
        kitchen, OWNER_ID, "POST", "/grocery-lines", {"kind": "food", "food_id": EGGS}
    )
    path = f"/grocery-lines/{added.json()['id']}"
    assert (await call(kitchen, OWNER_ID, "DELETE", path)).status_code == 204
    assert (await call(kitchen, OWNER_ID, "DELETE", path)).status_code == 404


# ---- stores


async def test_every_member_reads_the_stores_with_their_sections(
    kitchen: RealDb,
) -> None:
    res = await call(kitchen, MEMBER_ID, "GET", "/stores?limit=1")
    assert res.status_code == 200, res.text
    page = res.json()
    assert [s["name"] for s in page["stores"]] == ["Corner shop"]
    assert [x["name"] for x in page["stores"][0]["sections"]] == [
        "Produce",
        "Dairy",
        "Other",
    ]
    rest = await call(
        kitchen, MEMBER_ID, "GET", f"/stores?cursor={page['next_cursor']}"
    )
    assert [s["id"] for s in rest.json()["stores"]] == [SECOND_STORE]
    one = await call(kitchen, MEMBER_ID, "GET", f"/stores/{STORE}")
    assert one.json()["name"] == "Corner shop"


@pytest.mark.parametrize(
    ("person", "status"),
    [(OWNER_ID, 201), (ADMIN_ID, 201), (MEMBER_ID, 403)],
    ids=["owner", "admin", "member"],
)
async def test_only_a_manager_adds_a_store(
    kitchen: RealDb, person: str, status: int
) -> None:
    res = await call(kitchen, person, "POST", "/stores", {"name": "Bakery Row"})
    assert res.status_code == status, res.text
    if status == 201:
        assert res.json()["name"] == "Bakery Row"
        assert res.json()["sections"][-1]["name"] == "Other"


# ---- who may see what


async def test_a_person_with_no_household_is_refused(kitchen: RealDb) -> None:
    for path in ("/fridge-items", "/fridge-locations", "/grocery-lines", "/stores"):
        res = await call(kitchen, LONER_ID, "GET", path)
        assert res.status_code == 403, path
        assert res.json()["code"] == "no_household"


async def test_another_household_cannot_reach_this_one_s_kitchen(
    kitchen: RealDb,
) -> None:
    item = await add_eggs(kitchen)
    line = await call(
        kitchen, OWNER_ID, "POST", "/grocery-lines", {"kind": "food", "food_id": EGGS}
    )
    for method, path, body in (
        ("PATCH", f"/fridge-items/{item['id']}", {"amount": 1}),
        ("POST", f"/fridge-items/{item['id']}/eat", {}),
        ("POST", f"/fridge-items/{item['id']}/discard", {}),
        ("DELETE", f"/fridge-items/{item['id']}", None),
        ("PATCH", f"/grocery-lines/{line.json()['id']}", {"checked": True}),
        ("DELETE", f"/grocery-lines/{line.json()['id']}", None),
        ("GET", f"/stores/{STORE}", None),
    ):
        res = await call(kitchen, OTHER_OWNER_ID, method, path, body)
        assert res.status_code == 404, (method, path, res.text)
    theirs = await call(kitchen, OTHER_OWNER_ID, "GET", "/fridge-locations")
    assert [p["id"] for p in theirs.json()["locations"]] == [OTHER_FRIDGE]
    assert (await call(kitchen, OTHER_OWNER_ID, "GET", "/fridge-items")).json()[
        "items"
    ] == []
    # Their own place is no place for this household's food.
    foreign = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/fridge-items",
        {"location_id": OTHER_FRIDGE, "kind": "food", "food_id": EGGS, "amount": 1},
    )
    assert foreign.status_code == 422
    assert await ledger_holds() == []
