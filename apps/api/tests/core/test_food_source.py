"""``core/food_source``'s Open Food Facts client against ``apps/server/src/foods.ts``.

Every request goes to an ``httpx.MockTransport``: a failure is raised the way httpx
raises it for a real socket (the same exception chain), and a product body is
compared with what TS's ``fetchProductFromOFF`` makes of the same body
(bun-differential, with ``fetch`` stubbed). No test reaches Open Food Facts.
"""

import asyncio
import base64
import json
import random
import socket
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from foodable_api.core import food_source
from foodable_api.core.analytics import categorize_error
from foodable_api.core.food_source import OffFoodSource
from tests.support.bun_eval import bun_eval

BARCODE = "12345678"


def _connect_error(message: str, cause: BaseException) -> httpx.ConnectError:
    error = httpx.ConnectError(message)
    error.__cause__ = cause
    return error


def _refused() -> httpx.ConnectError:
    refused = ConnectionRefusedError(111, "Connect call failed ('1.2.3.4', 443)")
    failed = OSError("All connection attempts failed")
    failed.__cause__ = refused
    return _connect_error("All connection attempts failed", failed)


def _no_such_host() -> httpx.ConnectError:
    return _connect_error(
        "[Errno -2] Name or service not known",
        socket.gaierror(-2, "Name or service not known"),
    )


# What httpx raises for each failure (tests/core/test_food_source.py was checked
# against real sockets), and what Bun's fetch says for the same failure.
FAILURES: list[tuple[str, Callable[[], Exception], str, str]] = [
    (
        "read timeout",
        lambda: httpx.ReadTimeout(""),
        "The operation timed out.",
        "network_error",
    ),
    (
        "connect timeout",
        lambda: httpx.ConnectTimeout(""),
        "The operation timed out.",
        "network_error",
    ),
    (
        "refused",
        _refused,
        "ECONNREFUSED: Unable to connect. Is the computer able to access the url?",
        "network_error",
    ),
    (
        "no such host",
        _no_such_host,
        "getaddrinfo ENOTFOUND world.openfoodfacts.org",
        "unknown",
    ),
    (
        "closed",
        lambda: httpx.RemoteProtocolError(
            "Server disconnected without sending a response."
        ),
        "ECONNRESET: The socket connection was closed unexpectedly. For more "
        "information, pass `verbose: true` in the second argument to fetch()",
        "invalid_date_format",
    ),
]


@pytest.mark.parametrize(
    ("failure", "expected", "category"),
    [(make, expected, category) for _, make, expected, category in FAILURES],
    ids=[name for name, *_ in FAILURES],
)
async def test_an_unreachable_open_food_facts_fails_in_typescript_s_words(
    failure: Callable[[], Exception], expected: str, category: str
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        raise failure()

    source = OffFoodSource("Foodable tests", httpx.MockTransport(answer))
    lookups: list[Callable[[], Awaitable[object]]] = [
        lambda: source.product(BARCODE),
        lambda: source.search("cola"),
    ]
    for lookup in lookups:
        with pytest.raises(Exception) as caught:  # noqa: PT011 - the words are the test
            await lookup()
        assert str(caught.value) == expected
        assert categorize_error(caught.value) == category


def test_bun_s_fetch_words_match_the_table() -> None:
    got = bun_eval(
        """const out = {};
        const server = Bun.listen({hostname: "127.0.0.1", port: 0,
            socket: {open(s) { s.end(); }, data() {}}});
        const silent = Bun.listen({hostname: "127.0.0.1", port: 0,
            socket: {open() {}, data() {}}});
        const tries = {
            "refused": ["http://127.0.0.1:1/x", 5000],
            "closed": [`http://127.0.0.1:${server.port}/x`, 5000],
            "read timeout": [`http://127.0.0.1:${silent.port}/x`, 200],
        };
        for (const [name, [url, ms]] of Object.entries(tries)) {
            try { await fetch(url, {signal: AbortSignal.timeout(ms)}); }
            catch (e) { out[name] = e.message; }
        }
        server.stop(true); silent.stop(true);
        return out;""",
    )
    table = {name: expected for name, _, expected, _ in FAILURES}
    assert got == {name: table[name] for name in got}
    assert set(got) == {"refused", "closed", "read timeout"}


def test_typescript_buckets_each_failure_as_the_table_does() -> None:
    got = bun_eval(
        """const src = server + "/src";
        const { categorizeError } = await import(src + "/analytics.ts");
        return input.map((message) => categorizeError(new Error(message)));""",
        [expected for _, _, expected, _ in FAILURES],
    )
    assert got == [category for _, _, _, category in FAILURES]


# ---------------------------------------------------------------------------
# Odd product bodies (bun-differential)

ODD: list[Any] = [
    None, True, False, 0, 1, 2.5, -3, 1e21, "", " ", "abc", "12.5abc", " 3 ", "0",
    "a", " B ", "100g", "100ml", "ml", " ML ", "% vol", "a+", "unknown", [], [1],
    ["a", " B ", "a", 3], {}, {"a": 1}, {"fat": "high", "salt": " Low ", "x": 3},
]  # fmt: skip
PRODUCT_FIELDS = [
    "product_name", "brands", "serving_size", "serving_quantity",
    "serving_quantity_unit", "nutrition_data_per", "nutriscore_grade", "nova_group",
    "ecoscore_grade", "environmental_score_grade", "additives_tags", "allergens_tags",
    "traces_tags", "ingredients_analysis_tags", "labels_tags", "nutrient_levels",
]  # fmt: skip
NUTRIMENTS = [
    "energy-kcal_100g", "energy-kcal_serving", "proteins_100g", "proteins_serving",
    "carbohydrates_100g", "carbohydrates_serving", "fat_100g", "fat_serving",
    "fiber_100g", "fiber_serving", "sugars_100g", "sugars_serving",
    "saturated-fat_100g", "saturated-fat_serving", "alcohol_unit",
    "alcohol_serving", "alcohol_100g", "alcohol",
]  # fmt: skip
NUMBERS: list[Any] = [None, 0, 12, 12.34, -1, "7.25", "7,5", "abc", " 9 ", 1e21, True]
# Fields TS reads with a string method (``.trim()``, ``.split()``) and so throws on
# when they hold another type; the api reads them leniently instead.
STRING_METHOD_FIELDS = ("product_name", "brands", "serving_size")


def _bodies() -> list[Any]:
    rng = random.Random(20261202)  # noqa: S311 - a repeatable corpus, not a secret
    odd_products: list[Any] = [[1], "abc", 5, 0, True, False, None, [], {}, ["x"], 2.5]
    bodies: list[Any] = [{"status": 1, "product": p} for p in odd_products]
    bodies += [None, [], "x", 3, {"status": 0, "product": {"product_name": "X"}}]
    bodies += [{"status": "0", "product": {"nutriments": {"fat_100g": 1}}}]
    bodies += [{"product": {"nutriments": nutriments}} for nutriments in ODD]
    for _ in range(600):
        product: dict[str, Any] = {}
        for field in PRODUCT_FIELDS:
            if rng.random() < 0.35:
                product[field] = rng.choice(ODD)
        nutriments: Any = {
            key: rng.choice(NUMBERS) if key != "alcohol_unit" else rng.choice(ODD)
            for key in NUTRIMENTS
            if rng.random() < 0.5
        }
        if rng.random() < 0.1:
            nutriments = rng.choice(ODD)
        if rng.random() < 0.9:
            product["nutriments"] = nutriments
        body: dict[str, Any] = {"product": product}
        if rng.random() < 0.8:
            body["status"] = rng.choice([1, 0, "1", None, False])
        bodies.append(body)
    return bodies


def _plain(result: Any) -> Any:
    """A product without its fetch time, through JSON as both servers send it."""
    if isinstance(result, dict):
        food = cast("dict[str, Any]", result)
        if isinstance(food.get("quality"), dict):
            food = {**food, "quality": {**food["quality"], "fetched_at": None}}
        result = food
    return json.loads(json.dumps(result))


async def test_odd_product_bodies_read_as_typescript_reads_them() -> None:
    bodies = _bodies()
    theirs = bun_eval(
        """process.env.OFF_USER_AGENT = "Foodable tests";
        const src = server + "/src";
        const { fetchProductFromOFF } = await import(src + "/foods.ts");
        const out = [];
        for (const body of input) {
            globalThis.fetch = async () => new Response(JSON.stringify(body), {status: 200});
            try {
                const food = await fetchProductFromOFF("12345678");
                if (food && food.quality) food.quality.fetched_at = null;
                out.push(["ok", food]);
            } catch (e) {
                out.push(["throw", `${e.name}: ${e.message}`]);
            }
        }
        return out;""",
        bodies,
    )
    wrong: list[Any] = []
    lenient = 0
    for body, (kind, value) in zip(bodies, theirs, strict=True):

        def answer(request: httpx.Request, body: Any = body) -> httpx.Response:
            return httpx.Response(200, content=json.dumps(body).encode())

        source = OffFoodSource("Foodable tests", httpx.MockTransport(answer))
        try:
            mine: list[Any] = ["ok", _plain(await source.product(BARCODE))]
        except Exception as error:
            mine = ["throw", f"{type(error).__name__}: {error}"]
        if kind == "throw":
            # TS throws a TypeError on a string field of another type; the api reads
            # it leniently. Nothing else may make TS throw.
            product = body["product"]
            assert value.startswith("TypeError"), value
            assert any(
                product.get(field) is not None and not isinstance(product[field], str)
                for field in STRING_METHOD_FIELDS
            ), (body, value)
            assert mine[0] == "ok", (body, mine)
            lenient += 1
            continue
        if mine != ["ok", value]:
            wrong.append({"body": body, "ts": value, "api": mine})
    assert wrong == [], json.dumps(wrong[:5], indent=1)
    # The corpus must mostly reach TS's normal path, or it proves little.
    assert lenient < len(bodies) / 2


# A 200 whose body is not JSON (a busy page, an empty or cut-off answer): Bun's
# ``res.json()`` throws a SyntaxError in JavaScriptCore's words, which TS shows and
# buckets. One body for each way the first token can be wrong, plus a whole value
# with more after it.
NOT_JSON: list[bytes] = [
    b"<html>busy</html>",
    b"\n<!DOCTYPE html>",
    b"",
    b"   ",
    b"\r\n\t",
    b"busy",
    b"Service Unavailable",
    b"$x_1 y",
    b"TRUE",
    b"fals",
    b"nul\xc3\xa9",
    b"}",
    b"]",
    b",",
    b":",
    b".5",
    b"(",
    b"=",
    b";",
    b"'a'",
    b"-",
    b"-Infinity",
    b"NaN",
    b"Infinity",
    b"+1",
    b"#",
    b"\\",
    b"\xef\xbb\xbf{}",
    b"\xc3\xa9t\xc3\xa9",
    "\U0001f600".encode(),
    b"\xff{}",
    b"\x00",
    b"\x0b{}",
    b"\xc2\xa0{}",
    b"{} x",
    b"01",
    b"null x",
    b"trueabc",
    b"nulll",
    b"true false",
    b'"a"b',
    b"-9x",
]  # fmt: skip


async def test_a_body_that_is_not_json_fails_in_bun_s_words() -> None:

    got = bun_eval(
        """const src = server + "/src";
        process.env.OFF_USER_AGENT = "Foodable tests";
        const { fetchProductFromOFF, fetchProductsByNameFromOFF } = await import(src + "/foods.ts");
        const { categorizeError } = await import(src + "/analytics.ts");
        const out = [];
        for (const b64 of input) {
            const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
            globalThis.fetch = async () => new Response(bytes, { status: 200 });
            const row = [];
            for (const lookup of [() => fetchProductFromOFF("12345678"), () => fetchProductsByNameFromOFF("cola")]) {
                try { await lookup(); row.push(null); }
                catch (e) { row.push([e.message, categorizeError(e)]); }
            }
            out.push(row);
        }
        return out;""",
        [base64.b64encode(body).decode() for body in NOT_JSON],
    )
    for body, expected in zip(NOT_JSON, got, strict=True):
        source = OffFoodSource(
            "Foodable tests",
            httpx.MockTransport(lambda _, body=body: httpx.Response(200, content=body)),
        )
        seen: list[Any] = []
        for lookup in (source.product(BARCODE), source.search("cola")):
            try:
                await lookup
                seen.append(None)
            except Exception as error:
                seen.append([str(error), categorize_error(error)])
        assert seen == expected, body


# ---------------------------------------------------------------------------
# One deadline for the whole request, and redirects, as Bun's ``fetch`` has them

PRODUCT_BODY = json.dumps(
    {
        "status": 1,
        "product": {
            "product_name": "Slow Cola",
            "nutriments": {
                "energy-kcal_100g": 42,
                "proteins_100g": 0,
                "carbohydrates_100g": 10.6,
                "fat_100g": 0,
            },
        },
    }
).encode()


async def _trickling_server(pad: int, gap_s: float) -> asyncio.Server:
    """Answers at once with the headers, then sends ``pad`` spaces (valid JSON
    whitespace) one every ``gap_s`` seconds before the body: OFF slow but sending."""

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        body = b" " * pad + PRODUCT_BODY
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(body)
            )
            for i in range(pad):
                writer.write(body[i : i + 1])
                await writer.drain()
                await asyncio.sleep(gap_s)
            writer.write(body[pad:])
            await writer.drain()
        except ConnectionError, asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()

    return await asyncio.start_server(handle, "127.0.0.1", 0)


async def test_a_body_that_trickles_past_the_deadline_times_out_as_fetch_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each byte comes well within the deadline, so only a deadline over the whole
    # request (``AbortSignal.timeout``) stops it: 30 bytes 50 ms apart is 1.5 s.
    server = await _trickling_server(pad=30, gap_s=0.05)
    port = server.sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    monkeypatch.setattr(food_source, "OFF_PRODUCT_URL", f"{base}/api/v2/product")
    monkeypatch.setattr(food_source, "OFF_SEARCH_URL", f"{base}/cgi/search.pl")
    async with server:
        source = OffFoodSource("Foodable tests", deadline_s=0.4)
        for lookup in (lambda: source.product(BARCODE), lambda: source.search("x")):
            started = time.monotonic()
            with pytest.raises(food_source.OffUnreachableError) as caught:
                await lookup()
            assert time.monotonic() - started < 1.0
            assert str(caught.value) == "The operation timed out."
            assert categorize_error(caught.value) == "network_error"
        # Within the deadline the same server answers the product.
        patient = OffFoodSource("Foodable tests", deadline_s=5)
        food = await patient.product(BARCODE)
        assert food is not None
        assert food["name"] == "Slow Cola"


def test_the_deadline_is_typescript_s_eight_seconds() -> None:
    assert OffFoodSource("Foodable tests").deadline_s == 8.0


async def test_redirects_are_followed_as_bun_s_fetch_follows_them() -> None:
    # Bun 1.4 follows 126 redirects and refuses the 127th; a chain of 126 answers.
    theirs = bun_eval(
        """const src = server + "/src";
        const { categorizeError } = await import(src + "/analytics.ts");
        let seen = 0;
        const s = Bun.serve({ port: 0, fetch(req) {
            seen++;
            const path = new URL(req.url).pathname;
            if (path === "/loop") return new Response(null, {status: 302, headers: {location: "/loop"}});
            const left = Number(path.split("/")[2]);
            return left > 0
                ? new Response(null, {status: 307, headers: {location: `/chain/${left - 1}`}})
                : Response.json({status: 1, product: {product_name: "Oat", nutriments: {"energy-kcal_100g": 1}}});
        }});
        const out = {};
        for (const path of ["/loop", "/chain/126", "/chain/127"]) {
            seen = 0;
            try {
                const res = await fetch(`http://127.0.0.1:${s.port}${path}`, {signal: AbortSignal.timeout(8000)});
                out[path] = [res.status, (await res.json()).product.product_name, seen];
            } catch (e) {
                out[path] = [e.message, categorizeError(e), seen];
            }
        }
        s.stop(true);
        return out;""",
    )
    mine: dict[str, list[Any]] = {}
    for start in ("/loop", "/chain/126", "/chain/127"):
        seen = 0

        def answer(request: httpx.Request, start: str = start) -> httpx.Response:
            nonlocal seen
            seen += 1
            path = request.url.path
            if seen == 1:
                path = start  # the product URL stands in for the first path
            if path == "/loop":
                return httpx.Response(302, headers={"location": "/loop"})
            left = int(path.split("/")[2])
            if left > 0:
                return httpx.Response(307, headers={"location": f"/chain/{left - 1}"})
            body = {"status": 1, "product": {"product_name": "Oat",
                    "nutriments": {"energy-kcal_100g": 1}}}  # fmt: skip
            return httpx.Response(200, json=body)

        source = OffFoodSource("Foodable tests", httpx.MockTransport(answer))
        try:
            food = await source.product(BARCODE)
            mine[start] = [200, food and food["name"], seen]
        except Exception as error:
            mine[start] = [str(error), categorize_error(error), seen]
    assert mine == theirs
    assert theirs["/chain/126"][:2] == [200, "Oat"]


_CANNED = Path(__file__).resolve().parents[1] / "fixtures" / "off"
_CANNED_SEARCH = json.loads((_CANNED / "search.json").read_text("utf-8"))


async def test_a_parity_run_reads_open_food_facts_from_its_recording_s_folder() -> None:
    folder = _CANNED
    food_source.install(None)
    try:
        # No folder named: the source stays what it was.
        food_source.install_parity_source("Foodable parity", env={})
        unchanged = food_source.current()
        assert isinstance(unchanged, OffFoodSource)
        assert unchanged.transport is None
        food_source.install_parity_source(
            "Foodable parity", env={food_source.PARITY_OFF_DIR_ENV: str(folder)}
        )
        source = food_source.current()
        assert isinstance(source, OffFoodSource)
        async with httpx.AsyncClient(transport=source.transport) as client:
            search = await client.get(
                f"https://{food_source.OFF_HOST}/cgi/search.pl?search_terms=cola"
            )
            assert search.json() == _CANNED_SEARCH
            with pytest.raises(food_source.NetworkOffError):
                await client.get("https://example.com/")
    finally:
        food_source.install(None)


# ---- d3bb0311's foods-serving.test.ts: the per-100 basis and the pack serving
# ``fetchProductFromOFF`` read from a product body.

_HALF_AND_HALF = {
    "product_name": "Half & Half",
    "brands": "Members Mark",
    "serving_size": "1 portion (30 ml)",
    "serving_quantity": 30,
    "serving_quantity_unit": "ml",
    "nutrition_data_per": "100ml",
    "nutriments": {
        "energy-kcal_100g": 133.33,
        "energy-kcal_serving": 40,
        "proteins_100g": 3.33,
        "proteins_serving": 1,
        "carbohydrates_100g": 3.33,
        "carbohydrates_serving": 1,
        "sugars_100g": 3.33,
        "sugars_serving": 1,
        "fat_100g": 10,
        "fat_serving": 3,
        "saturated-fat_100g": 6.67,
        "saturated-fat_serving": 2,
    },
}


def _off(product: dict[str, Any], barcode: str = BARCODE) -> Any:
    return food_source.normalize_off_product(
        product, barcode, "2026-11-01T00:00:00.000Z"
    )


def _milk(**over: Any) -> dict[str, Any]:
    product: dict[str, Any] = {
        "product_name": "Whole Milk",
        "serving_size": "1 cup (240 ml)",
        "serving_quantity": 240,
        "serving_quantity_unit": "ml",
        "nutrition_data_per": "serving",
        "nutriments": {
            "energy-kcal_100g": 62.5,
            "energy-kcal_serving": 150,
            "proteins_100g": 3.3,
            "proteins_serving": 8,
            "fat_100g": 3.3,
            "fat_serving": 8,
            "carbohydrates_100g": 5,
            "carbohydrates_serving": 12,
        },
    }
    product.update(over)
    return {k: v for k, v in product.items() if v is not None}


def test_half_and_half_keeps_per_100_ml_values_beside_the_per_serving_ones() -> None:
    food = _off(_HALF_AND_HALF, "0193968379117")
    assert food["nutrition_basis"] == "100ml"
    # One decimal like every other OFF value.
    per100 = food["per_100"]
    assert (per100["calories"], per100["fat_g"], per100["saturated_fat_g"]) == (
        133.3,
        10,
        6.7,
    )
    assert per100["alcohol_g"] is None
    assert food["serving_size"] == "1 portion (30 ml)"
    # The top-level fields keep their per-serving meaning.
    assert (food["calories"], food["serving"]) == (40, "1 portion (30 ml)")


def test_a_product_with_no_serving_is_per_100_g_with_the_same_values() -> None:
    food = _off(
        {
            "product_name": "Oats",
            "nutriments": {"energy-kcal_100g": 372, "proteins_100g": 13},
        }
    )
    assert food["nutrition_basis"] == "100g"
    assert (food["per_100"]["calories"], food["per_100"]["carbs_g"]) == (372, None)
    assert food["serving_size"] is None


def test_a_negative_per_100_saturated_fat_from_off_is_kept_as_given_here() -> None:
    food = _off(
        {
            "product_name": "Odd",
            "nutriments": {"energy-kcal_100g": 100, "saturated-fat_100g": -1},
        }
    )
    assert food["per_100"]["saturated_fat_g"] == -1


@pytest.mark.parametrize(
    ("over", "basis"),
    [
        pytest.param({}, "100ml", id="nutrition_data_per serving, an ml serving"),
        pytest.param(
            {"nutrition_data_per": None}, "100ml", id="no nutrition_data_per, ml"
        ),
        pytest.param(
            {
                "serving_size": "2 cookies (30 g)",
                "serving_quantity": 30,
                "serving_quantity_unit": "g",
            },
            "100g",
            id="a gram serving stays per 100 g",
        ),
        pytest.param(
            {"nutrition_data_per": "100g"}, "100g", id="an explicit 100g stays"
        ),
    ],
)
def test_a_millilitre_serving_makes_the_basis_per_100_ml_unless_told_otherwise(
    over: dict[str, Any], basis: str
) -> None:
    food = _off(_milk(**over), "0041900076641")
    assert food["nutrition_basis"] == basis
    if not over:
        assert (food["calories"], food["per_100"]["calories"]) == (150, 62.5)


# The local copy. These read a throwaway Postgres; the HTTP tests above do not.


def _macros(name: str, **extra: object) -> dict[str, object]:
    return {
        "product_name": name,
        "nutriments": {
            "energy-kcal_100g": 10,
            "proteins_100g": 1,
            "carbohydrates_100g": 2,
            "fat_100g": 3,
        },
        **extra,
    }


def test_off_key_on_8_12_13_and_14_digits() -> None:
    assert food_source.off_key("12345670") == "12345670"
    assert food_source.off_key("012345678905") == "0012345678905"
    assert food_source.off_key("5449000000996") == "5449000000996"
    assert food_source.off_key("0000012345678") == "12345678"
    assert food_source.off_key("12345678901234") == "12345678901234"
    assert food_source.off_key("00000000") == "00000000"


def test_an_aggregated_set_builds_flat_nutriments_and_the_english_name() -> None:
    food = food_source.food_from_off_row(
        {
            "code": "1111111111111",
            "product_name": "  ",
            "product_name_en": "English Cola",
            "serving_size": "330 ml",
            "serving_quantity": "330",
            "serving_quantity_unit": "ml",
            "nutrition": {
                "aggregated_set": {
                    "per": "100ml",
                    "nutrients": {
                        "energy-kcal": {"value": 42, "unit": "kcal"},
                        "proteins": {"value": 0, "unit": "g"},
                        "carbohydrates": {"value": 10.6, "unit": "g"},
                        "fat": {"value": 0, "unit": "g"},
                        "alcohol": {"value": 5, "unit": "% vol"},
                    },
                }
            },
        },
        "1111111111111",
    )
    assert food is not None
    assert food["name"] == "English Cola"
    assert food["calories"] == 42 * 330 / 100
    assert food["per_100"]["calories"] == 42
    assert food["nutrition_basis"] == "100ml"
    assert food["alcohol_g"] is not None


def test_a_mismatched_serving_unit_keeps_the_per_100_values() -> None:
    food = food_source.food_from_off_row(
        {
            "code": "1111111111111",
            "product_name": "Cola",
            "serving_size": "330 ml",
            "serving_quantity": 330,
            "serving_quantity_unit": "ml",
            "nutrition": {
                "aggregated_set": {
                    "per": "100g",
                    "nutrients": {
                        "energy-kcal": {"value": 42},
                        "proteins": {"value": 1},
                        "carbohydrates": {"value": 2},
                        "fat": {"value": 3},
                    },
                }
            },
        },
        "1111111111111",
    )
    assert food is not None
    assert food["calories"] == 42
    assert food["serving"] == "100 g"


def test_a_legacy_row_uses_its_nutriments() -> None:
    food = food_source.food_from_off_row(
        _macros("Sparkling Cola", brands="Parity Beverages", code="5449000000996"),
        "5449000000996",
    )
    assert food is not None
    assert food["calories"] == 10
    assert food["brand"] == "Parity Beverages"
    assert food["source"] == "off:5449000000996"


async def test_a_copy_that_is_not_ready_refuses_lookups(real_db: Any) -> None:
    source = food_source.LocalOffFoodSource()
    assert await source.product("abc") is None
    assert await source.search("co") == []
    with pytest.raises(food_source.OffCopyNotReadyError, match="still loading"):
        await source.product("5449000000996")
    with pytest.raises(food_source.OffCopyNotReadyError, match="still loading"):
        await source.search("cola")
    assert (
        real_db.scalar("select ready from public.off_sync_state where id = 1") is False
    )


async def test_search_ranks_by_similarity_and_skips_a_short_or_odd_query(
    real_db: Any,
) -> None:
    from tests.support.off_fixtures import seed_off_products

    seed_off_products(
        real_db,
        [
            _macros("Cola", code="11111111", brands="A"),
            _macros("Sparkling Cola", code="22222222", brands="B"),
            _macros("Mineral Water", code="33333333"),
            _macros("100% Juice", code="44444444"),
            _macros("Cola", code="1234567"),
        ],
    )
    source = food_source.LocalOffFoodSource()
    hits = await source.search("cola")
    assert [hit["barcode"] for hit in hits] == ["11111111", "22222222"]
    assert await source.search("  co  ") == []
    assert await source.search("cola\x00") == []
    assert await source.search("cola\ud800") == []
    juice = await source.search("100%")
    assert [hit["barcode"] for hit in juice] == ["44444444"]
    found = await source.product("11111111")
    assert found is not None
    assert found["name"] == "Cola"


async def test_load_canned_off_reads_fixture_files_and_leaves_a_real_import(
    real_db: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from foodable_api.core import off_sync

    folder = tmp_path / "off"
    folder.mkdir()
    (folder / "notes.txt").write_text("ignore", encoding="utf-8")
    (folder / "nested").mkdir()
    body = {
        "product": _macros("From File"),
    }
    (folder / "product-12345670.json").write_text(json.dumps(body), encoding="utf-8")
    (folder / "product-88888888.json").symlink_to(folder / "product-12345670.json")
    (folder / "search.json").write_text(
        json.dumps(
            {
                "products": [
                    _macros("Spread", code="3017620422003"),
                    {"product_name": "No code"},
                ]
            }
        ),
        encoding="utf-8",
    )
    off_sync.configure("europe", None)
    await food_source.load_canned_off(folder)
    source = food_source.LocalOffFoodSource()
    found = await source.product("12345670")
    assert found is not None
    assert found["name"] == "From File"
    assert found["barcode"] == "12345670"
    spread = await source.product("3017620422003")
    assert spread is not None
    assert await source.product("88888888") is None
    assert real_db.scalar("select region from public.off_sync_state where id = 1") == (
        "europe"
    )
    assert (
        real_db.scalar("select last_full_at from public.off_sync_state where id = 1")
        is None
    )
    real_db.execute(
        "update public.off_products set product = product || %s::jsonb "
        "where code = '12345670'",
        ('{"product_name": "Changed"}',),
    )
    real_db.execute(
        "update public.off_sync_state set last_full_at = now() where id = 1"
    )
    with caplog.at_level("WARNING"):
        await food_source.load_canned_off(folder)
    assert "load_canned_off skipped: last_full_at is set" in caplog.text
    assert (
        real_db.scalar(
            "select product->>'product_name' from public.off_products "
            "where code = '12345670'"
        )
        == "Changed"
    )
    off_sync.configure("us", None)
    real_db.execute("update public.off_sync_state set last_full_at = null where id = 1")
    with pytest.raises(RuntimeError, match="missing"):
        await food_source.load_canned_off(tmp_path / "absent")
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "product-12345670.json").write_text("{", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Expecting"):
        await food_source.load_canned_off(bad)
