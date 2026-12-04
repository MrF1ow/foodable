"""``/api/v1/foods``: the catalog, product scores and Usuals, for each kind of
signed-in person (I8: limit and cursor on lists, writes return the resource)."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from foodable_api.core import food_source
from foodable_api.core.actor import UserActor
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.db import run
from foodable_api.domains.foods import service
from foodable_api.domains.foods.repository import FoodsStore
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
from tests.domains.foods.conftest import COLA, EGGS, ELSEWHERE, KIRKLAND, LARGE_EGGS
from tests.support.ts_server import run_ts, user_actor

OFF_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "off"


async def call(
    real: RealDb, user_id: str, method: str, path: str, body: Any = None
) -> Any:
    token = await create_session(user_id, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(method, path, json=body)


@pytest.mark.parametrize("person", [OWNER_ID, ADMIN_ID, MEMBER_ID], ids=["owner", "admin", "member"])  # fmt: skip
async def test_every_member_reads_the_catalog_a_page_at_a_time(
    seeded: RealDb, person: str
) -> None:
    first = await call(seeded, person, "GET", "/api/v1/foods/foods?limit=2")
    assert first.status_code == 200, first.text
    page = first.json()
    assert len(page["foods"]) == 2
    rest = await call(
        seeded,
        person,
        "GET",
        f"/api/v1/foods/foods?limit=10&cursor={page['next_cursor']}",
    )
    names = [f["name"] for f in page["foods"] + rest.json()["foods"]]
    assert sorted(names) == ["Eggs", "Kirkland Large Eggs", "Large Eggs", "Milk"]
    assert rest.json()["next_cursor"] is None


async def test_a_person_with_no_household_is_refused(seeded: RealDb) -> None:
    for path in (
        "/api/v1/foods/foods",
        f"/api/v1/foods/foods/{EGGS}",
        "/api/v1/foods/usuals",
    ):
        res = await call(seeded, LONER_ID, "GET", path)
        assert res.status_code == 403
        assert res.json()["code"] == "no_household"


async def test_another_household_gets_not_found_for_this_one_s_food(
    seeded: RealDb,
) -> None:
    res = await call(seeded, OTHER_OWNER_ID, "GET", f"/api/v1/foods/foods/{EGGS}")
    assert res.status_code == 404
    own = await call(seeded, OTHER_OWNER_ID, "GET", f"/api/v1/foods/foods/{ELSEWHERE}")
    assert own.json()["name"] == "Rice"
    listed = await call(seeded, OTHER_OWNER_ID, "GET", "/api/v1/foods/foods")
    assert [f["name"] for f in listed.json()["foods"]] == ["Rice"]


async def test_a_bad_cursor_is_invalid_input(seeded: RealDb) -> None:
    res = await call(seeded, OWNER_ID, "GET", "/api/v1/foods/foods?cursor=nope")
    assert res.status_code == 422


async def test_the_score_is_the_viewer_s_and_checks_every_member(
    seeded: RealDb,
) -> None:
    res = await call(seeded, MEMBER_ID, "GET", f"/api/v1/foods/foods/{EGGS}/score")
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["found"], body["preset"], body["label"]) == (
        True,
        "balanced",
        "not_enough_data",
    )
    assert [c["name"] for c in body["checks"]] == ["Ada", "Max", "Olive"]
    off = await call(seeded, MEMBER_ID, "GET", f"/api/v1/foods/barcodes/{COLA}/score")
    assert off.json()["product"]["name"] == "Sparkling Cola"
    assert off.json()["score"] is not None
    bad = await call(seeded, MEMBER_ID, "GET", "/api/v1/foods/barcodes/12/score")
    assert bad.status_code == 422


async def test_setting_the_usual_product_returns_the_food(seeded: RealDb) -> None:
    res = await call(
        seeded, MEMBER_ID, "PUT", f"/api/v1/foods/foods/{EGGS}/usual-product",
        {"product_id": None},
    )  # fmt: skip
    assert res.status_code == 200, res.text
    assert res.json()["usual_product_id"] is None
    again = await call(
        seeded, MEMBER_ID, "PUT", f"/api/v1/foods/foods/{EGGS}/usual-product",
        {"product_id": KIRKLAND},
    )  # fmt: skip
    assert again.json()["usual_product_id"] == KIRKLAND
    wrong = await call(
        seeded, MEMBER_ID, "PUT", f"/api/v1/foods/foods/{EGGS}/usual-product",
        {"product_id": EGGS},
    )  # fmt: skip
    assert wrong.status_code == 422


async def test_matches_and_usuals_read_like_their_tools(seeded: RealDb) -> None:
    matches = await call(seeded, OWNER_ID, "GET", "/api/v1/foods/matches?q=eggs")
    # The household's own foods first, best match first, then Open Food Facts hits.
    assert [(f["name"], f.get("food_id")) for f in matches.json()["foods"]] == [
        ("Eggs", EGGS),
        ("Large Eggs", LARGE_EGGS),
        ("Kirkland Large Eggs", KIRKLAND),
        ("Sparkling Cola", None),
        ("Hazelnut Spread", None),
    ]
    empty = await call(seeded, OWNER_ID, "GET", "/api/v1/foods/matches?q=%20")
    assert empty.json() == {"foods": []}
    usuals = await call(seeded, OWNER_ID, "GET", "/api/v1/foods/usuals")
    assert [u["name"] for u in usuals.json()["usuals"]] == ["Eggs"]


# TS ``/api/foods/search`` (web/routes/foods.ts): Open Food Facts hits in OFF's own
# order (no household names to rank by), then the catalog search over them, with
# fetch answering from the same fixtures the api reads.
_TS_WEB_SEARCH = """
process.env.OFF_USER_AGENT = "Foodable tests";
const fs = await import("node:fs");
globalThis.fetch = async (url) => {
    const u = new URL(String(url));
    if (u.host !== "world.openfoodfacts.org") throw new Error("network off " + u.host);
    if (u.pathname === "/cgi/search.pl") {
        return new Response(fs.readFileSync(input.off + "/search.json", "utf8"), {
            status: 200,
            headers: { "content-type": "application/json" },
        });
    }
    return new Response(JSON.stringify({ status: 0 }), { status: 200 });
};
const { searchFoodsByName } = await import(src + "/food-search.ts");
const { searchFoodCatalog } = await import(src + "/domain/foods.ts");
const { liveFoodsStore } = await import(src + "/db/foods.ts");
const off = await searchFoodsByName(input.q, [], { householdId: input.householdId });
return await searchFoodCatalog(liveFoodsStore(), input.householdId, input.q, off);
"""


async def test_matches_keep_open_food_facts_order_as_the_web_search_does(
    seeded: RealDb, tmp_path: Path
) -> None:
    """A household food in the fridge whose name an OFF hit holds does not move that
    hit up: the web's search passes no household names (only search_food does)."""
    seeded.execute(
        "insert into public.foods (household_id, kind, name, normalized_name) "
        "values (%s, 'food', 'Hazelnut', 'hazelnut')",
        (HOUSEHOLD_ID,),
    )
    seeded.execute(
        "insert into public.fridge_locations (id, household_id, name) "
        "values ('00000000-0000-4000-8000-0f00000000aa', %s, 'Fridge')",
        (HOUSEHOLD_ID,),
    )
    seeded.execute(
        "insert into public.fridge_items (household_id, location_id, kind, "
        "display_name, amount, unit, food_id) select %s, "
        "'00000000-0000-4000-8000-0f00000000aa', 'food', 'Hazelnut', 1, 'each', id "
        "from public.foods where name = 'Hazelnut'",
        (HOUSEHOLD_ID,),
    )
    res = await call(seeded, OWNER_ID, "GET", "/api/v1/foods/matches?q=hazelnut")
    assert res.status_code == 200, res.text
    api = [(f["source"], f["name"]) for f in res.json()["foods"]]
    seeded.execute("delete from public.food_cache")
    ts: Any = run_ts(
        seeded.owner_url,
        seeded.app_url,
        tmp_path,
        _TS_WEB_SEARCH,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        q="hazelnut",
        off=str(OFF_FIXTURES),
    )
    assert api == [(f["source"], f["name"]) for f in ts]
    assert [name for _, name in api] == [
        "Hazelnut",
        "Sparkling Cola",
        "Hazelnut Spread",
    ]


async def test_a_product_id_that_is_not_a_uuid_is_invalid_input(
    seeded: RealDb,
) -> None:
    res = await call(
        seeded, MEMBER_ID, "PUT", f"/api/v1/foods/foods/{EGGS}/usual-product",
        {"product_id": "nope"},
    )  # fmt: skip
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "invalid_input"
    assert [e["path"] for e in res.json()["errors"]] == ["body.product_id"]


NOWHERE = "00000000-0000-4000-8000-0f00000000ff"
COLA_FOOD = "00000000-0000-4000-8000-0f00000000c0"


@pytest.mark.parametrize("food", [NOWHERE, LARGE_EGGS, ELSEWHERE], ids=["unknown", "archived", "other-household"])  # fmt: skip
async def test_a_food_that_is_not_the_household_s_live_food_is_not_found_everywhere(
    seeded: RealDb, food: str
) -> None:
    seeded.execute(
        "update public.foods set archived_at = now() where id = %s", (LARGE_EGGS,)
    )
    for method, path, body in (
        ("GET", f"/api/v1/foods/foods/{food}", None),
        ("GET", f"/api/v1/foods/foods/{food}/score", None),
        ("PUT", f"/api/v1/foods/foods/{food}/usual-product", {"product_id": None}),
        ("PUT", f"/api/v1/foods/foods/{food}/usual-product", {"product_id": KIRKLAND}),
    ):
        res = await call(seeded, OWNER_ID, method, path, body)
        assert (res.status_code, res.json()["code"]) == (404, "not_found"), (
            method,
            path,
            res.text,
        )


def _refused(request: httpx.Request) -> httpx.Response:
    error = httpx.ConnectError("All connection attempts failed", request=request)
    error.__cause__ = ConnectionRefusedError(111, "Connect call failed")
    raise error


# Open Food Facts down, busy (an HTML page) and failing, as the web's barcode page
# meets them (web/routes/foods.ts catches the lookup and shows "lookup failed" with
# the error's message).
OUTAGES: list[tuple[str, Callable[[httpx.Request], httpx.Response], str]] = [
    (
        "down",
        _refused,
        "ECONNREFUSED: Unable to connect. Is the computer able to access the url?",
    ),
    (
        "busy",
        lambda _: httpx.Response(200, content=b"<html>busy</html>"),
        "JSON Parse error: Unrecognized token '<'",
    ),
    (
        "503",
        lambda _: httpx.Response(503, content=b"busy"),
        "Open Food Facts request failed: 503",
    ),
]


@pytest.mark.parametrize(("answer", "message"), [(a, m) for _, a, m in OUTAGES], ids=[n for n, *_ in OUTAGES])  # fmt: skip
async def test_an_open_food_facts_outage_is_a_declared_lookup_failure(
    seeded: RealDb,
    answer: Callable[[httpx.Request], httpx.Response],
    message: str,
) -> None:
    food_source.install(
        food_source.OffFoodSource("Foodable tests", httpx.MockTransport(answer))
    )
    seeded.execute("delete from public.food_cache")
    res = await call(seeded, MEMBER_ID, "GET", f"/api/v1/foods/barcodes/{COLA}/score")
    assert res.status_code == 502, res.text
    assert res.headers["content-type"] == "application/problem+json"
    assert (res.json()["code"], res.json()["detail"]) == ("lookup_failed", message)
    # The other routes that ask Open Food Facts answer without it.
    matches = await call(seeded, MEMBER_ID, "GET", "/api/v1/foods/matches?q=eggs")
    assert matches.status_code == 200, matches.text
    assert [f["name"] for f in matches.json()["foods"]] == [
        "Eggs",
        "Large Eggs",
        "Kirkland Large Eggs",
    ]
    score = await call(seeded, MEMBER_ID, "GET", f"/api/v1/foods/foods/{EGGS}/score")
    assert score.status_code == 200, score.text


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
async def test_a_body_that_does_not_decompress_is_a_lookup_failure(
    seeded: RealDb, encoding: str
) -> None:
    # Bun's fetch throws ZlibError and the web shows the lookup as failed.
    food_source.install(
        food_source.OffFoodSource(
            "Foodable tests",
            httpx.MockTransport(
                lambda _: httpx.Response(
                    200, headers={"content-encoding": encoding}, content=b"plain"
                )
            ),
        )
    )
    seeded.execute("delete from public.food_cache")
    res = await call(seeded, MEMBER_ID, "GET", f"/api/v1/foods/barcodes/{COLA}/score")
    assert res.status_code == 502, res.text
    assert res.json()["code"] == "lookup_failed"
    assert res.json()["detail"] == (
        'ZlibError fetching "https://world.openfoodfacts.org/api/v2/product/'
        f'{COLA}.json". For more information, pass `verbose: true` in the second '
        "argument to fetch()"
    )


async def test_a_body_nested_past_python_s_depth_is_a_lookup_failure(
    seeded: RealDb,
) -> None:
    deep = b"[" * 200_000 + b"]" * 200_000
    food_source.install(
        food_source.OffFoodSource(
            "Foodable tests",
            httpx.MockTransport(lambda _: httpx.Response(200, content=deep)),
        )
    )
    seeded.execute("delete from public.food_cache")
    res = await call(seeded, MEMBER_ID, "GET", f"/api/v1/foods/barcodes/{COLA}/score")
    assert res.status_code == 502, res.text
    assert res.json()["code"] == "lookup_failed"


@pytest.mark.parametrize("food", [EGGS, KIRKLAND, COLA_FOOD], ids=["plain", "usual-product", "quality"])  # fmt: skip
async def test_a_food_reads_through_its_typed_model_with_nothing_dropped(
    seeded: RealDb, food: str
) -> None:
    seeded.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "nutriscore_grade, nova_group, additives_tags, labels_tags, "
        "off_quality_fetched_at) values (%s, %s, 'food', 'Cola', 'cola', 'e', 4, "
        "'{en:e330,en:e150d}', '{}', '2026-11-30T10:00:00.000Z')",
        (COLA_FOOD, HOUSEHOLD_ID),
    )
    res = await call(seeded, MEMBER_ID, "GET", f"/api/v1/foods/foods/{food}")
    assert res.status_code == 200, res.text
    async with run(UserActor(MEMBER_ID, HOUSEHOLD_ID)) as tx:
        payload = await service.get_food_payload(
            FoodsStore(tx), HOUSEHOLD_ID, food, set()
        )
    assert res.json() == json.loads(json.dumps(payload))


async def test_the_usual_product_sheet_saves_store_amount_and_when_low_at_once(
    seeded: RealDb,
) -> None:
    """The Usuals edit sheet posts the product with the usual store, amount and
    "Add when it runs low"; one request saves them all (a key left out is kept).
    The store and amount go on the product, the switch on the plain food."""
    store_id = "00000000-0000-4000-8000-070000000001"
    seeded.execute(
        "insert into public.grocery_stores (id, household_id, name, sort_order) "
        "values (%s, %s, 'Costco', 0)",
        (store_id, HOUSEHOLD_ID),
    )
    path = f"/api/v1/foods/foods/{EGGS}/usual-product"
    res = await call(
        seeded, MEMBER_ID, "PUT", path,
        {"product_id": KIRKLAND, "usual_store_id": store_id,
         "usual_amount": {"amount": 24, "unit": "each"}, "restock_when_low": True},
    )  # fmt: skip
    assert res.status_code == 200, res.text
    assert res.json()["usual_product_id"] == KIRKLAND
    product = await call(seeded, MEMBER_ID, "GET", f"/api/v1/foods/foods/{KIRKLAND}")
    body = product.json()
    assert (body["usual_store_id"], body["usual_amount"], body["usual_unit"]) == (
        store_id, 24, "each")  # fmt: skip
    assert seeded.scalar(
        "select restock_when_low from public.foods where id = %s", (EGGS,)
    )
    # Only the product: the rest stays as it was.
    await call(seeded, MEMBER_ID, "PUT", path, {"product_id": KIRKLAND})
    assert (
        seeded.scalar(
            "select usual_store_id::text from public.foods where id = %s", (KIRKLAND,)
        )
        == store_id
    )
    assert seeded.scalar(
        "select restock_when_low from public.foods where id = %s", (EGGS,)
    )
    await call(
        seeded, MEMBER_ID, "PUT", path,
        {"product_id": KIRKLAND, "usual_store_id": None, "restock_when_low": False},
    )  # fmt: skip
    assert (
        seeded.scalar(
            "select usual_store_id from public.foods where id = %s", (KIRKLAND,)
        )
        is None
    )
    assert not seeded.scalar(
        "select restock_when_low from public.foods where id = %s", (EGGS,)
    )
    unknown = await call(
        seeded, MEMBER_ID, "PUT", path,
        {"product_id": KIRKLAND, "usual_store_id": "nope", "restock_when_low": True},
    )  # fmt: skip
    assert (unknown.status_code, unknown.json()["detail"]) == (422, "Unknown store.")
    # A refused request writes nothing.
    assert not seeded.scalar(
        "select restock_when_low from public.foods where id = %s", (EGGS,)
    )
