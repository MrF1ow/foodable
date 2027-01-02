"""The Open Food Facts copy, on a throwaway Postgres and small gzip files."""

import asyncio
import contextlib
import gzip
import json
import logging
import threading
import tracemalloc
import zlib
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from foodable_api.core import clock, food_source, off_sync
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


def _product(
    code: str,
    *tags: str,
    modified: int = 1,
    name: str = "Cola",
    schema: int | str | bool = 1003,
) -> dict[str, Any]:
    return {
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
        calls["n"] += 1
        return _response(b"no", status=500)

    with pytest.raises(SyncError):
        await off_sync.full_import("us", transport=httpx.MockTransport(answer))
    assert _field(real_db, "retry_at") == fixed + timedelta(hours=6)
    await off_sync.sync_tick(transport=httpx.MockTransport(answer))
    assert calls["n"] == 1


async def test_a_429_keeps_a_longer_retry_after(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 6, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            content=b"no",
            headers={"content-length": "2", "retry-after": "100000"},
        )

    with pytest.raises(SyncError):
        await off_sync.full_import("us", transport=httpx.MockTransport(answer))
    assert _field(real_db, "retry_at") == fixed + timedelta(hours=24)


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


async def test_a_redirect_off_open_food_facts_is_refused(real_db: RealDb) -> None:
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        if request.url.host == "static.openfoodfacts.org":
            return _response(b"", status=302, location="https://10.0.0.5/x")
        return _response(_gzip([_product("1111111111111", US)]))

    with pytest.raises(SyncError, match="redirect leaves Open Food Facts"):
        await off_sync.full_import("us", transport=httpx.MockTransport(answer))
    assert asked == ["static.openfoodfacts.org"]


async def test_a_redirect_within_open_food_facts_is_followed(real_db: RealDb) -> None:
    body = _gzip([_product("1111111111111", US)])

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("openfoodfacts-products.jsonl.gz"):
            return _response(b"", status=302, location="/data/mirror.jsonl.gz")
        return _response(body)

    summary = await off_sync.full_import("us", transport=httpx.MockTransport(answer))
    assert summary.kept == 1


def test_a_gzip_bomb_inflates_in_bounded_steps() -> None:
    packer = zlib.compressobj(9, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    zeros = bytes(1024 * 1024)
    bomb = b"".join(packer.compress(zeros) for _ in range(64)) + packer.flush()
    tracemalloc.start()
    try:
        lines = list(
            off_sync._gunzip_lines(_response(bomb), threading.Event(), "download")  # pyright: ignore[reportPrivateUsage]
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert lines == []
    assert peak < 16 * 1024 * 1024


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
