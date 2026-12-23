"""``core/food_source``: product rows from the local copy, and the nutrition
adapter against the shapes ``apps/server/src/foods.ts`` used to read.

No test reaches Open Food Facts.
"""

import json
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from foodable_api.core import food_source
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


# A stored fallback is read as a lookup of its code reads a row.

_STORED_EGGS = {
    "product_name": "Free Range Eggs",
    "serving_size": "1 egg (50 g)",
    "serving_quantity": 50,
    "serving_quantity_unit": "g",
    "nutrition_data_per": "serving",
    "nutriments": {
        "energy-kcal_100g": 143,
        "energy-kcal_serving": 71.5,
        "proteins_100g": 12.6,
        "carbohydrates_100g": 0.7,
        "fat_100g": 9.5,
    },
}


@pytest.mark.parametrize("stored", [_STORED_EGGS, json.dumps(_STORED_EGGS)])
def test_a_stored_fallback_reads_as_the_product_the_copy_would_give(
    stored: object,
) -> None:
    row = food_source.off_fallback_row(stored, BARCODE)
    assert row is not None
    assert row["barcode"] == BARCODE
    assert row["name"] == "Free Range Eggs"
    assert row["per_100"]["calories"] == 143
    assert row["calories"] == 71.5
    assert row["quality"]["fetched_at"] == ""
    assert row == food_source.normalize_off_product(_STORED_EGGS, BARCODE, "")


def test_a_stored_fallback_that_lost_its_macros_still_reads_as_what_it_kept() -> None:
    row = food_source.off_fallback_row(
        {"product_name": "Eggs", "nutriments": {"energy-kcal_100g": 143}}, BARCODE
    )
    assert row is not None
    assert row["per_100"]["calories"] == 143
    assert row["per_100"]["protein_g"] is None


@pytest.mark.parametrize("stored", [None, 12, ["a"], "[1]", "null", "not json"])
def test_a_stored_fallback_that_is_not_an_object_reads_as_none(stored: object) -> None:
    assert food_source.off_fallback_row(stored, BARCODE) is None


def _nested(depth: int) -> list[object]:
    out: list[object] = []
    for _ in range(depth):
        out = [out]
    return out


def _with_nutriment(**nutriments: object) -> dict[str, Any]:
    return {
        "nutriments": {
            "energy-kcal_100g": 100,
            "proteins_100g": 1,
            "carbohydrates_100g": 2,
            "fat_100g": 3,
            **nutriments,
        }
    }


_UNREADABLE: dict[str, object] = {
    "an integer too big for a float": _with_nutriment(**{"energy-kcal_100g": 10**400}),
    "a number that rounds to infinity": _with_nutriment(**{"fat_100g": 1.7e308}),
    "a serving too big for a float": {**_with_nutriment(), "serving_quantity": 10**400},
    "a serving that rounds to infinity": {
        **_with_nutriment(),
        "serving_quantity": 1.7e308,
    },
    "a value too big in the aggregated set": {
        **_with_nutriment(),
        "nutrition": {
            "aggregated_set": {
                "per": "100g",
                "nutrients": {"energy-kcal": {"value": 10**400, "unit": "kcal"}},
            }
        },
    },
    "a grade nested past the stack": {
        **_with_nutriment(),
        "ecoscore_grade": _nested(5000),
    },
    "a basis nested past the stack": {
        **_with_nutriment(),
        "nutrition_data_per": _nested(5000),
    },
    "a text nested past the stack": "[" * 100_000,
    "a text whose number is too long": '{"nutriments": {"energy-kcal_100g": '
    + "1" * 5000
    + "}}",
}


@pytest.mark.parametrize("stored", _UNREADABLE.values(), ids=_UNREADABLE.keys())
def test_a_stored_fallback_that_cannot_be_read_reads_as_none(stored: object) -> None:
    assert food_source.off_fallback_row(stored, BARCODE) is None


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
    real_db.execute(
        "update public.off_sync_state set ready = false, region = null where id = 1"
    )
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


async def test_a_read_that_times_out_is_a_read_error_not_still_loading(
    real_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support.off_fixtures import copy_locked

    monkeypatch.setattr(food_source, "LOOKUP_TIMEOUT_MS", 200)
    source = food_source.LocalOffFoodSource()
    with copy_locked(real_db.owner_url):
        with pytest.raises(food_source.OffReadError) as product_err:
            await source.product("5449000000996")
        with pytest.raises(food_source.OffReadError):
            await source.search("cola")
    assert str(product_err.value) == food_source.READ_FAILED
    assert "still loading" not in food_source.READ_FAILED
    assert food_source.lookup_failure_text(product_err.value) == food_source.READ_FAILED
    assert food_source.lookup_failure_text(RuntimeError("x")) == food_source.READ_FAILED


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
