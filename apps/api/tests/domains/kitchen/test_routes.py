"""``/api/v1/kitchen``: the fridge, the grocery list and the stores, for each kind of
signed-in person (limit and cursor on lists, writes return the resource; every
fridge change goes through the ledger, as the tools' do)."""

import base64
import json
from pathlib import Path
from typing import Any

import psycopg
import pytest

from foodable_api.core.actor import UserActor
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.guard import undo_agent_action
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
from tests.domains.foods.conftest import EGG_OFF, set_strict_macros, table_state
from tests.domains.kitchen.conftest import (
    DAIRY,
    EGGS,
    FLOUR,
    FRIDGE,
    MILK,
    OTHER_FRIDGE,
    OTHER_SECTION,
    PANTRY,
    PRODUCE,
    SECOND_OTHER,
    SECOND_STORE,
    SHORT_PAIRS,
    STORE,
    Twins,
    call_tool,
    kitchen_rows,
    ledger_holds,
    race_pair,
    race_pairs,
    text,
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


# The writes the household web app's forms send.


def _item(real: RealDb, item_id: str) -> tuple[Any, ...]:
    return real.rows(
        "select location_id::text, expires_on::text, amount::float8"
        " from public.fridge_items where id = %s",
        (item_id,),
    )[0]


async def test_freezing_needs_a_freezer_then_moves_the_item_with_its_new_date(
    kitchen: RealDb,
) -> None:
    item = await add_eggs(kitchen)
    path = f"/fridge-items/{item['id']}/freeze"
    refused = await call(kitchen, OWNER_ID, "POST", path, {"expires_on": "2027-03-01"})
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"] == "Add a Freezer location first."
    made = await call(
        kitchen, OWNER_ID, "POST", "/fridge-locations", {"name": "Chest freezer"}
    )
    assert made.status_code == 201, made.text
    bad = await call(kitchen, OWNER_ID, "POST", path, {"expires_on": "2027-02-30"})
    assert bad.json()["detail"] == "Enter a valid expiry date."
    frozen = await call(kitchen, OWNER_ID, "POST", path, {"expires_on": "2027-03-01"})
    assert frozen.status_code == 200, frozen.text
    assert _item(kitchen, item["id"]) == (made.json()["id"], "2027-03-01", 6.0)
    # Not a stock change: the ledger has only the item's arrival.
    assert kitchen.scalar("select count(*) from public.stock_movements") == 1
    gone = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/fridge-items/00000000-0000-4000-8000-0b00000000ff/freeze",
        {"expires_on": "2027-03-01"},
    )
    assert gone.status_code == 404


async def test_an_item_goes_on_the_list_once(kitchen: RealDb) -> None:
    item = await add_eggs(kitchen)
    path = f"/fridge-items/{item['id']}/grocery-lines"
    first = await call(kitchen, OWNER_ID, "POST", path)
    assert first.status_code == 201, first.text
    assert first.json()["added"] is True
    line = first.json()["line"]
    assert (line["food_id"], line["source"]) == (EGGS, "notice")
    again = await call(kitchen, OWNER_ID, "POST", path)
    assert again.status_code == 200, again.text
    assert again.json() == {"added": False, "line": line}
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 1


async def test_the_expiry_is_set_kept_when_left_out_and_cleared(
    kitchen: RealDb,
) -> None:
    item = await add_eggs(kitchen)
    path = f"/fridge-items/{item['id']}"
    dated = await call(kitchen, OWNER_ID, "PATCH", path, {"expires_on": "2027-01-05"})
    assert dated.status_code == 200, dated.text
    assert dated.json()["expires_on"] == "2027-01-05"
    amount = await call(kitchen, OWNER_ID, "PATCH", path, {"amount": 4})
    assert amount.json()["expires_on"] == "2027-01-05"
    cleared = await call(kitchen, OWNER_ID, "PATCH", path, {"expires_on": ""})
    assert cleared.json()["expires_on"] is None
    junk = await call(kitchen, OWNER_ID, "PATCH", path, {"expires_on": "soon"})
    assert junk.status_code == 422
    assert junk.json()["detail"] == "Enter a valid expiry date."
    assert await ledger_holds() == []


async def test_a_food_picked_from_did_you_mean_keeps_the_typed_name(
    kitchen: RealDb,
) -> None:
    body = {"location_id": FRIDGE, "kind": "food", "name": "egg", "amount": 2}
    asked = await call(kitchen, OWNER_ID, "POST", "/fridge-items", body)
    assert asked.status_code == 409, asked.text
    similar = asked.json()["similar"]
    assert similar[0]["name"] == "egg"
    assert similar[0]["candidates"][0]["food_id"] == EGGS
    picked = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/fridge-items",
        {
            "location_id": FRIDGE,
            "kind": "food",
            "food_id": EGGS,
            "amount": 2,
            "remember_alias": "Hen fruit",
        },
    )
    assert picked.status_code == 201, picked.text
    assert kitchen.rows("select alias, food_id::text from public.food_aliases") == [
        ("hen fruit", EGGS)
    ]


# ---- the grocery list's sheets


async def _milk_allergy(real: RealDb) -> None:
    real.execute(
        "insert into public.member_allergens (household_id, user_id, allergen) "
        "values (%s, %s, 'milk')",
        (HOUSEHOLD_ID, MEMBER_ID),
    )


async def test_the_add_sheet_asks_first_when_a_food_may_hold_an_allergen(
    kitchen: RealDb,
) -> None:
    await _milk_allergy(kitchen)
    body = {"kind": "food", "name": "Milk chocolate", "check_allergens": True}
    asked = await call(kitchen, OWNER_ID, "POST", "/grocery-lines", body)
    assert asked.status_code == 409, asked.text
    problem = asked.json()
    assert problem["food_name"] == "Milk chocolate"
    assert [n["code"] for n in problem["allergen_notices"]] == ["grocery.allergen"]
    assert problem["allergen_notices"][0]["related"][0]["id"] == MEMBER_ID
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 0
    anyway = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/grocery-lines",
        {**body, "check_allergens": False, "new_food": True},
    )
    assert anyway.status_code == 201, anyway.text
    # A catalog food is judged by its own allergens, under its own name.
    eggs = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/grocery-lines",
        {"kind": "food", "food_id": EGGS, "check_allergens": True},
    )
    assert eggs.status_code == 201, eggs.text


async def test_a_grocery_line_is_judged_by_the_allergens_of_the_fallback_its_food_reads(
    kitchen: RealDb,
) -> None:
    await _milk_allergy(kitchen)
    chowder, broth = (
        "00000000-0000-4000-8000-0d0000000001",
        "00000000-0000-4000-8000-0d0000000002",
    )
    for food, name, tags in (
        (chowder, "Chowder", ["en:milk", "fr:lait"]),
        (broth, "Broth", ["en:celery"]),
    ):
        kitchen.execute(
            "insert into public.foods (id, household_id, kind, name, normalized_name, "
            "fallback_off_code, fallback_off) values (%s, %s, 'food', %s, %s, "
            "'0123456789012', %s::jsonb)",
            (
                food,
                HOUSEHOLD_ID,
                name,
                name.lower(),
                json.dumps({**EGG_OFF, "allergens_tags": tags}),
            ),
        )
    asked = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/grocery-lines",
        {"kind": "food", "food_id": chowder, "check_allergens": True},
    )
    assert asked.status_code == 409, asked.text
    assert [n["code"] for n in asked.json()["allergen_notices"]] == ["grocery.allergen"]
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 0
    # OFF's tags map to the household's codes: a tag it has no code for warns of nothing.
    fine = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/grocery-lines",
        {"kind": "food", "food_id": broth, "check_allergens": True},
    )
    assert fine.status_code == 201, fine.text


async def test_a_grocery_name_like_a_catalog_food_carries_the_similar_foods(
    kitchen: RealDb,
) -> None:
    asked = await call(
        kitchen, OWNER_ID, "POST", "/grocery-lines", {"kind": "food", "name": "egg"}
    )
    assert asked.status_code == 409, asked.text
    assert asked.json()["similar"][0]["candidates"][0]["food_id"] == EGGS
    picked = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/grocery-lines",
        {"kind": "food", "food_id": EGGS, "remember_alias": "Hen fruit"},
    )
    assert picked.status_code == 201, picked.text
    assert kitchen.rows("select alias from public.food_aliases") == [("hen fruit",)]


async def test_the_line_sheet_changes_only_what_it_sends(kitchen: RealDb) -> None:
    added = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/grocery-lines",
        {"kind": "food", "food_id": EGGS, "amount": 6, "unit": "each"},
    )
    path = f"/grocery-lines/{added.json()['id']}"
    noted = await call(kitchen, OWNER_ID, "PATCH", path, {"note": "free range"})
    assert noted.status_code == 200, noted.text
    assert (noted.json()["amount"], noted.json()["note"]) == (6, "free range")
    moved = await call(
        kitchen,
        OWNER_ID,
        "PATCH",
        path,
        {"amount": 12, "store_id": SECOND_STORE},
    )
    assert moved.status_code == 200, moved.text
    line = moved.json()
    assert (line["amount"], line["note"], line["store_id"]) == (
        12,
        "free range",
        SECOND_STORE,
    )
    cleared = await call(kitchen, OWNER_ID, "PATCH", path, {"note": ""})
    assert cleared.json()["note"] is None
    nothing = await call(kitchen, OWNER_ID, "PATCH", path, {})
    assert nothing.status_code == 422
    assert nothing.json()["detail"] == (
        "Nothing to change: pass an amount, unit, note, store or section."
    )
    long_unit = await call(kitchen, OWNER_ID, "PATCH", path, {"unit": "x" * 41})
    assert long_unit.json()["detail"] == ("Use 40 characters or fewer for the unit.")
    zero = await call(kitchen, OWNER_ID, "PATCH", path, {"amount": 0})
    assert zero.json()["detail"] == "Enter an amount greater than zero."
    gone = await call(
        kitchen,
        OWNER_ID,
        "PATCH",
        "/grocery-lines/00000000-0000-4000-8000-0b00000000ff",
        {"note": "x"},
    )
    assert gone.status_code == 404


async def test_a_to_taste_line_put_away_says_it_needs_the_amount(
    kitchen: RealDb,
) -> None:
    added = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/grocery-lines",
        {"kind": "food", "food_id": FLOUR},
    )
    line_id = added.json()["id"]
    kitchen.execute(
        "update public.grocery_lines set note = 'to taste' where id = %s",
        (line_id,),
    )
    res = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/grocery-lines/put-away",
        {"line_ids": [line_id], "location_id": FRIDGE},
    )
    assert res.status_code == 422, res.text
    assert res.json()["amount_required"] is True


# ---- Settings > Fridge places


@pytest.mark.parametrize(
    ("person", "status"),
    [(OWNER_ID, 204), (ADMIN_ID, 204), (MEMBER_ID, 403)],
    ids=["owner", "admin", "member"],
)
async def test_a_manager_removes_a_place_and_its_items_through_the_ledger(
    kitchen: RealDb, person: str, status: int
) -> None:
    await add_eggs(kitchen)
    res = await call(kitchen, person, "DELETE", f"/fridge-locations/{FRIDGE}")
    assert res.status_code == status, res.text
    left = kitchen.scalar("select count(*) from public.fridge_items")
    if status == 204:
        assert left == 0
        assert kitchen.rows(
            "select reason, delta::float8 from public.stock_movements "
            "order by created_at"
        ) == [("adjust", 6.0), ("adjust", -6.0)]
        again = await call(kitchen, person, "DELETE", f"/fridge-locations/{FRIDGE}")
        assert again.status_code == 404
    else:
        assert left == 1
    assert await ledger_holds() == []


# ---- Settings > Stores


def _stores(real: RealDb) -> list[tuple[str, int]]:
    return real.rows(
        "select name, sort_order from public.grocery_stores"
        " where household_id = %s order by sort_order, name",
        (HOUSEHOLD_ID,),
    )


def _sections(real: RealDb, store_id: str = STORE) -> list[tuple[Any, ...]]:
    return real.rows(
        "select name, sort_order, hidden from public.grocery_sections"
        " where store_id = %s order by sort_order",
        (store_id,),
    )


async def test_a_store_is_renamed_once_and_never_onto_another(
    kitchen: RealDb,
) -> None:
    path = f"/stores/{STORE}"
    blank = await call(kitchen, OWNER_ID, "PATCH", path, {"name": "  "})
    assert blank.json()["detail"] == "Enter a store name."
    taken = await call(kitchen, OWNER_ID, "PATCH", path, {"name": "market"})
    assert taken.status_code == 422, taken.text
    assert taken.json()["detail"] == "That store already exists."
    done = await call(kitchen, ADMIN_ID, "PATCH", path, {"name": " Corner deli "})
    assert done.status_code == 200, done.text
    assert done.json()["name"] == "Corner deli"
    member = await call(kitchen, MEMBER_ID, "PATCH", path, {"name": "Mine"})
    assert member.status_code == 403
    gone = await call(
        kitchen,
        OWNER_ID,
        "PATCH",
        "/stores/00000000-0000-4000-8000-0300000000ff",
        {"name": "X"},
    )
    assert gone.json()["detail"] == "Unknown store."
    assert _stores(kitchen) == [("Corner deli", 0), ("Market", 1)]


async def test_the_store_preferences_change_only_what_is_sent(
    kitchen: RealDb,
) -> None:
    path = "/store-preferences"
    usual = await call(kitchen, OWNER_ID, "PATCH", path, {"use_usual_store": False})
    assert usual.status_code == 200, usual.text
    assert usual.json() == {"default_store_id": None, "use_usual_store": False}
    made = await call(kitchen, OWNER_ID, "PATCH", path, {"default_store_id": STORE})
    assert made.json() == {"default_store_id": STORE, "use_usual_store": False}
    same = await call(kitchen, OWNER_ID, "PATCH", path, {})
    assert same.json() == {"default_store_id": STORE, "use_usual_store": False}
    foreign = await call(
        kitchen,
        OWNER_ID,
        "PATCH",
        path,
        {"default_store_id": "00000000-0000-4000-8000-030000000009"},
    )
    assert foreign.json()["detail"] == "Unknown store."
    cleared = await call(kitchen, OWNER_ID, "PATCH", path, {"default_store_id": None})
    assert cleared.json() == {"default_store_id": None, "use_usual_store": False}
    assert (await call(kitchen, MEMBER_ID, "PATCH", path, {})).status_code == 403


async def test_the_stores_take_a_new_order_or_one_step(kitchen: RealDb) -> None:
    path = "/stores/reorder"
    moved = await call(
        kitchen,
        OWNER_ID,
        "POST",
        path,
        {"order": [STORE, SECOND_STORE], "move": f"{SECOND_STORE}:up"},
    )
    assert moved.status_code == 204, moved.text
    assert _stores(kitchen) == [("Market", 0), ("Corner shop", 1)]
    dragged = await call(
        kitchen, OWNER_ID, "POST", path, {"order": [STORE, SECOND_STORE]}
    )
    assert dragged.status_code == 204
    assert _stores(kitchen) == [("Corner shop", 0), ("Market", 1)]
    stale = await call(kitchen, OWNER_ID, "POST", path, {"order": [STORE]})
    assert stale.json()["detail"] == "List every store once."
    twice = await call(kitchen, OWNER_ID, "POST", path, {"order": [STORE, STORE]})
    assert twice.json()["detail"] == "A store is listed twice."


async def test_deleting_a_store_asks_what_happens_to_its_lines(
    kitchen: RealDb,
) -> None:
    added = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/grocery-lines",
        {"kind": "food", "food_id": EGGS, "store_id": STORE},
    )
    assert added.status_code == 201, added.text
    path = f"/stores/{STORE}"
    ask = await call(kitchen, OWNER_ID, "DELETE", path)
    assert ask.status_code == 422
    assert ask.json()["detail"] == (
        "This store has 1 line on the list. Choose what to do with it."
    )
    stale = await call(kitchen, OWNER_ID, "DELETE", f"{path}?lines=0&mode=delete")
    assert stale.json()["detail"] == (
        "The store changed: it now has 1 line on the list, not 0. "
        "Check the choices and try again."
    )
    pick = await call(kitchen, OWNER_ID, "DELETE", f"{path}?lines=1&mode=move")
    assert pick.json()["detail"] == "Pick a store to move the lines to."
    done = await call(
        kitchen, OWNER_ID, "DELETE", f"{path}?lines=1&mode=move&move_to={SECOND_STORE}"
    )
    assert done.status_code == 204, done.text
    assert kitchen.rows(
        "select store_id::text, section_id::text from public.grocery_lines"
    ) == [(SECOND_STORE, SECOND_OTHER)]
    assert _stores(kitchen) == [("Market", 1)]
    again = await call(kitchen, OWNER_ID, "DELETE", f"{path}?mode=delete")
    assert again.json()["detail"] == "Unknown store."


async def test_a_store_gets_sections_renamed_hidden_and_in_order(
    kitchen: RealDb,
) -> None:
    base = f"/stores/{STORE}/sections"
    made = await call(kitchen, OWNER_ID, "POST", base, {"name": "Bakery"})
    assert made.status_code == 201, made.text
    bakery = made.json()["id"]
    dup = await call(kitchen, OWNER_ID, "POST", base, {"name": "dairy"})
    assert dup.json()["detail"] == "That section already exists."
    renamed = await call(
        kitchen, OWNER_ID, "PATCH", f"{base}/{bakery}", {"name": "Bread"}
    )
    assert renamed.status_code == 200, renamed.text
    hidden = await call(kitchen, OWNER_ID, "PATCH", f"{base}/{DAIRY}", {"hidden": True})
    assert hidden.json()["hidden"] is True
    other = await call(
        kitchen, OWNER_ID, "PATCH", f"{base}/{OTHER_SECTION}", {"hidden": True}
    )
    assert other.json()["detail"] == "The Other section cannot be hidden."
    elsewhere = await call(
        kitchen,
        OWNER_ID,
        "PATCH",
        f"/stores/{SECOND_STORE}/sections/{PRODUCE}",
        {"name": "Fruit"},
    )
    assert elsewhere.json()["detail"] == "Unknown section."
    # A bare step moves within the stored visible order.
    step = await call(
        kitchen, OWNER_ID, "POST", f"{base}/reorder", {"move": f"{bakery}:up"}
    )
    assert step.status_code == 204, step.text
    assert _sections(kitchen) == [
        ("Bread", 0, False),
        ("Dairy", 1, True),
        ("Produce", 2, False),
        ("Other", 3, False),
    ]
    stale = await call(kitchen, OWNER_ID, "POST", f"{base}/reorder", {"order": []})
    assert stale.json()["detail"] == "List every section once."
    assert (
        await call(kitchen, MEMBER_ID, "POST", base, {"name": "Deli"})
    ).status_code == 403


# ============================================================================
# Putting food in the fridge while ``strict-macros`` is on: a food short of calories,
# protein, carbs and fat is refused (naming what it lacks), ``macros`` sent with the add
# are saved on it, and a refusal leaves every table as it was. With the flag off the add
# is what it was, but for the saved ``macros``.
# ============================================================================

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
FOUR = ["calories", "protein_g", "carbs_g", "fat_g"]
LENTILS = {
    "basis": "per_100g",
    "calories": "116",
    "protein_g": "9",
    "carbs_g": "20",
    "fat_g": "0.4",
}


async def signed_in(person: str = OWNER_ID) -> str:
    """A session made before a test reads the tables, so it is not a change."""
    return await create_session(person, None, None)


async def post(
    real: RealDb,
    body: dict[str, Any],
    person: str = OWNER_ID,
    token: str | None = None,
) -> Any:
    token = token or await signed_in(person)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.post(f"{API}/fridge-items", json=body)


def lentils(**over: Any) -> dict[str, Any]:
    return {
        "location_id": FRIDGE,
        "kind": "food",
        "name": "Lentils",
        "amount": 200,
        "unit": "g",
        **over,
    }


def food_numbers(real: RealDb, name: str) -> list[tuple[Any, ...]]:
    return real.rows(
        "select calories::float8, protein_g::float8, carbs_g::float8, fat_g::float8, "
        "nutrition_source from public.foods where name = %s and household_id = %s",
        (name, HOUSEHOLD_ID),
    )


# ---- a food by name that the household does not have yet


async def test_a_new_food_by_name_is_refused_naming_all_four_and_nothing_is_made(
    kitchen: RealDb,
) -> None:
    set_strict_macros(kitchen, True)
    token = await signed_in()
    before = table_state(kitchen)
    res = await post(kitchen, lentils(), token=token)
    assert res.status_code == 400, res.text
    body = res.json()
    assert body["code"] == "needs_macros"
    assert body["missing"] == FOUR
    assert body["food_id"] is None
    assert body["name"] == "Lentils"
    assert body["foods"] == [{"food_id": None, "name": "Lentils", "missing": FOUR}]
    assert "Lentils is new to your household" in body["detail"]
    assert table_state(kitchen) == before


async def test_a_new_food_by_name_is_added_without_numbers_with_the_flag_off(
    kitchen: RealDb,
) -> None:
    set_strict_macros(kitchen, False)
    res = await post(kitchen, lentils())
    assert res.status_code == 201, res.text
    assert food_numbers(kitchen, "Lentils") == [(None, None, None, None, None)]
    assert kitchen.scalar("select count(*) from public.fridge_items") == 1


async def test_a_new_food_with_macros_is_made_with_them_and_added(
    kitchen: RealDb,
) -> None:
    set_strict_macros(kitchen, True)
    res = await post(kitchen, lentils(macros=LENTILS))
    assert res.status_code == 201, res.text
    assert food_numbers(kitchen, "Lentils") == [(116, 9, 20, 0.4, "manual")]
    assert kitchen.scalar("select count(*) from public.fridge_items") == 1
    assert kitchen.scalar("select count(*) from public.stock_movements") == 1


AWKWARD_IDS = [
    "",
    "0",
    "-1",
    "not-a-uuid",
    "00000000-0000-0000-0000-000000000000",
    "3F2504E0-4F89-11D3-9A0C-0305E82C3301",
    "id with space",
    "../x",
    "a" * 200,
]
# A NUL byte in a name is left out: every add already fails on it in the name lookup,
# before and after this change, with the flag off as well as on.
AWKWARD_NAMES = [
    "",
    " ",
    "a\nb",
    "tab\there",
    "\U0001f469\u200d\U0001f469\u200d\U0001f467",
    "\u05d0\u05d1\u05d2",
    "<script>",
    "'; --",
    "x" * 10000,
]


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize(
    "food_id", AWKWARD_IDS, ids=[v[:12] or "empty" for v in AWKWARD_IDS]
)
async def test_an_awkward_food_id_with_macros_is_answered_and_writes_nothing(
    kitchen: RealDb, strict: bool, food_id: str
) -> None:
    set_strict_macros(kitchen, strict)
    token = await signed_in()
    before = table_state(kitchen)
    res = await post(kitchen, lentils(food_id=food_id, macros=LENTILS), token=token)
    assert res.status_code in (404, 422), (res.status_code, res.text)
    assert table_state(kitchen) == before


@pytest.mark.parametrize(
    "name", AWKWARD_NAMES, ids=[repr(v)[:14] for v in AWKWARD_NAMES]
)
async def test_an_awkward_name_is_refused_or_asked_for_its_numbers_and_makes_nothing(
    kitchen: RealDb, name: str
) -> None:
    set_strict_macros(kitchen, True)
    token = await signed_in()
    before = table_state(kitchen)
    res = await post(kitchen, lentils(name=name), token=token)
    assert res.status_code in (400, 422), (res.status_code, res.text[:200])
    if name.strip():
        assert res.status_code == 400
        assert res.json()["code"] == "needs_macros"
    assert table_state(kitchen) == before


async def test_macros_are_saved_with_the_flag_off_too(kitchen: RealDb) -> None:
    set_strict_macros(kitchen, False)
    res = await post(kitchen, lentils(macros=LENTILS))
    assert res.status_code == 201, res.text
    assert food_numbers(kitchen, "Lentils") == [(116, 9, 20, 0.4, "manual")]


# ---- a food that exists but is short


@pytest.mark.parametrize("strict", [True, False])
async def test_a_short_food_by_id_is_refused_only_while_the_flag_is_on(
    kitchen: RealDb, strict: bool
) -> None:
    set_strict_macros(kitchen, strict)
    token = await signed_in()
    before = table_state(kitchen)
    res = await post(
        kitchen,
        {"location_id": FRIDGE, "kind": "food", "food_id": EGGS, "amount": 6},
        token=token,
    )
    if strict:
        assert res.status_code == 400, res.text
        assert res.json()["food_id"] == EGGS
        assert res.json()["name"] == "Eggs"
        assert res.json()["missing"] == FOUR
        assert table_state(kitchen) == before
    else:
        assert res.status_code == 201, res.text
        assert table_state(kitchen) != before


async def test_macros_with_a_short_food_by_id_are_saved_and_the_add_goes_through(
    kitchen: RealDb,
) -> None:
    set_strict_macros(kitchen, True)
    res = await post(
        kitchen,
        {
            "location_id": FRIDGE,
            "kind": "food",
            "food_id": EGGS,
            "amount": 6,
            "macros": {
                "basis": "per_serving",
                "serving_amount": "50",
                "serving_unit": "g",
                "calories": "72",
                "protein_g": "6.3",
                "carbs_g": "0.4",
                "fat_g": "4.8",
            },
        },
    )
    assert res.status_code == 201, res.text
    assert food_numbers(kitchen, "Eggs") == [(144, 12.6, 0.8, 9.6, "manual")]


async def test_macros_for_a_food_that_has_all_four_are_ignored(
    kitchen: RealDb,
) -> None:
    kitchen.execute(
        "update public.foods set calories = 143, protein_g = 12.6, carbs_g = 0.7, "
        "fat_g = 9.5, nutrition_source = 'manual' where id = %s",
        (EGGS,),
    )
    set_strict_macros(kitchen, True)
    res = await post(
        kitchen,
        {
            "location_id": FRIDGE,
            "kind": "food",
            "food_id": EGGS,
            "amount": 6,
            "macros": {**LENTILS, "calories": "999"},
        },
    )
    assert res.status_code == 201, res.text
    assert food_numbers(kitchen, "Eggs") == [(143, 12.6, 0.7, 9.5, "manual")]


async def test_a_supply_is_added_without_numbers_while_the_flag_is_on(
    kitchen: RealDb,
) -> None:
    set_strict_macros(kitchen, True)
    res = await post(
        kitchen,
        {
            "location_id": FRIDGE,
            "kind": "supply",
            "name": "Bin bags",
            "amount": 1,
            "unit": "each",
        },
    )
    assert res.status_code == 201, res.text


# ---- bad macros, and an add that fails after them


@pytest.mark.parametrize("strict", [True, False])
async def test_bad_macros_are_refused_and_nothing_is_written(
    kitchen: RealDb, strict: bool
) -> None:
    set_strict_macros(kitchen, strict)
    token = await signed_in()
    before = table_state(kitchen)
    res = await post(kitchen, lentils(macros={**LENTILS, "fat_g": "-1"}), token=token)
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "invalid_input"
    assert res.json()["field"] == "fat_g"
    assert table_state(kitchen) == before


@pytest.mark.parametrize("strict", [True, False])
async def test_macros_are_not_saved_when_the_add_fails_after_them(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch, strict: bool
) -> None:
    """The ledger write that comes last fails: the food the add made and the numbers
    it saved are rolled back with it, whether or not the flag is on."""
    from foodable_api.domains.kitchen import service

    async def refuse(*_: Any, **__: Any) -> None:
        raise service.StockInputError("The fridge is full.")

    monkeypatch.setattr(service, "apply_movement_in", refuse)
    set_strict_macros(kitchen, True)
    token = await signed_in()
    before = table_state(kitchen)
    res = await post(kitchen, lentils(macros=LENTILS), token=token)
    assert res.status_code == 422, res.text
    assert res.json()["detail"] == "The fridge is full."
    assert table_state(kitchen) == before
    assert food_numbers(kitchen, "Lentils") == []
    again = await post(
        kitchen,
        {
            "location_id": FRIDGE,
            "kind": "food",
            "food_id": EGGS,
            "amount": 6,
            "macros": LENTILS,
        },
        token=token,
    )
    assert again.status_code == 422, again.text
    assert table_state(kitchen) == before


# ---- macros need food.edit


async def test_macros_need_the_right_to_edit_foods_and_nothing_is_read(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    from foodable_api.core import permissions

    held = {
        role: tuple(a for a in actions if a != "food.edit")
        for role, actions in permissions.ROLE_ACTIONS.items()
    }
    monkeypatch.setattr(permissions, "ROLE_ACTIONS", held)
    token = await signed_in(MEMBER_ID)
    before = table_state(kitchen)
    res = await post(kitchen, lentils(macros=LENTILS), token=token)
    assert res.status_code == 403, res.text
    assert res.json()["code"] == "forbidden"
    assert table_state(kitchen) == before
    again = await post(kitchen, lentils(), token=token)
    assert again.status_code == 201, again.text


# ---- an agent adds through the tool


async def test_an_agent_is_told_what_to_do_about_a_new_food_short_of_macros(
    kitchen: RealDb,
) -> None:
    set_strict_macros(kitchen, True)
    before = table_state(kitchen)
    answered = await call_tool(
        OWNER,
        "add_fridge_item",
        {"location_id": FRIDGE, "kind": "food", "name": "Lentils", "amount": 200},
    )
    assert answered["isError"] is True
    said = text(answered)
    assert said.startswith("Error: Lentils is new to your household, so it needs ")
    assert "calories, protein, carbs and fat" in said
    assert "upsert_food" in said
    assert "Ask the person" in said
    assert table_state(kitchen) == before


async def test_an_agent_is_told_the_food_id_of_a_short_food(kitchen: RealDb) -> None:
    set_strict_macros(kitchen, True)
    answered = await call_tool(
        OWNER,
        "add_fridge_item",
        {"location_id": FRIDGE, "kind": "food", "food_id": EGGS, "amount": 6},
    )
    assert answered["isError"] is True
    assert f"food_id {EGGS}" in text(answered)
    assert text(answered).startswith(
        "Error: Eggs needs its calories, protein, carbs and fat before it can be used."
    )


async def test_the_tool_adds_a_new_food_by_name_with_the_flag_off(
    kitchen: RealDb,
) -> None:
    set_strict_macros(kitchen, False)
    answered = await call_tool(
        OWNER,
        "add_fridge_item",
        {"location_id": FRIDGE, "kind": "food", "name": "Lentils", "amount": 200},
    )
    assert "isError" not in answered or answered["isError"] is False
    assert text(answered).startswith("Added Lentils 200 ")
    assert food_numbers(kitchen, "Lentils") == [(None, None, None, None, None)]


async def test_the_tool_adds_a_short_food_by_id_after_the_numbers_are_saved(
    kitchen: RealDb,
) -> None:
    """The agent's way through: save the four with ``upsert_food`` (a food row's own
    edit), then add by the same ``food_id``."""
    set_strict_macros(kitchen, True)
    kitchen.execute(
        "update public.foods set calories = 143, protein_g = 12.6, carbs_g = 0.7, "
        "fat_g = 9.5, nutrition_source = 'manual' where id = %s",
        (EGGS,),
    )
    answered = await call_tool(
        OWNER,
        "add_fridge_item",
        {"location_id": FRIDGE, "kind": "food", "food_id": EGGS, "amount": 6},
    )
    assert text(answered).startswith("Added Eggs 6 each")


# ---- the grocery list


async def post_line(
    real: RealDb, body: dict[str, Any], token: str | None = None
) -> Any:
    token = token or await signed_in()
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.post(f"{API}/grocery-lines", json=body)


def line(**over: Any) -> dict[str, Any]:
    return {"kind": "food", "name": "Lentils", "amount": 2, "unit": "kg", **over}


async def test_a_new_food_by_name_is_refused_on_the_grocery_list_and_nothing_is_made(
    kitchen: RealDb,
) -> None:
    set_strict_macros(kitchen, True)
    token = await signed_in()
    before = table_state(kitchen)
    res = await post_line(kitchen, line(), token)
    assert res.status_code == 400, res.text
    body = res.json()
    assert body["code"] == "needs_macros"
    assert body["missing"] == FOUR
    assert body["food_id"] is None
    assert body["name"] == "Lentils"
    assert table_state(kitchen) == before


@pytest.mark.parametrize("strict", [True, False])
async def test_a_short_food_is_refused_on_the_grocery_list_only_while_the_flag_is_on(
    kitchen: RealDb, strict: bool
) -> None:
    set_strict_macros(kitchen, strict)
    token = await signed_in()
    before = table_state(kitchen)
    res = await post_line(kitchen, {"kind": "food", "food_id": EGGS}, token)
    if strict:
        assert res.status_code == 400, res.text
        assert res.json()["food_id"] == EGGS
        assert table_state(kitchen) == before
    else:
        assert res.status_code == 201, res.text
        assert table_state(kitchen) != before


@pytest.mark.parametrize("strict", [True, False])
async def test_macros_are_saved_with_a_grocery_add(
    kitchen: RealDb, strict: bool
) -> None:
    set_strict_macros(kitchen, strict)
    res = await post_line(kitchen, line(macros=LENTILS))
    assert res.status_code == 201, res.text
    assert food_numbers(kitchen, "Lentils") == [(116, 9, 20, 0.4, "manual")]
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 1


async def test_grocery_macros_need_the_right_to_edit_foods_and_nothing_is_read(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    from foodable_api.core import permissions

    held = {
        role: tuple(a for a in actions if a != "food.edit")
        for role, actions in permissions.ROLE_ACTIONS.items()
    }
    monkeypatch.setattr(permissions, "ROLE_ACTIONS", held)
    token = await signed_in(MEMBER_ID)
    before = table_state(kitchen)
    res = await post_line(kitchen, line(macros=LENTILS), token)
    assert res.status_code == 403, res.text
    assert res.json()["code"] == "forbidden"
    assert table_state(kitchen) == before
    again = await post_line(kitchen, line(), token)
    assert again.status_code == 201, again.text


async def test_a_grocery_add_that_fails_after_the_macros_keeps_none_of_them(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    from foodable_api.domains.kitchen import service

    async def refuse(*_: Any, **__: Any) -> None:
        raise service.KitchenInputError("Unknown store.")

    monkeypatch.setattr(service, "_insert_from_food", refuse)
    set_strict_macros(kitchen, True)
    token = await signed_in()
    before = table_state(kitchen)
    res = await post_line(kitchen, line(macros=LENTILS), token)
    assert res.status_code == 422, res.text
    assert table_state(kitchen) == before
    assert food_numbers(kitchen, "Lentils") == []


async def test_a_grocery_add_with_bad_macros_writes_nothing(kitchen: RealDb) -> None:
    set_strict_macros(kitchen, True)
    token = await signed_in()
    before = table_state(kitchen)
    res = await post_line(kitchen, line(macros={**LENTILS, "calories": "1e9"}), token)
    assert res.status_code == 422, res.text
    assert res.json()["field"] == "calories"
    assert table_state(kitchen) == before


async def test_a_supply_goes_on_the_list_without_numbers_while_the_flag_is_on(
    kitchen: RealDb,
) -> None:
    set_strict_macros(kitchen, True)
    res = await post_line(
        kitchen, {"kind": "supply", "name": "Bin bags", "amount": 1, "unit": "each"}
    )
    assert res.status_code == 201, res.text


async def test_an_agent_is_refused_a_short_food_on_the_list_and_told_what_to_do(
    kitchen: RealDb,
) -> None:
    set_strict_macros(kitchen, True)
    answered = await call_tool(
        OWNER, "add_grocery_line", {"kind": "food", "food_id": EGGS, "amount": 1}
    )
    assert answered["isError"] is True
    said = text(answered)
    assert said.startswith("Error: Eggs needs its calories, protein, carbs and fat")
    assert f"food_id {EGGS}" in said
    assert "upsert_food" in said


async def test_an_agent_adds_the_same_food_to_the_list_with_the_flag_off(
    kitchen: RealDb,
) -> None:
    set_strict_macros(kitchen, False)
    answered = await call_tool(
        OWNER, "add_grocery_line", {"kind": "food", "food_id": EGGS, "amount": 1}
    )
    assert not answered.get("isError")


async def test_a_restock_line_for_a_food_without_numbers_is_added_with_the_flag_on(
    kitchen: RealDb,
) -> None:
    """The household's own restock and notices are not a person naming a food."""
    from foodable_api.domains.kitchen import service

    set_strict_macros(kitchen, True)
    added = await service.add_line(
        OWNER, HOUSEHOLD_ID, kind="food", food_id=EGGS, amount=6, source="restock"
    )
    assert added.line.food_id == EGGS


# ============================================================================
# What is already set up is not checked while ``strict-macros`` is on: eating from the
# fridge, putting a bought line away and undoing a guarded change all work on a food
# without numbers, as they always did.
# ============================================================================


async def ok(tool: str, args: dict[str, object]) -> dict[str, object]:
    result = await call_tool(OWNER, tool, args)
    assert result.get("isError") is not True, text(result)
    return result


async def eggs_in_the_fridge() -> str:
    added = await ok(
        "add_fridge_item",
        {"kind": "food", "location_id": FRIDGE, "food_id": EGGS, "amount": 6},
    )
    return str(added["structuredContent"]["id"])  # type: ignore[index]


async def test_eating_a_food_without_numbers_works_with_the_flag_on(
    kitchen: RealDb,
) -> None:
    set_strict_macros(kitchen, False)
    item = await eggs_in_the_fridge()
    set_strict_macros(kitchen, True)
    await ok("eat_fridge_item", {"id": item, "amount": 2})
    assert kitchen.scalar("select amount::float8 from public.fridge_items") == 4


async def test_putting_a_line_for_a_food_without_numbers_away_works_with_the_flag_on(
    kitchen: RealDb,
) -> None:
    set_strict_macros(kitchen, False)
    line = await ok("add_grocery_line", {"kind": "food", "food_id": EGGS})
    line_id = str(line["structuredContent"]["id"])  # type: ignore[index]
    await ok("check_grocery_line", {"id": line_id})
    set_strict_macros(kitchen, True)
    await ok("put_away_grocery_lines", {"line_ids": [line_id], "location_id": FRIDGE})
    assert kitchen.scalar("select count(*) from public.fridge_items") == 1
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 0


async def test_undoing_a_guarded_change_to_a_food_without_numbers_works_with_the_flag_on(
    kitchen: RealDb,
) -> None:
    kitchen.execute("update public.household_members set agents_can_delete = true")
    set_strict_macros(kitchen, False)
    item = await eggs_in_the_fridge()
    await ok("delete_fridge_item", {"id": item})
    assert kitchen.scalar("select count(*) from public.fridge_items") == 0
    action = kitchen.scalar(
        "select id::text from public.agent_actions where tool = 'delete_fridge_item'"
    )
    set_strict_macros(kitchen, True)
    undone = await undo_agent_action(HOUSEHOLD_ID, OWNER_ID, action)
    assert undone.status == "undone"
    assert kitchen.scalar("select count(*) from public.fridge_items") == 1
    assert (
        kitchen.scalar(
            "select count(*) from public.foods where id = %s and calories is null",
            (EGGS,),
        )
        == 1
    )


# ============================================================================
# The lock races: each write that checks a food's numbers against each write that takes
# the same rows, on real Postgres with ``strict-macros`` on (``race_pairs`` names the
# pairs, ``race_pair`` says how they meet). This file runs a quarter of them; the foods,
# nutrition and recipes route tests run the rest.
# ============================================================================

SHARE = race_pairs(0)


@pytest.mark.parametrize(("first", "second"), SHARE, ids=[f"{a}-{b}" for a, b in SHARE])
async def test_two_checked_writes_never_lose_a_lock_race(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch, first: str, second: str
) -> None:
    await race_pair(kitchen, monkeypatch, first, second)


@pytest.mark.parametrize(
    ("first", "second"), SHORT_PAIRS, ids=[f"{a}-{b}" for a, b in SHORT_PAIRS]
)
async def test_numbers_saved_on_a_short_product_never_lose_a_lock_race(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch, first: str, second: str
) -> None:
    """The typed numbers land on a product (just filed under a plain food, or the usual
    of the plain food that was named) while an edit of that product takes the plain
    food and the product in id order, whichever sorts first."""
    await race_pair(kitchen, monkeypatch, first, second)
