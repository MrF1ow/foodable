"""The Open Food Facts copy, on a throwaway Postgres and small gzip files."""

import asyncio
import contextlib
import gzip
import json
import logging
import threading
from collections.abc import AsyncGenerator, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

import httpx
import pytest

from foodable_api.core import clock, food_source, off_sync
from foodable_api.core.jobs import JobLockLostError
from foodable_api.core.off_sync import SyncError
from foodable_api.main import create_app
from tests.core.conftest import HOUSEHOLD_ID, RealDb, seed_household
from tests.support.app import make_settings, serving
from tests.support.off_fixtures import copy_locked, seed_off_products

AGENT = "Foodable-test"
US = "en:united-states"
FR = "en:france"


@pytest.fixture(autouse=True)
def _configured() -> None:
    off_sync.configure("us", AGENT)


@pytest.fixture(autouse=True)
def _empty_copy(real_db: RealDb) -> None:
    """The template starts with the canned products. These tests start empty."""
    real_db.execute("truncate public.off_products, public.off_import_seen")
    real_db.execute(
        "update public.off_sync_state set region = null, ready = false, "
        "delta_cursor = null, last_full_at = null, last_checked_at = null, "
        "row_count = null, last_run_at = null, last_error = null, retry_at = null "
        "where id = 1"
    )
    kept_version = getattr(off_sync, "KEPT_VERSION", None)
    if kept_version is not None:
        # A copy that keeps what the code keeps: a tick starts no extra full import.
        real_db.execute("truncate public.off_concepts")
        real_db.execute(
            "update public.off_sync_state set kept_version = %s where id = 1",
            (kept_version,),
        )


def _product(
    code: str,
    *tags: str,
    modified: int | str = 1,
    name: str = "Cola",
    schema: int | str | bool = 1003,
    ingredients: object = None,
    categories: object = None,
) -> dict[str, Any]:
    product: dict[str, Any] = {
        "code": code,
        "product_name": name,
        "brands": "Parity",
        "countries_tags": list(tags),
        "last_modified_t": modified,
        "schema_version": schema,
        "nutriments": {
            "energy-kcal_100g": 42,
            "proteins_100g": 1,
            "carbohydrates_100g": 2,
            "fat_100g": 3,
        },
    }
    if ingredients is not None:
        product["ingredients_tags"] = ingredients
    if categories is not None:
        product["categories_tags"] = categories
    return product


def _gzip(docs: list[dict[str, Any]]) -> bytes:
    raw = b"".join(json.dumps(doc).encode() + b"\n" for doc in docs)
    return gzip.compress(raw)


def _response(body: bytes, status: int = 200, **headers: str) -> httpx.Response:
    # ``content=`` marks the stream consumed, so the sync reads ``iter_raw``.
    return httpx.Response(
        status,
        headers={"content-length": str(len(body)), **headers},
        stream=httpx.ByteStream(body),
    )


def _files(**bodies: bytes) -> httpx.MockTransport:
    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        for suffix, body in bodies.items():
            if path.endswith(suffix):
                assert request.headers["user-agent"] == AGENT
                return _response(body)
        return _response(b"missing", status=404)

    return httpx.MockTransport(answer)


def _field(real: RealDb, name: str) -> Any:
    query = {
        "ready": "select ready from public.off_sync_state where id = 1",
        "region": "select region from public.off_sync_state where id = 1",
        "delta_cursor": "select delta_cursor from public.off_sync_state where id = 1",
        "last_error": "select last_error from public.off_sync_state where id = 1",
        "retry_at": "select retry_at from public.off_sync_state where id = 1",
        "last_checked_at": "select last_checked_at from public.off_sync_state where id = 1",
        "kept_version": "select kept_version from public.off_sync_state where id = 1",
    }[name]
    return real.scalar(query)


def _codes(real: RealDb) -> set[str]:
    return {row[0] for row in real.rows("select code from public.off_products")}


class _Spin(httpx.BaseTransport):
    """Holds the download open until the test releases it."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        started = self.started
        release = self.release

        class _Chunks(httpx.SyncByteStream):
            def __iter__(self) -> Any:
                started.set()
                release.wait()
                return
                yield b""

        return httpx.Response(200, headers={"content-length": "10"}, stream=_Chunks())


async def test_a_full_import_keeps_the_region_and_marks_the_copy_ready(
    real_db: RealDb,
) -> None:
    us = _product("1111111111111", US, modified=5, schema=1005)
    fr = _product("2222222222222", FR, modified=9)
    old = _product("1111111111111", US, modified=1, name="Old")
    newer = _product("1111111111111", US, modified=5, name="Kept")
    body = _gzip([us, fr, old, newer, _product("3333333333333", US, schema="nope")])
    summary = await off_sync.full_import(
        "us", transport=_files(**{"openfoodfacts-products.jsonl.gz": body})
    )
    assert summary.kept == 2
    assert summary.unknown_schema == 1
    assert summary.deleted == 0
    assert _field(real_db, "ready") is True
    assert _field(real_db, "region") == "us"
    assert _field(real_db, "delta_cursor") == 5
    assert _field(real_db, "last_error") is None
    assert _codes(real_db) == {"1111111111111", "3333333333333"}
    stored = real_db.scalar(
        "select product->>'product_name' from public.off_products where code = %s",
        ("1111111111111",),
    )
    assert stored == "Kept"


async def test_a_newer_row_replaces_an_older_one_and_an_older_one_does_not(
    real_db: RealDb,
) -> None:
    seed_off_products(
        real_db, [_product("1111111111111", US, modified=10, name="Stay")]
    )
    body = _gzip(
        [
            _product("1111111111111", US, modified=4, name="Older"),
            _product("4444444444444", US, modified=3, name="New"),
        ]
    )
    await off_sync.full_import(
        "us", transport=_files(**{"openfoodfacts-products.jsonl.gz": body})
    )
    assert (
        real_db.scalar(
            "select product->>'product_name' from public.off_products where code = %s",
            ("1111111111111",),
        )
        == "Stay"
    )
    assert "4444444444444" in _codes(real_db)


async def test_a_full_import_deletes_codes_the_dump_did_not_have(
    real_db: RealDb,
) -> None:
    seed_off_products(real_db, [_product("9999999999999", US)])
    real_db.execute("update public.off_sync_state set row_count = 1 where id = 1")
    body = _gzip([_product("1111111111111", US)])
    summary = await off_sync.full_import(
        "us", transport=_files(**{"openfoodfacts-products.jsonl.gz": body})
    )
    assert summary.deleted == 1
    assert _codes(real_db) == {"1111111111111"}


async def test_a_short_dump_keeps_the_table(real_db: RealDb) -> None:
    seed_off_products(real_db, [_product("9999999999999", US)])
    body = _gzip([_product("1111111111111", US)])

    def answer(request: httpx.Request) -> httpx.Response:
        class _Short(httpx.SyncByteStream):
            def __iter__(self) -> Any:
                yield body

        return httpx.Response(
            200,
            headers={"content-length": str(len(body) + 10)},
            stream=_Short(),
        )

    with pytest.raises(SyncError, match="short"):
        await off_sync.full_import("us", transport=httpx.MockTransport(answer))
    assert "9999999999999" in _codes(real_db)
    assert _field(real_db, "ready") is True
    assert "short" in _field(real_db, "last_error")


async def test_a_bad_gzip_trailer_keeps_the_table(real_db: RealDb) -> None:
    seed_off_products(real_db, [_product("9999999999999", US)])
    body = bytearray(_gzip([_product("1111111111111", US)]))
    body[-1] ^= 0xFF
    raw = bytes(body)
    with pytest.raises(SyncError):
        await off_sync.full_import(
            "us", transport=_files(**{"openfoodfacts-products.jsonl.gz": raw})
        )
    assert "9999999999999" in _codes(real_db)


async def test_the_eighty_percent_guard_skips_the_delete(real_db: RealDb) -> None:
    seeded = [_product(f"{index:013d}", US) for index in range(10)]
    seed_off_products(real_db, seeded)
    body = _gzip(seeded[:5])
    summary = await off_sync.full_import(
        "us", transport=_files(**{"openfoodfacts-products.jsonl.gz": body})
    )
    assert summary.deleted == 0
    assert len(_codes(real_db)) == 10
    assert _field(real_db, "last_error") == "delete skipped: saw 5 of 10"
    assert _field(real_db, "ready") is True


async def test_a_region_change_drops_products_outside_the_new_region(
    real_db: RealDb,
) -> None:
    seed_off_products(real_db, [_product("1111111111111", US)], region="us")
    off_sync.configure("europe", AGENT)
    body = _gzip([_product("2222222222222", FR), _product("1111111111111", US)])
    await off_sync.full_import(
        "europe", transport=_files(**{"openfoodfacts-products.jsonl.gz": body})
    )
    assert _codes(real_db) == {"2222222222222"}
    assert _field(real_db, "region") == "europe"
    assert _field(real_db, "ready") is True


async def test_a_zero_row_import_does_not_become_ready(real_db: RealDb) -> None:
    body = _gzip([_product("2222222222222", FR)])
    with pytest.raises(SyncError, match="kept no rows"):
        await off_sync.full_import(
            "us", transport=_files(**{"openfoodfacts-products.jsonl.gz": body})
        )
    assert _field(real_db, "ready") is False
    assert _field(real_db, "retry_at") is not None


async def test_deltas_upsert_in_region_and_delete_out_of_region(
    real_db: RealDb,
) -> None:
    seed_off_products(real_db, [_product("1111111111111", US, modified=1)])
    real_db.execute(
        "update public.off_sync_state set delta_cursor = 20, ready = true, "
        "region = 'us' where id = 1"
    )
    index = (
        b"openfoodfacts_products_1_20.json.gz\n"
        b"openfoodfacts_products_20_30.json.gz\n"
        b"not a delta\n"
    )
    delta = _gzip(
        [
            _product("4444444444444", US, modified=25, name="Added"),
            _product("1111111111111", FR, modified=25),
        ]
    )
    summary = await off_sync.apply_deltas(
        "us",
        transport=_files(
            **{
                "index.txt": index,
                "openfoodfacts_products_20_30.json.gz": delta,
            }
        ),
    )
    assert summary.files == 1
    assert summary.upserted == 1
    assert summary.deleted == 1
    assert _codes(real_db) == {"4444444444444"}
    assert _field(real_db, "delta_cursor") == 30
    assert _field(real_db, "last_checked_at") is not None
    assert _field(real_db, "last_error") is None


async def test_an_empty_copy_imports_on_the_first_tick(real_db: RealDb) -> None:
    body = _gzip([_product("1111111111111", US)])
    await off_sync.sync_tick(
        transport=_files(**{"openfoodfacts-products.jsonl.gz": body})
    )
    assert _field(real_db, "ready") is True
    assert _codes(real_db) == {"1111111111111"}


async def test_a_failed_run_waits_six_hours(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 6, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)
    calls = {"n": 0}

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".jsonl.gz"):
            calls["n"] += 1
        return _response(b"no", status=500)

    with pytest.raises(SyncError):
        await off_sync.full_import("us", transport=httpx.MockTransport(answer))
    assert _field(real_db, "retry_at") == fixed + timedelta(hours=6)
    await off_sync.sync_tick(transport=httpx.MockTransport(answer))
    assert calls["n"] == 1


@pytest.mark.parametrize(
    ("named", "hours"),
    [
        ("100000", 24),
        ("9" * 400, 24),
        ("Tue, 02 Jun 2026 02:00:00 GMT", 14),
        ("Tue, 02 Jun 2026 02:00:00 -0000", 14),
        ("Fri, 05 Jun 2026 12:00:00 GMT", 24),
        ("Mon, 01 Jun 2026 11:00:00 GMT", 6),
        ("soon", 6),
    ],
    ids=[
        "seconds",
        "very many seconds",
        "a date",
        "a date with no zone",
        "a far date",
        "a past date",
        "junk",
    ],
)
async def test_a_429_keeps_a_longer_retry_after(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch, named: str, hours: int
) -> None:
    fixed = datetime(2026, 6, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            content=b"no",
            headers={"content-length": "2", "retry-after": named},
        )

    with pytest.raises(SyncError):
        await off_sync.full_import("us", transport=httpx.MockTransport(answer))
    assert _field(real_db, "retry_at") == fixed + timedelta(hours=hours)


async def test_the_missing_barcode_log_lists_codes_only(
    real_db: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    seed_household(real_db)
    real_db.execute(
        "insert into public.foods (household_id, kind, name, normalized_name) "
        "values (%s, 'food', 'Milk', 'milk')",
        (HOUSEHOLD_ID,),
    )
    food_id = real_db.scalar(
        "select id from public.foods where household_id = %s", (HOUSEHOLD_ID,)
    )
    real_db.execute(
        "insert into public.food_barcodes (household_id, barcode, food_id) values "
        "(%s, %s, %s), (%s, %s, %s)",
        (HOUSEHOLD_ID, "012345678905", food_id, HOUSEHOLD_ID, "9999999999999", food_id),
    )
    body = _gzip([_product("0012345678905", US, name="Held")])
    with caplog.at_level(logging.INFO, logger="foodable.off_sync"):
        await off_sync.full_import(
            "us", transport=_files(**{"openfoodfacts-products.jsonl.gz": body})
        )
    line = next(r.message for r in caplog.records if "household barcodes" in r.message)
    assert "1 of 2" in line
    assert "9999999999999" in line
    assert "Milk" not in line


async def test_an_idle_tick_makes_no_request(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 6, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)
    seed_off_products(real_db, [_product("1111111111111", US)])
    real_db.execute(
        "update public.off_sync_state set last_full_at = %s, last_checked_at = %s "
        "where id = 1",
        (fixed, fixed),
    )

    def answer(request: httpx.Request) -> httpx.Response:
        raise AssertionError(request.url)

    await off_sync.sync_tick(transport=httpx.MockTransport(answer))


async def test_a_stale_cursor_imports_when_the_last_full_import_is_old(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 6, 1, 8, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)
    seed_off_products(real_db, [_product("1111111111111", US)])
    real_db.execute(
        "update public.off_sync_state set delta_cursor = 1, last_full_at = %s, "
        "last_checked_at = %s, row_count = 1 where id = 1",
        (fixed - timedelta(days=2), fixed - timedelta(hours=7)),
    )
    index = b"openfoodfacts_products_100_200.json.gz\n"
    body = _gzip([_product("1111111111111", US, modified=50)])
    await off_sync.sync_tick(
        transport=_files(
            **{"index.txt": index, "openfoodfacts-products.jsonl.gz": body}
        )
    )
    assert _field(real_db, "delta_cursor") == 50


async def test_unset_user_agent_fails_the_run(real_db: RealDb) -> None:
    off_sync.configure("us", None)
    body = _gzip([_product("1111111111111", US)])
    with pytest.raises(SyncError, match="OFF_USER_AGENT"):
        await off_sync.full_import(
            "us", transport=_files(**{"openfoodfacts-products.jsonl.gz": body})
        )
    assert "OFF_USER_AGENT" in _field(real_db, "last_error")
    assert "Foodable" not in (_field(real_db, "last_error") or "")


async def _until(event: threading.Event) -> None:
    for _ in range(200):
        if event.is_set():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the download never started")


async def test_cancel_before_the_limit_writes_nothing(real_db: RealDb) -> None:
    hold = _Spin()
    task = asyncio.create_task(off_sync.full_import("us", transport=hold))
    try:
        await _until(hold.started)
        task.cancel()
        await asyncio.sleep(0)
        hold.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        hold.release.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert _field(real_db, "last_error") is None
    assert _field(real_db, "ready") is False


async def test_the_run_stops_itself_at_its_limit_and_records_it(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The run's own limit, inside a longer outer one like the scheduler's.
    monkeypatch.setattr(off_sync, "_TIME_LIMIT", timedelta(seconds=0.3))
    hold = _Spin()
    asyncio.get_running_loop().call_later(1.0, hold.release.set)
    try:
        async with asyncio.timeout(30):
            with pytest.raises(SyncError, match="timed out after 6 h"):
                await off_sync.full_import("us", transport=hold)
    finally:
        hold.release.set()
    assert _field(real_db, "last_error") == "timed out after 6 h"
    assert _field(real_db, "retry_at") is not None
    assert _field(real_db, "ready") is False


async def test_an_outside_timeout_before_the_limit_writes_nothing(
    real_db: RealDb,
) -> None:
    # A shorter outer timeout stands for a lost lock or a shutdown: not the run's.
    hold = _Spin()
    asyncio.get_running_loop().call_later(0.6, hold.release.set)
    try:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.3):
                await off_sync.full_import("us", transport=hold)
    finally:
        hold.release.set()
    assert _field(real_db, "last_error") is None
    assert _field(real_db, "retry_at") is None


def test_the_scheduler_limit_leaves_the_run_time_to_record_its_own() -> None:
    assert off_sync.OFF_SYNC_JOB.time_limit is not None
    assert off_sync.OFF_SYNC_JOB.time_limit > off_sync._TIME_LIMIT  # pyright: ignore[reportPrivateUsage]


async def test_a_network_error_on_the_delta_index_waits_six_hours(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 6, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)
    seed_off_products(real_db, [_product("1111111111111", US)])
    real_db.execute(
        "update public.off_sync_state set last_full_at = %s, last_checked_at = %s, "
        "delta_cursor = 1 where id = 1",
        (fixed - timedelta(days=1), fixed - timedelta(hours=7)),
    )
    calls = {"n": 0}

    def refuse(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ConnectError("connection refused", request=request)

    await off_sync.sync_tick(transport=httpx.MockTransport(refuse))
    assert calls["n"] == 1
    assert _field(real_db, "retry_at") == fixed + timedelta(hours=6)
    assert _field(real_db, "last_error") == "ConnectError: connection refused"
    await off_sync.sync_tick(transport=httpx.MockTransport(refuse))
    assert calls["n"] == 1
    # apply_deltas, called on its own, records it the same way.
    real_db.execute("update public.off_sync_state set retry_at = null where id = 1")
    with pytest.raises(SyncError, match="ConnectError"):
        await off_sync.apply_deltas("us", transport=httpx.MockTransport(refuse))
    assert _field(real_db, "retry_at") == fixed + timedelta(hours=6)


async def test_a_database_error_in_an_import_waits_six_hours(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 6, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)
    monkeypatch.setattr(off_sync, "_WRITE_TIMEOUT_MS", 300)
    downloads = {"n": 0}
    body = _gzip([_product("1111111111111", US)])

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".jsonl.gz"):
            downloads["n"] += 1
        return _response(body)

    # The upsert waits on the lock until its statement times out.
    with copy_locked(real_db.owner_url):
        await off_sync.sync_tick(transport=httpx.MockTransport(answer))
    assert downloads["n"] == 1
    assert _field(real_db, "ready") is False
    assert _field(real_db, "retry_at") == fixed + timedelta(hours=6)
    assert _field(real_db, "last_error").startswith("QueryCanceled: ")
    # The copy is still empty, but the next tick waits instead of downloading again.
    await off_sync.sync_tick(transport=httpx.MockTransport(answer))
    assert downloads["n"] == 1


async def test_a_gzip_file_of_several_members_is_read_to_the_end(
    real_db: RealDb,
) -> None:
    first = _gzip([_product("1111111111111", US)])
    second = _gzip([_product("2222222222222", US), _product("3333333333333", US)])
    summary = await off_sync.full_import(
        "us",
        transport=_files(**{"openfoodfacts-products.jsonl.gz": first + second}),
    )
    assert summary.kept == 3
    assert _codes(real_db) == {"1111111111111", "2222222222222", "3333333333333"}


async def test_bytes_after_the_last_gzip_member_fail_the_run(
    real_db: RealDb,
) -> None:
    seed_off_products(real_db, [_product("9999999999999", US)])
    body = _gzip([_product("1111111111111", US)]) + b"not gzip at all"
    with pytest.raises(SyncError, match=r"zlib\.error"):
        await off_sync.full_import(
            "us", transport=_files(**{"openfoodfacts-products.jsonl.gz": body})
        )
    assert "9999999999999" in _codes(real_db)
    assert _field(real_db, "retry_at") is not None


async def test_kept_counts_each_code_once_across_batches(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ``kept`` comes from the seen-codes table, not from a set held in memory.
    monkeypatch.setattr(off_sync, "UPSERT_BATCH", 2)
    docs = [
        _product("1111111111111", US, modified=1),
        _product("2222222222222", US),
        _product("1111111111111", US, modified=2),
        _product("3333333333333", US),
        _product("2222222222222", US, modified=5),
    ]
    summary = await off_sync.full_import(
        "us", transport=_files(**{"openfoodfacts-products.jsonl.gz": _gzip(docs)})
    )
    assert summary.kept == 3
    assert real_db.scalar("select count(*) from public.off_import_seen") == 0


async def test_unreadable_lines_are_skipped_and_counted(
    real_db: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    good = json.dumps(_product("1111111111111", US)).encode()
    lines = [
        good,
        b'{"code": "2222222222222", "countries_tags": ["en:united-states"], ',
        b'{"code": "3333333333333", "countries_tags": ["en:united-states"], '
        b'"product_name": "a\\u0000b"}',
        b'{"countries_tags": ["en:united-states"]}',
    ]
    body = gzip.compress(b"\n".join(lines) + b"\n")
    with caplog.at_level(logging.WARNING, logger="foodable.off_sync"):
        summary = await off_sync.full_import(
            "us", transport=_files(**{"openfoodfacts-products.jsonl.gz": body})
        )
    assert summary.kept == 1
    assert "off-sync: skipped 3 unreadable lines" in caplog.text


async def test_a_synced_copy_answers_barcode_and_name_lookups(
    real_db: RealDb,
) -> None:
    upc = _product("0012345678905", US, name="Peanut Butter")
    body = _gzip([upc, _product("2222222222222", FR, name="Pain")])
    await off_sync.sync_tick(
        transport=_files(**{"openfoodfacts-products.jsonl.gz": body})
    )
    found = await food_source.lookup_barcode("012345678905")
    assert found is not None
    assert (found["name"], found["calories"]) == ("Peanut Butter", 42)
    assert await food_source.lookup_barcode("2222222222222") is None
    hits = await food_source.search_foods_by_name("peanut", [])
    assert [hit["barcode"] for hit in hits] == ["0012345678905"]


def test_off_key_matches_open_food_facts_zero_normalisation() -> None:
    assert food_source.off_key("012345678905") == "0012345678905"
    assert food_source.off_key("12345670") == "12345670"
    assert food_source.off_key("00000000") == "00000000"
    assert food_source.off_key("12345678901234") == "12345678901234"


async def test_only_a_production_api_schedules_the_job() -> None:
    app = create_app(make_settings())
    async with serving(app):
        names = [task.get_name() for task in app.state.scheduler._tasks]  # pyright: ignore[reportPrivateUsage]
    assert "job:off-sync" not in names
    app = create_app(make_settings(APP_ENV="production"))
    async with serving(app):
        names = [task.get_name() for task in app.state.scheduler._tasks]  # pyright: ignore[reportPrivateUsage]
    assert "job:off-sync" in names


def test_jobs_off_in_production_says_the_copy_will_not_fill(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="foodable.off_sync"):
        create_app(make_settings(APP_ENV="production", FOODABLE_JOBS="off"))
    assert (
        "off-sync: jobs are off, so the Open Food Facts copy will not fill"
        in caplog.text
    )


# ---- concepts: the taxonomy, a product's concept and the kept version ----------

TAXONOMY_PATH = "/data/taxonomies/ingredients.json"
OATS: dict[str, object] = {
    "en:cereal": {"name": {"en": "cereal"}},
    "en:oat": {"name": {"en": "oat"}, "parents": ["en:cereal"]},
    "en:oat-flakes": {"name": {"en": "oat flakes"}, "parents": ["en:oat"]},
    "en:water": {"name": {"en": "water"}},
    "en:sugar": {"name": {"en": "sugar"}},
}
PARENTS: dict[str, tuple[str, ...]] = {
    "en:cereal": (),
    "en:oat": ("en:cereal",),
    "en:oat-flakes": ("en:oat",),
    "en:gluten-free-oat-flakes": ("en:oat-flakes",),
    "en:water": (),
    "en:sugar": ("en:disaccharide",),
    "en:disaccharide": (),
    "en:sweet-mix": ("en:cereal", "en:sugar"),
}


def _taxonomy(
    entries: Mapping[str, object] | None = None, *, filler: int = 1000
) -> bytes:
    """A taxonomy file: ``filler`` plain entries (the sync refuses a small file)
    and ``entries`` on top."""
    body: dict[str, object] = {
        f"en:filler-{index}": {"name": {"en": f"filler {index}"}, "parents": []}
        for index in range(filler)
    }
    body.update(entries or {})
    return json.dumps(body).encode()


type _Answer = bytes | Callable[[], httpx.Response]


class _Seen(httpx.BaseTransport):
    """Serves the taxonomy, the dump, the delta index and the delta files by path, and
    keeps the paths it was asked for. ``taxonomy`` and ``dump`` may be changed between
    ticks."""

    def __init__(
        self,
        *,
        taxonomy: _Answer,
        dump: _Answer,
        index: bytes = b"",
        deltas: Mapping[str, bytes] | None = None,
    ) -> None:
        self.taxonomy = taxonomy
        self.dump = dump
        self.index = index
        self.deltas = deltas or {}
        self.paths: list[str] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        assert request.headers["user-agent"] == AGENT
        if path == TAXONOMY_PATH:
            return _answered(self.taxonomy)
        if path.endswith(".jsonl.gz"):
            return _answered(self.dump)
        if path.endswith("index.txt") and self.index:
            return _response(self.index)
        for name, body in self.deltas.items():
            if path.endswith(name):
                return _response(body)
        return _response(b"missing", status=404)


def _answered(answer: _Answer) -> httpx.Response:
    return answer() if callable(answer) else _response(answer)


def _stored(real: RealDb, code: str) -> tuple[dict[str, Any], int, str | None]:
    found = real.rows(
        "select product, last_modified_t, concept from public.off_products "
        "where code = %s",
        (code,),
    )
    assert len(found) == 1, code
    return found[0][0], found[0][1], found[0][2]


def _set_kept_version(real: RealDb, version: int) -> None:
    real.execute("update public.off_sync_state set kept_version = %s", (version,))


def _recent_copy(real: RealDb, now: datetime, products: list[dict[str, Any]]) -> None:
    """A ready copy whose last full import and delta check are an hour old."""
    seed_off_products(real, products)
    real.execute(
        "update public.off_sync_state set last_full_at = %s, last_checked_at = %s, "
        "delta_cursor = 10 where id = 1",
        (now - timedelta(hours=1), now - timedelta(hours=1)),
    )


OAT_FLAKES = ["en:oat-flakes", "en:oat", "en:cereal"]
CONCEPT_CASES: dict[str, tuple[object, str | None]] = {
    "the most specific tag first": (OAT_FLAKES, "en:oat-flakes"),
    "the most specific tag last": (
        ["en:cereal", "en:oat", "en:oat-flakes"],
        "en:oat-flakes",
    ),
    "an ancestor skipped on the way": (
        ["en:gluten-free-oat-flakes", "en:oat", "en:cereal"],
        "en:gluten-free-oat-flakes",
    ),
    "a tag with two parents": (
        ["en:cereal", "en:sweet-mix", "en:disaccharide", "en:sugar"],
        "en:sweet-mix",
    ),
    "one tag": (["en:oat"], "en:oat"),
    "one tag twice": (["en:oat", "en:oat"], "en:oat"),
    "a tag and its parent": (["en:oat", "en:cereal"], "en:oat"),
    "two tags with no line between them": (["en:water", "en:sugar"], None),
    "an ancestor and a stranger": (["en:oat", "en:cereal", "en:water"], None),
    "an unknown tag beside a known one": (["en:oat", "en:mystery"], None),
    "an unknown tag beside its known ancestors": (
        ["en:oat-flakes", "en:oat", "en:cereal", "xx:flocons"],
        None,
    ),
    "only an unknown tag": (["en:mystery"], None),
    "an empty tag": ([""], None),
    "no tags": ([], None),
    "no list": (None, None),
    "a string for a list": ("en:oat", None),
    "an object for a list": ({"en:oat": 1}, None),
}


@pytest.mark.parametrize(
    ("tags", "expected"), list(CONCEPT_CASES.values()), ids=list(CONCEPT_CASES)
)
def test_concept_of_names_the_one_tag_the_others_are_ancestors_of(
    tags: object, expected: str | None
) -> None:
    assert off_sync.concept_of(tags, PARENTS) == expected


@pytest.mark.parametrize(
    "extra",
    [7, None, True, 1.5, ["en:cereal"], {"a": 1}],
    ids=["an int", "null", "a bool", "a float", "a list", "an object"],
)
def test_a_tag_that_is_not_a_string_is_ignored(extra: object) -> None:
    assert off_sync.concept_of(["en:oat", extra, "en:cereal"], PARENTS) == "en:oat"
    assert off_sync.concept_of([extra], PARENTS) is None


def _within(seconds: float, call: Callable[[], object]) -> object:
    box: list[object] = []
    worker = threading.Thread(target=lambda: box.append(call()), daemon=True)
    worker.start()
    worker.join(seconds)
    assert not worker.is_alive(), "the walk through the parents never ended"
    return box[0]


def test_a_cycle_in_the_parents_ends_the_walk() -> None:
    loop = {"a": ("b",), "b": ("c",), "c": ("a",), "d": ("a",), "own": ("own",)}
    # Each of a, b and c is the others' ancestor, so none of them stands alone.
    assert _within(5, lambda: off_sync.concept_of(["a", "b", "c"], loop)) is None
    assert _within(5, lambda: off_sync.concept_of(["d", "a", "b", "c"], loop)) == "d"
    assert _within(5, lambda: off_sync.concept_of(["own"], loop)) == "own"
    assert _within(5, lambda: off_sync.concept_of(["own", "a"], loop)) is None


def test_a_list_longer_than_any_real_chain_names_no_concept() -> None:
    chain: dict[str, tuple[str, ...]] = {
        f"en:c{index}": (f"en:c{index + 1}",) for index in range(70)
    }
    chain["en:c70"] = ()
    every = [f"en:c{index}" for index in range(71)]
    assert off_sync.concept_of(every[:64], chain) == "en:c0"
    assert off_sync.concept_of(every[:65], chain) is None


# Each row: the id, the raw entry, then the concept it must become (name_en,
# folded, folded_slug, parents).
TAXONOMY_ENTRIES: dict[
    str, tuple[str, object, str | None, str, str, tuple[str, ...]]
] = {
    "a name and parents": (
        "en:rolled-oats",
        {
            "name": {"en": "Rolled Oats", "fr": "flocons"},
            "parents": ["en:oat-flakes", "en:oat-flakes", 7, ""],
        },
        "Rolled Oats",
        "rolled oat",
        "rolled oat",
        ("en:oat-flakes",),
    ),
    "a name unlike its slug": (
        "en:double-cream",
        {"name": {"en": "Heavy Cream"}},
        "Heavy Cream",
        "heavi cream",
        "double cream",
        (),
    ),
    "no English name": (
        "fr:pain-de-mie",
        {"name": {"fr": "pain de mie"}, "parents": ["en:bread"]},
        None,
        "pain de mie",
        "pain de mie",
        ("en:bread",),
    ),
    "a name that is not an object": (
        "en:name-not-dict",
        {"name": "oat", "parents": "en:cereal"},
        None,
        "name not dict",
        "name not dict",
        (),
    ),
    "a bare entry": ("en:bare", {}, None, "bare", "bare", ()),
}


@pytest.mark.parametrize(
    "entry", list(TAXONOMY_ENTRIES.values()), ids=list(TAXONOMY_ENTRIES)
)
def test_the_taxonomy_keeps_each_concept_with_its_folded_names(
    entry: tuple[str, object, str | None, str, str, tuple[str, ...]],
) -> None:
    concept_id, raw, name_en, folded, folded_slug, parents = entry
    expected = off_sync.Concept(concept_id, name_en, folded, folded_slug, parents)
    # With 999 plain entries this is the 1,000th: just enough.
    found = off_sync.parse_taxonomy(_taxonomy({concept_id: raw}, filler=999))
    assert [concept for concept in found if concept.id == concept_id] == [expected]
    assert len(found) == 1000


BAD_TAXONOMIES: dict[str, bytes] = {
    "nothing": b"",
    "not json": b"<html>sorry</html>",
    "a list": json.dumps([f"en:x{index}" for index in range(2000)]).encode(),
    "a string": b'"en:oat"',
    "null": b"null",
    "a number": b"123",
    "an empty object": b"{}",
    "a nesting that is too deep": b"[" * 200_000,
    "999 entries": _taxonomy(filler=999),
    "entries that are not objects": json.dumps(
        {f"en:x{index}": index for index in range(2000)}
    ).encode(),
    "entries with a NUL": json.dumps(
        {f"en:x{index}\u0000": {} for index in range(2000)}
    ).encode(),
}


@pytest.mark.parametrize(
    "body", list(BAD_TAXONOMIES.values()), ids=list(BAD_TAXONOMIES)
)
def test_a_taxonomy_that_is_not_enough_data_of_the_right_shape_is_refused(
    body: bytes,
) -> None:
    with pytest.raises(SyncError, match="concepts"):
        off_sync.parse_taxonomy(body)


# One entry each that Postgres cannot hold: it is dropped, and the rest of the file
# loads. A lone surrogate is what ``json.dumps`` writes as ``\ud800``, which jsonb
# refuses just as it refuses a NUL.
UNSTORABLE_ENTRIES: dict[str, dict[str, object]] = {
    "a lone surrogate in the id": {"en:bad-\ud800": {"name": {"en": "bad"}}},
    "a lone surrogate in the name": {"en:bad": {"name": {"en": "ba\ud800d"}}},
    "a lone surrogate in a parent": {
        "en:bad": {"name": {"en": "bad"}, "parents": ["en:oat", "en:oat\ud800"]}
    },
    "a NUL in the id": {"en:bad-\u0000": {"name": {"en": "bad"}}},
    "a NUL in the name": {"en:bad": {"name": {"en": "ba\u0000d"}}},
    "a NUL in a parent": {
        "en:bad": {"name": {"en": "bad"}, "parents": ["en:oat", "en:oat\u0000"]}
    },
}


@pytest.mark.parametrize(
    "bad", list(UNSTORABLE_ENTRIES.values()), ids=list(UNSTORABLE_ENTRIES)
)
async def test_an_entry_postgres_cannot_hold_is_dropped_and_the_rest_loads(
    real_db: RealDb, bad: dict[str, object]
) -> None:
    parents = await off_sync.load_concepts(
        transport=_files(**{"ingredients.json": _taxonomy({**OATS, **bad})})
    )
    # The 1,000 plain entries and the 5 good ones: the bad entry is the only one gone.
    assert len(parents) == 1005
    assert real_db.scalar("select count(*) from public.off_concepts") == 1005
    assert not [key for key in parents if key.startswith("en:bad")]
    assert (
        real_db.scalar("select count(*) from public.off_concepts where id = 'en:oat'")
        == 1
    )


# The cap on one piece of text of a taxonomy entry: its id, its English name and each
# parent. The limit itself is kept; one more is not.
EDGE = 200


def test_text_over_200_characters_is_left_out_of_a_taxonomy_entry() -> None:
    entries: dict[str, object] = {
        "k" * EDGE: {},
        "k" * (EDGE + 1): {},
        "en:name-at-the-limit": {"name": {"en": "n" * EDGE}},
        "en:name-over-the-limit": {"name": {"en": "n" * (EDGE + 1)}},
        "en:parents": {"parents": ["p" * EDGE, "q" * (EDGE + 1), "en:oat"]},
    }
    found = {
        concept.id: concept for concept in off_sync.parse_taxonomy(_taxonomy(entries))
    }
    # An id over the limit drops the entry.
    assert "k" * EDGE in found
    assert "k" * (EDGE + 1) not in found
    # A name over the limit is no name: the entry stays, with its slug.
    assert found["en:name-at-the-limit"].name_en == "n" * EDGE
    assert found["en:name-over-the-limit"].name_en is None
    assert found["en:name-over-the-limit"].folded == "name over the limit"
    # A parent over the limit is left out of the entry's parents.
    assert found["en:parents"].parents == ("p" * EDGE, "en:oat")


async def test_the_taxonomy_replaces_off_concepts_in_one_transaction(
    real_db: RealDb,
) -> None:
    real_db.execute(
        "insert into public.off_concepts (id, name_en, folded, folded_slug) "
        "values ('en:stale', 'stale', 'stale', 'stale')"
    )
    parents = await off_sync.load_concepts(
        transport=_files(**{"ingredients.json": _taxonomy(OATS)})
    )
    assert real_db.rows(
        "select id, name_en, folded, folded_slug, parents from public.off_concepts "
        "where id in ('en:stale', 'en:oat', 'en:oat-flakes') order by id"
    ) == [
        ("en:oat", "oat", "oat", "oat", ["en:cereal"]),
        ("en:oat-flakes", "oat flakes", "oat flake", "oat flake", ["en:oat"]),
    ]
    assert real_db.scalar("select count(*) from public.off_concepts") == 1005
    assert len(parents) == 1005
    assert parents["en:oat-flakes"] == ("en:oat",)
    # A failure while writing the new rows leaves the old ones: the delete goes too.
    real_db.execute(
        "alter table public.off_concepts "
        "add constraint zz_not_last check (id <> 'en:zzz-last')"
    )
    broken = _taxonomy({"en:zzz-last": {"name": {"en": "last"}}})
    with pytest.raises(SyncError):
        await off_sync.load_concepts(transport=_files(**{"ingredients.json": broken}))
    assert real_db.scalar("select count(*) from public.off_concepts") == 1005
    assert (
        real_db.scalar("select count(*) from public.off_concepts where id = 'en:oat'")
        == 1
    )


async def test_a_full_import_keeps_categories_and_sets_each_products_concept(
    real_db: RealDb,
) -> None:
    categories = ["en:cereals-and-potatoes", "en:breakfast-cereals"]
    dump = _gzip(
        [
            _product(
                "1111111111111", US, ingredients=OAT_FLAKES, categories=categories
            ),
            _product("2222222222222", US, ingredients=["en:water", "en:sugar"]),
            _product("3333333333333", US, ingredients=["en:oat", "en:mystery"]),
            _product("4444444444444", US),
            _product("5555555555555", US, ingredients="en:oat"),
        ]
    )
    summary = await off_sync.full_import(
        "us", transport=_Seen(taxonomy=_taxonomy(OATS), dump=dump)
    )
    assert summary.with_concept == 1
    concepts = dict(real_db.rows("select code, concept from public.off_products"))
    assert concepts == {
        "1111111111111": "en:oat-flakes",
        "2222222222222": None,
        "3333333333333": None,
        "4444444444444": None,
        "5555555555555": None,
    }
    first, _, _ = _stored(real_db, "1111111111111")
    assert first["categories_tags"] == categories
    assert "ingredients_tags" not in first
    assert "categories_tags" not in _stored(real_db, "4444444444444")[0]
    assert real_db.scalar("select count(*) from public.off_concepts") == 1005


async def test_a_changed_kept_version_forces_a_full_import_that_rewrites_unchanged_rows(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 6, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)
    _recent_copy(real_db, fixed, [_product("1111111111111", US, modified=10)])
    _set_kept_version(real_db, 0)
    dump = _gzip(
        [
            _product(
                "1111111111111",
                US,
                modified=10,
                ingredients=OAT_FLAKES,
                categories=["en:cereals"],
            )
        ]
    )
    seen = _Seen(taxonomy=_taxonomy(OATS), dump=dump)
    await off_sync.sync_tick(transport=seen)
    product, modified, concept = _stored(real_db, "1111111111111")
    assert (modified, concept) == (10, "en:oat-flakes")
    assert product["categories_tags"] == ["en:cereals"]
    assert _field(real_db, "kept_version") == off_sync.KEPT_VERSION
    # The version now matches, so the next tick has no dump to read.
    seen.paths.clear()
    await off_sync.sync_tick(transport=seen)
    assert not [path for path in seen.paths if path.endswith(".jsonl.gz")]


async def test_a_weekly_import_leaves_a_row_whose_last_modified_t_did_not_change(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 6, 1, 8, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)
    _recent_copy(
        real_db, fixed, [_product("1111111111111", US, modified=10, name="Stay")]
    )
    real_db.execute(
        "update public.off_sync_state set last_full_at = %s",
        (fixed - timedelta(days=8),),
    )
    real_db.execute("update public.off_products set concept = 'en:oat'")
    dump = _gzip(
        [
            _product(
                "1111111111111",
                US,
                modified=10,
                name="Changed",
                ingredients=["en:water"],
            )
        ]
    )
    await off_sync.sync_tick(transport=_Seen(taxonomy=_taxonomy(OATS), dump=dump))
    product, _, concept = _stored(real_db, "1111111111111")
    assert (product["product_name"], concept) == ("Stay", "en:oat")
    assert real_db.scalar("select last_full_at from public.off_sync_state") == fixed


class _Short(httpx.SyncByteStream):
    """A body that stops before the length it declared."""

    def __init__(self, body: bytes) -> None:
        self.body = body

    def __iter__(self) -> Any:
        yield self.body


def _ends_short(body: bytes) -> Callable[[], httpx.Response]:
    return lambda: httpx.Response(
        200, headers={"content-length": str(len(body) + 10)}, stream=_Short(body)
    )


async def test_a_rewrite_that_stops_at_the_end_keeps_the_version_and_starts_again(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 6, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)
    # Each row commits on its own, so the stop at the end leaves rows written.
    monkeypatch.setattr(off_sync, "UPSERT_BATCH", 1)
    _recent_copy(real_db, fixed, [_product("1111111111111", US, modified=10)])
    _set_kept_version(real_db, 0)
    dump = _gzip([_product("1111111111111", US, modified=10, ingredients=OAT_FLAKES)])
    seen = _Seen(taxonomy=_taxonomy(OATS), dump=_ends_short(dump))
    await off_sync.sync_tick(transport=seen)
    # The rows read before the stop were written, new keys and all, and still read.
    assert _stored(real_db, "1111111111111")[2] == "en:oat-flakes"
    assert _field(real_db, "kept_version") == 0
    assert "short" in _field(real_db, "last_error")
    assert _field(real_db, "retry_at") == fixed + timedelta(hours=6)
    # Past the wait, the next tick runs the rewrite again and finishes it.
    real_db.execute("update public.off_sync_state set retry_at = null")
    seen.paths.clear()
    seen.dump = dump
    await off_sync.sync_tick(transport=seen)
    assert _field(real_db, "kept_version") == off_sync.KEPT_VERSION
    assert any(path.endswith(".jsonl.gz") for path in seen.paths)


def _refused() -> httpx.Response:
    raise httpx.ConnectError("connection refused")


def _timed_out() -> httpx.Response:
    raise httpx.ReadTimeout("timed out")


BAD_TAXONOMY_ANSWERS: dict[str, Callable[[], httpx.Response]] = {
    "an http error": lambda: _response(b"no", status=500),
    "a json list": lambda: _response(b'["en:oat"]'),
    "too few entries": lambda: _response(_taxonomy(filler=999)),
    "not json": lambda: _response(b"<html>"),
    "a refused connection": _refused,
    "a timeout": _timed_out,
}


@pytest.mark.parametrize(
    "answer", list(BAD_TAXONOMY_ANSWERS.values()), ids=list(BAD_TAXONOMY_ANSWERS)
)
async def test_a_failed_taxonomy_stops_a_forced_rewrite_before_it_writes_a_product(
    real_db: RealDb,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answer: Callable[[], httpx.Response],
) -> None:
    fixed = datetime(2026, 6, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)
    _recent_copy(
        real_db, fixed, [_product("1111111111111", US, modified=10, name="Old")]
    )
    _set_kept_version(real_db, 0)
    real_db.execute(
        "insert into public.off_concepts (id, name_en, folded, folded_slug) "
        "values ('en:old', 'old', 'old', 'old')"
    )
    dump = _gzip(
        [
            _product(
                "1111111111111", US, modified=11, name="New", ingredients=OAT_FLAKES
            ),
            _product("2222222222222", US),
        ]
    )
    seen = _Seen(taxonomy=answer, dump=dump)
    with caplog.at_level(logging.WARNING, logger="foodable.off_sync"):
        await off_sync.sync_tick(transport=seen)
    assert seen.paths == [TAXONOMY_PATH]
    assert _codes(real_db) == {"1111111111111"}
    product, modified, concept = _stored(real_db, "1111111111111")
    assert (product["product_name"], modified, concept) == ("Old", 10, None)
    assert _field(real_db, "kept_version") == 0
    assert real_db.rows("select id from public.off_concepts") == [("en:old",)]
    assert "off-sync: concepts failed" in caplog.text
    assert _field(real_db, "last_error").startswith("concepts")
    assert _field(real_db, "retry_at") == fixed + timedelta(hours=6)


@pytest.mark.parametrize(
    "stored", [True, False], ids=["a stored taxonomy", "none stored"]
)
@pytest.mark.parametrize(
    "answer", list(BAD_TAXONOMY_ANSWERS.values()), ids=list(BAD_TAXONOMY_ANSWERS)
)
async def test_a_failed_taxonomy_does_not_stop_a_weekly_import(
    real_db: RealDb,
    caplog: pytest.LogCaptureFixture,
    answer: Callable[[], httpx.Response],
    stored: bool,
) -> None:
    if stored:
        await off_sync.load_concepts(
            transport=_files(**{"ingredients.json": _taxonomy(OATS)})
        )
    dump = _gzip([_product("1111111111111", US, ingredients=OAT_FLAKES)])
    seen = _Seen(taxonomy=answer, dump=dump)
    with caplog.at_level(logging.WARNING, logger="foodable.off_sync"):
        summary = await off_sync.full_import("us", transport=seen)
    assert summary.kept == 1
    assert _field(real_db, "ready") is True
    assert _field(real_db, "kept_version") == off_sync.KEPT_VERSION
    assert "off-sync: concepts failed" in caplog.text
    # The products take their concept from the taxonomy already stored, if any.
    expected = "en:oat-flakes" if stored else None
    assert _stored(real_db, "1111111111111")[2] == expected
    assert real_db.scalar("select count(*) from public.off_concepts") == (
        1005 if stored else 0
    )


class _RewriteFails(NamedTuple):
    """How a forced rewrite fails, and the codes it wrote before it stopped."""

    taxonomy: _Answer
    dump: _Answer
    strays: set[str]


STOPPED_DUMP = _gzip(
    [
        _product("1111111111111", US, modified=11, name="Partial"),
        _product("2222222222222", US),
    ]
)
REWRITE_FAILS: dict[str, _RewriteFails] = {
    "the taxonomy fails": _RewriteFails(
        lambda: _response(b"no", status=503), b"", set()
    ),
    "the dump fails": _RewriteFails(
        _taxonomy(OATS), lambda: _response(b"no", status=500), set()
    ),
    "the dump ends short after some rows were written": _RewriteFails(
        _taxonomy(OATS), _ends_short(STOPPED_DUMP), {"2222222222222"}
    ),
}


@pytest.mark.parametrize(
    "weekly_due",
    [False, True],
    ids=["deltas due", "deltas and the weekly import due"],
)
@pytest.mark.parametrize("case", list(REWRITE_FAILS.values()), ids=list(REWRITE_FAILS))
async def test_a_working_copy_takes_its_deltas_while_a_failed_rewrite_waits(
    real_db: RealDb,
    monkeypatch: pytest.MonkeyPatch,
    weekly_due: bool,
    case: _RewriteFails,
) -> None:
    fixed = datetime(2026, 6, 1, 8 if weekly_due else 12, tzinfo=UTC)
    now = [fixed]
    monkeypatch.setattr(clock, "wall", lambda: now[0])
    # Each row commits on its own, so a dump that stops leaves its first rows written.
    monkeypatch.setattr(off_sync, "UPSERT_BATCH", 1)
    await off_sync.load_concepts(
        transport=_files(**{"ingredients.json": _taxonomy(OATS)})
    )
    _recent_copy(
        real_db, fixed, [_product("1111111111111", US, modified=10, name="Old")]
    )
    real_db.execute(
        "update public.off_sync_state set last_checked_at = %s, delta_cursor = 20",
        (fixed - timedelta(hours=7),),
    )
    if weekly_due:
        real_db.execute(
            "update public.off_sync_state set last_full_at = %s",
            (fixed - timedelta(days=8),),
        )
    _set_kept_version(real_db, 0)
    name = "openfoodfacts_products_20_30.json.gz"
    delta = _gzip(
        [
            _product(
                "1111111111111", US, modified=25, name="Delta", ingredients=OAT_FLAKES
            )
        ]
    )
    newest = [_product("1111111111111", US, modified=40, name="Dump")]
    newest += [_product(code, US) for code in case.strays]
    seen = _Seen(
        taxonomy=case.taxonomy,
        dump=case.dump,
        index=f"{name}\n".encode(),
        deltas={name: delta},
    )
    await off_sync.sync_tick(transport=seen)
    # The delta's product is stored, with a concept from the taxonomy already stored.
    product, modified, concept = _stored(real_db, "1111111111111")
    assert (product["product_name"], modified, concept) == (
        "Delta",
        25,
        "en:oat-flakes",
    )
    assert _field(real_db, "delta_cursor") == 30
    assert _codes(real_db) == {"1111111111111"} | case.strays
    # The rewrite is still owed: its failure stays recorded, and it waits six hours.
    assert _field(real_db, "kept_version") == 0
    assert _field(real_db, "last_error")
    assert _field(real_db, "retry_at") == fixed + timedelta(hours=6)
    seen.paths.clear()
    await off_sync.sync_tick(transport=seen)
    assert seen.paths == []
    # Six hours on OFF answers, and the rewrite runs to the end and leaves the newest.
    now[0] = fixed + timedelta(hours=6)
    seen.taxonomy = _taxonomy(OATS)
    seen.dump = _gzip(newest)
    await off_sync.sync_tick(transport=seen)
    assert _field(real_db, "kept_version") == off_sync.KEPT_VERSION
    assert _field(real_db, "last_error") is None
    product, modified, _ = _stored(real_db, "1111111111111")
    assert (product["product_name"], modified) == ("Dump", 40)
    assert _codes(real_db) == {"1111111111111"} | case.strays


@pytest.mark.parametrize(
    ("index", "error", "failures"),
    [
        (b"openfoodfacts_products_10_20.json.gz\n", "HTTP 500", 1),
        (b"", "HTTP 404", 2),
    ],
    ids=["the delta check works", "the delta check fails"],
)
async def test_a_delta_check_keeps_the_wait_of_the_failed_rewrite(
    real_db: RealDb,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    index: bytes,
    error: str,
    failures: int,
) -> None:
    fixed = datetime(2026, 6, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)
    _recent_copy(real_db, fixed, [_product("1111111111111", US, modified=10)])
    real_db.execute(
        "update public.off_sync_state set last_checked_at = %s, delta_cursor = 20",
        (fixed - timedelta(hours=7),),
    )
    _set_kept_version(real_db, 0)
    seen = _Seen(
        taxonomy=_taxonomy(OATS),
        dump=lambda: _response(b"no", status=500),
        index=index,
    )
    with (
        caplog.at_level(logging.WARNING, logger="foodable.off_sync"),
        contextlib.suppress(off_sync.SyncError),
    ):
        await off_sync.sync_tick(transport=seen)
    assert seen.paths[-1] == "/data/delta/index.txt"
    assert _field(real_db, "retry_at") == fixed + timedelta(hours=6)
    assert _field(real_db, "last_error").startswith(error)
    # A check that works leaves the failure as it was written, not cleared and written
    # again, so no lost write can end the wait early.
    assert caplog.text.count("off-sync: failed") == failures


@pytest.mark.parametrize("asked", ["taxonomy", "dump"])
@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize(
    "named", ["86400", "Tue, 02 Jun 2026 12:00:00 GMT"], ids=["seconds", "a date"]
)
async def test_nothing_more_is_asked_of_off_once_it_names_a_wait(
    real_db: RealDb,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    named: str,
    asked: str,
) -> None:
    fixed = datetime(2026, 6, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)
    _recent_copy(real_db, fixed, [_product("1111111111111", US, modified=10)])
    real_db.execute(
        "update public.off_sync_state set last_checked_at = %s, delta_cursor = 20",
        (fixed - timedelta(hours=7),),
    )
    _set_kept_version(real_db, 0)

    def wait() -> httpx.Response:
        return _response(b"no", status=status, **{"retry-after": named})

    seen = _Seen(
        taxonomy=wait if asked == "taxonomy" else _taxonomy(OATS),
        dump=wait,
        index=b"openfoodfacts_products_10_20.json.gz\n",
    )
    await off_sync.sync_tick(transport=seen)
    paths = [TAXONOMY_PATH, "/data/openfoodfacts-products.jsonl.gz"]
    assert seen.paths == (paths[:1] if asked == "taxonomy" else paths)
    assert _field(real_db, "retry_at") == fixed + timedelta(days=1)


@pytest.mark.parametrize("named", ["0", "Mon, 01 Jun 2026 11:00:00 GMT"])
async def test_a_wait_that_is_already_over_holds_no_deltas_back(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch, named: str
) -> None:
    fixed = datetime(2026, 6, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)
    _recent_copy(real_db, fixed, [_product("1111111111111", US, modified=10)])
    real_db.execute(
        "update public.off_sync_state set last_checked_at = %s, delta_cursor = 20",
        (fixed - timedelta(hours=7),),
    )
    _set_kept_version(real_db, 0)
    seen = _Seen(
        taxonomy=_taxonomy(OATS),
        dump=lambda: _response(b"no", status=503, **{"retry-after": named}),
        index=b"openfoodfacts_products_10_20.json.gz\n",
    )
    await off_sync.sync_tick(transport=seen)
    assert seen.paths[-1] == "/data/delta/index.txt"
    assert _field(real_db, "retry_at") == fixed + timedelta(hours=6)


async def test_a_dump_that_runs_out_of_time_is_logged_as_the_download(
    real_db: RealDb,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(off_sync, "_TIME_LIMIT", timedelta(seconds=0.5))
    hold = _Spin()
    taxonomy = _taxonomy(OATS)

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == TAXONOMY_PATH:
            return _response(taxonomy)
        return hold.handle_request(request)

    asyncio.get_running_loop().call_later(3.0, hold.release.set)
    try:
        with (
            caplog.at_level(logging.WARNING, logger="foodable.off_sync"),
            pytest.raises(off_sync.SyncError, match="timed out"),
        ):
            await off_sync.full_import("us", transport=httpx.MockTransport(answer))
    finally:
        hold.release.set()
    assert hold.started.is_set()
    assert "off-sync: failed download: timed out after 6 h" in caplog.text


NO_DELTAS = {
    "a first install": "update public.off_sync_state set ready = false, kept_version = 0",
    "a region change": "update public.off_sync_state set region = 'europe', kept_version = 0",
    "a weekly import": "update public.off_sync_state "
    "set last_full_at = last_full_at - interval '8 days'",
}


@pytest.mark.parametrize("setup", list(NO_DELTAS.values()), ids=list(NO_DELTAS))
async def test_deltas_wait_when_a_first_install_a_region_change_or_a_weekly_import_fails(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch, setup: str
) -> None:
    fixed = datetime(2026, 6, 1, 8, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)
    _recent_copy(
        real_db, fixed, [_product("1111111111111", US, modified=10, name="Old")]
    )
    real_db.execute(
        "update public.off_sync_state set last_checked_at = %s, delta_cursor = 20",
        (fixed - timedelta(hours=7),),
    )
    real_db.execute(setup)
    kept = _field(real_db, "kept_version")
    name = "openfoodfacts_products_20_30.json.gz"
    seen = _Seen(
        taxonomy=_taxonomy(OATS),
        dump=lambda: _response(b"no", status=500),
        index=f"{name}\n".encode(),
        deltas={name: _gzip([_product("1111111111111", US, modified=25)])},
    )
    await off_sync.sync_tick(transport=seen)
    assert seen.paths == [TAXONOMY_PATH, "/data/openfoodfacts-products.jsonl.gz"]
    assert _stored(real_db, "1111111111111")[1] == 10
    assert _field(real_db, "kept_version") == kept
    assert _field(real_db, "last_error").startswith("HTTP 500")
    assert _field(real_db, "retry_at") == fixed + timedelta(hours=6)


async def test_a_lost_lock_stops_the_deltas_that_wait_on_the_rewrite(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 6, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)
    _recent_copy(
        real_db, fixed, [_product("1111111111111", US, modified=10, name="Old")]
    )
    real_db.execute(
        "update public.off_sync_state set last_checked_at = %s, delta_cursor = 20",
        (fixed - timedelta(hours=7),),
    )
    _set_kept_version(real_db, 0)
    lost = threading.Event()
    real_run = off_sync.run

    @contextlib.asynccontextmanager
    async def fenced(*args: Any, **kwargs: Any) -> AsyncGenerator[Any]:
        if lost.is_set():
            raise JobLockLostError("the lock is gone")
        async with real_run(*args, **kwargs) as tx:
            yield tx

    monkeypatch.setattr(off_sync, "run", fenced)

    def taxonomy() -> httpx.Response:
        lost.set()
        return _response(b"no", status=503)

    delta = _gzip([_product("1111111111111", US, modified=25, name="Delta")])
    seen = _Seen(
        taxonomy=taxonomy,
        dump=b"",
        index=b"openfoodfacts_products_20_30.json.gz\n",
        deltas={"openfoodfacts_products_20_30.json.gz": delta},
    )
    with pytest.raises(JobLockLostError):
        await off_sync.sync_tick(transport=seen)
    assert seen.paths == [TAXONOMY_PATH]
    monkeypatch.undo()
    assert _stored(real_db, "1111111111111")[0]["product_name"] == "Old"
    assert _field(real_db, "last_error") is None


async def test_a_delta_sets_a_concept_and_drops_the_one_off_took_away(
    real_db: RealDb,
) -> None:
    await off_sync.load_concepts(
        transport=_files(**{"ingredients.json": _taxonomy(OATS)})
    )
    seed_off_products(real_db, [_product("1111111111111", US, modified=1)])
    real_db.execute(
        "update public.off_sync_state set delta_cursor = 20, kept_version = %s",
        (off_sync.KEPT_VERSION,),
    )
    first = _gzip([_product("1111111111111", US, modified=25, ingredients=OAT_FLAKES)])
    await off_sync.apply_deltas(
        "us",
        transport=_files(
            **{
                "index.txt": b"openfoodfacts_products_20_30.json.gz\n",
                "openfoodfacts_products_20_30.json.gz": first,
            }
        ),
    )
    assert _stored(real_db, "1111111111111")[1:] == (25, "en:oat-flakes")
    # OFF later lists two ingredients that are not one thing: the concept goes.
    second = _gzip(
        [
            _product(
                "1111111111111", US, modified=35, ingredients=["en:water", "en:sugar"]
            )
        ]
    )
    await off_sync.apply_deltas(
        "us",
        transport=_files(
            **{
                "index.txt": b"openfoodfacts_products_30_40.json.gz\n",
                "openfoodfacts_products_30_40.json.gz": second,
            }
        ),
    )
    assert _stored(real_db, "1111111111111")[1:] == (35, None)


@pytest.mark.parametrize("rewrite", [True, False], ids=["a rewrite", "a weekly import"])
async def test_a_full_import_says_whether_it_rewrote_every_row(
    real_db: RealDb, caplog: pytest.LogCaptureFixture, rewrite: bool
) -> None:
    if rewrite:
        _set_kept_version(real_db, 0)
    dump = _gzip([_product("1111111111111", US, ingredients=OAT_FLAKES)])
    seen = _Seen(taxonomy=_taxonomy(OATS), dump=dump)
    with caplog.at_level(logging.INFO, logger="foodable.off_sync"):
        summary = await off_sync.full_import("us", transport=seen)
    assert summary.rewrote is rewrite
    assert summary.with_concept == 1
    (line,) = [m for m in caplog.messages if m.startswith("off-sync: full import")]
    assert line.endswith(f" rewrite={rewrite} with_concept=1")


@pytest.mark.parametrize(
    ("stored", "during", "expected"),
    [
        (0, None, 1),
        (5, None, 5),
        (0, 7, 7),
    ],
    ids=[
        "a rewrite raises it to the code's",
        "a stored one above the code's stays",
        "one raised during a rewrite stays",
    ],
)
async def test_a_full_import_never_lowers_the_kept_version(
    real_db: RealDb, stored: int, during: int | None, expected: int
) -> None:
    _set_kept_version(real_db, stored)
    assert off_sync.KEPT_VERSION == 1

    def dump() -> httpx.Response:
        if during is not None:
            _set_kept_version(real_db, during)
        return _response(_gzip([_product("1111111111111", US)]))

    await off_sync.full_import(
        "us", transport=_Seen(taxonomy=_taxonomy(OATS), dump=dump)
    )
    assert _field(real_db, "kept_version") == expected


async def test_a_reset_made_while_a_weekly_import_runs_stays_and_the_next_tick_rewrites(
    real_db: RealDb,
) -> None:
    dump = _gzip([_product("1111111111111", US)])

    def reset_while_streaming() -> httpx.Response:
        # The documented reset, run while the weekly import streams its dump.
        _set_kept_version(real_db, 0)
        return _response(dump)

    seen = _Seen(taxonomy=_taxonomy(OATS), dump=reset_while_streaming)
    await off_sync.full_import("us", transport=seen)
    assert _field(real_db, "kept_version") == 0
    seen.dump = dump
    seen.paths.clear()
    await off_sync.sync_tick(transport=seen)
    assert _field(real_db, "kept_version") == off_sync.KEPT_VERSION
    assert any(path.endswith(".jsonl.gz") for path in seen.paths)


class _Endless(httpx.SyncByteStream):
    """A body that goes on until the reader stops, counting what it gave."""

    def __init__(self) -> None:
        self.given = 0

    def __iter__(self) -> Any:
        chunk = b" " * (1024 * 1024)
        while self.given < 64 * 1024 * 1024:
            self.given += len(chunk)
            yield chunk


async def test_the_taxonomy_download_is_https_only(real_db: RealDb) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"location": "http://static.openfoodfacts.org/ingredients.json"},
        )

    with pytest.raises(SyncError, match="not https"):
        await off_sync.load_concepts(transport=httpx.MockTransport(answer))
    assert real_db.scalar("select count(*) from public.off_concepts") == 0


async def test_the_taxonomy_download_stops_at_the_size_cap(real_db: RealDb) -> None:
    cap = off_sync.MAX_TAXONOMY_BYTES
    assert cap == 16 * 1024 * 1024
    declared = httpx.Response(
        200,
        headers={"content-length": str(cap + 1)},
        stream=httpx.ByteStream(b"{}"),
    )
    with pytest.raises(SyncError, match="over 16 MiB"):
        await off_sync.load_concepts(
            transport=httpx.MockTransport(lambda request: declared)
        )
    # A body that never says how long it is, read only up to the cap.
    endless = _Endless()
    with pytest.raises(SyncError, match="over 16 MiB"):
        await off_sync.load_concepts(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, stream=endless)
            )
        )
    assert cap < endless.given <= cap + 2 * off_sync.READ_CHUNK
    assert real_db.scalar("select count(*) from public.off_concepts") == 0


async def test_a_taxonomy_that_ends_short_is_refused(real_db: RealDb) -> None:
    body = _taxonomy(OATS)

    class _Cut(httpx.SyncByteStream):
        def __iter__(self) -> Any:
            yield body[: len(body) // 2]

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-length": str(len(body))}, stream=_Cut()
        )

    with pytest.raises(SyncError, match="ended short"):
        await off_sync.load_concepts(transport=httpx.MockTransport(answer))
    assert real_db.scalar("select count(*) from public.off_concepts") == 0


async def test_the_taxonomy_download_follows_https_redirects_on_the_sync_timeout(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    timeouts: list[object] = []
    real_client = httpx.Client

    def spy(*args: Any, **kwargs: Any) -> httpx.Client:
        timeouts.append(kwargs.get("timeout"))
        return real_client(*args, **kwargs)

    monkeypatch.setattr(off_sync.httpx, "Client", spy)
    body = _taxonomy(OATS)

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.headers["user-agent"] == AGENT
        if request.url.path == TAXONOMY_PATH:
            return httpx.Response(
                302,
                headers={"location": "https://static.openfoodfacts.org/moved/i.json"},
            )
        assert request.url.path == "/moved/i.json"
        return _response(body)

    parents = await off_sync.load_concepts(transport=httpx.MockTransport(answer))
    assert len(parents) == 1005
    assert timeouts == [off_sync.HTTP_TIMEOUT]
    assert timeouts[0] is off_sync.HTTP_TIMEOUT


AWKWARD: dict[str, list[str]] = {
    "number": [
        "",
        "0",
        "-0",
        "-1",
        "007",
        " 7 ",
        "0.1",
        "1,5",
        "1e9",
        "9007199254740993",
        "NaN",
        "Infinity",
        "٣",
    ],
    "date": [
        "",
        "2026-1-5",
        "2026-02-30",
        "0002-11-04",
        "1970-01-01",
        "9999-12-31",
        "2026-12-31T23:59:60Z",
        "2026-03-08T02:30:00-08:00",
    ],
    "text": [
        "",
        " ",
        "a\nb",
        "tab\there",
        "a\u0000b",
        "👩‍👩‍👧",
        "אבג",
        "<script>",
        "'; --",
        "x" * 10000,
    ],
}
# What the taxonomy stores as the English name of an entry named with each value.
NAME_STORED: dict[str, str | None] = {
    "": None,
    " ": None,
    " 7 ": "7",
    "x" * 10000: None,
}


async def test_awkward_numbers_dates_and_text_are_data_in_a_dump_and_in_the_taxonomy(
    real_db: RealDb,
) -> None:
    values = [value for kind in AWKWARD.values() for value in kind]
    entries: dict[str, object] = dict(OATS)
    docs: list[dict[str, Any]] = []
    for index, value in enumerate(values):
        entries[f"en:awkward-{index}"] = {"name": {"en": value}, "parents": [value]}
        docs.append(
            _product(
                f"{index + 1:013d}",
                US,
                modified=value,
                ingredients=[value, "en:oat"],
                categories=[value],
            )
        )
    summary = await off_sync.full_import(
        "us", transport=_Seen(taxonomy=_taxonomy(entries), dump=_gzip(docs))
    )
    # The one value with a NUL cannot be stored, and takes its whole line with it.
    assert summary.kept == len(values) - 1
    assert summary.with_concept == 0
    for index, value in enumerate(values):
        if "\u0000" in value:
            assert f"{index + 1:013d}" not in _codes(real_db)
            assert (
                real_db.scalar(
                    "select count(*) from public.off_concepts where id = %s",
                    (f"en:awkward-{index}",),
                )
                == 0
            )
            continue
        product, modified, concept = _stored(real_db, f"{index + 1:013d}")
        # A string where OFF puts a number is no number, and a tag that is no concept
        # makes the whole list none.
        assert (modified, concept) == (0, None), repr(value)
        assert product["categories_tags"] == [value]
        name, parents = real_db.rows(
            "select name_en, parents from public.off_concepts where id = %s",
            (f"en:awkward-{index}",),
        )[0]
        assert name == NAME_STORED.get(value, value), repr(value)
        wanted = (
            []
            if value.strip() == "" or len(value) > off_sync.MAX_TAXONOMY_TEXT
            else [value]
        )
        assert parents == wanted, repr(value)
