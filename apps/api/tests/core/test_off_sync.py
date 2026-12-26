"""The Open Food Facts copy, on a throwaway Postgres and small gzip files."""

import asyncio
import contextlib
import gzip
import json
import logging
import os
import re
import threading
import time
import zlib
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, NamedTuple

import httpx
import psycopg
import pytest
from fastapi import FastAPI

from foodable_api.core import clock, db, food_source, off_sync, recipe_follow
from foodable_api.core.actor import SystemActor, UserActor
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.db import run
from foodable_api.core.flags import CACHE, configure_overlay, is_enabled
from foodable_api.core.jobs import JobLockLostError
from foodable_api.core.off_sync import SyncError
from foodable_api.domains.foods import service as foods_service
from foodable_api.domains.foods.service import FoodPatch
from foodable_api.main import create_app
from tests.core.conftest import (
    HOUSEHOLD_ID,
    MEMBER_ID,
    OTHER_HOUSEHOLD_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    seed_household,
    served,
)
from tests.domains.nutrition.conftest import (
    no_failed_food_follow,  # noqa: F401  # pyright: ignore[reportUnusedImport]  # autouse: a failed food follow fails the test
)
from tests.support.app import make_settings, serving
from tests.support.off_fixtures import copy_locked, seed_off_products

AGENT = "Foodable-test"
US = "en:united-states"
FR = "en:france"


def _process_state() -> tuple[off_sync.Region, str | None]:
    """The region and User-Agent the sync is set up with in this process."""
    return off_sync.current_region(), off_sync._user_agent  # pyright: ignore[reportPrivateUsage]


@pytest.fixture(autouse=True)
def _configured() -> Iterator[None]:
    """The sync set up for these tests. Building an app sets it up again (and sets the
    flag overlay) for the whole process, so each test puts both back as it found them,
    whether it passes or not: the next file on this worker sees none of it."""
    before = _process_state()
    off_sync.configure("us", AGENT)
    try:
        yield
    finally:
        off_sync.configure(*before)
        configure_overlay({})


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


# ---- following OFF's changes onto the household's products ----------------------

CODE_ONE = "1111111111111"
CODE_TWO = "2222222222222"
FOOD_ONE = "00000000-0000-4000-8000-0000000000a1"
FOOD_TWO = "00000000-0000-4000-8000-0000000000a2"
OTHER_FOOD = "00000000-0000-4000-8000-0000000000b1"
DELTA_FILE = "openfoodfacts_products_20_30.json.gz"
SECOND_DELTA_FILE = "openfoodfacts_products_30_40.json.gz"
# What a household product holds before OFF changes: numbers and a quality block.
HELD_NUMBERS: dict[str, Any] = {
    "calories": 42.0,
    "protein_g": 1.0,
    "carbs_g": 2.0,
    "fat_g": 3.0,
}
HELD_QUALITY: dict[str, Any] = {
    "nutriscore_grade": "c",
    "nova_group": 3,
    "additives_tags": ["en:e330"],
    "allergens_tags": ["en:milk"],
    "labels_tags": ["en:organic"],
    "off_quality_fetched_at": "2026-01-01T00:00:00Z",
}
# What OFF sends after the change: four numbers (one new), a grade, a group and labels.
CHANGED_NUTRIMENTS: dict[str, Any] = {
    "energy-kcal_100g": 50,
    "proteins_100g": 1.5,
    "carbohydrates_100g": 2,
    "fat_100g": 4,
    "fiber_100g": 0.5,
}
CHANGED_QUALITY: dict[str, Any] = {
    "nutriscore_grade": "b",
    "nova_group": 4,
    "labels_tags": ["en:fair-trade"],
}
VALUE_COLUMNS = (
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
    "nutrition_source",
    "nutriscore_grade",
    "nova_group",
    "ecoscore_grade",
    "additives_tags",
    "allergens_tags",
    "traces_tags",
    "ingredients_analysis_tags",
    "labels_tags",
)


def _linked(
    real: RealDb,
    name: str,
    code: str,
    *,
    id: str,
    household: str = HOUSEHOLD_ID,
    source: str = "openfoodfacts",
    quality: bool = True,
    **columns: Any,
) -> str:
    """A household food that came from OFF's product ``code``, holding its numbers."""
    row: dict[str, Any] = {
        "id": id,
        "household_id": household,
        "kind": "food",
        "name": name,
        "normalized_name": name.lower(),
        "nutrition_source": source,
        "off_source_id": code,
        "nutrition_basis": "100g",
        **HELD_NUMBERS,
        **(HELD_QUALITY if quality else {}),
        **columns,
    }
    names = ", ".join(row)
    marks = ", ".join(["%s"] * len(row))
    real.execute(
        f"insert into public.foods ({names}) values ({marks})",  # noqa: S608 - fixed names
        tuple(row.values()),
    )
    return id


def _values(real: RealDb, food_id: str) -> dict[str, Any]:
    (row,) = real.rows(
        f"select {', '.join(VALUE_COLUMNS)} from public.foods where id = %s",  # noqa: S608 - fixed names
        (food_id,),
    )
    return {
        name: float(value) if isinstance(value, Decimal) else value
        for name, value in zip(VALUE_COLUMNS, row, strict=True)
    }


def _row(real: RealDb, food_id: str) -> str:
    """Every column of the food but its fallback, as one text, to see that the follow
    step wrote nothing. The fallback is ``refresh_off_fallbacks``'s, which runs after
    it with the switch on or off and has its own tests (``_fallback_row``)."""
    return str(
        real.scalar(
            "select (to_jsonb(f) - 'fallback_product_id' - 'fallback_off_code' "
            "- 'fallback_off')::text from public.foods f where id = %s",
            (food_id,),
        )
    )


def _follow_on(
    real: RealDb, household: str = HOUSEHOLD_ID, value: str = "true"
) -> None:
    real.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, 'off-follow', %s::jsonb) on conflict (household_id, name) "
        "do update set value = excluded.value",
        (household, value),
    )
    # a switch reaches the job within ten seconds; the test does not wait for them
    CACHE.invalidate()


def _offered(
    code: str,
    modified: int,
    nutriments: dict[str, Any] | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """An OFF product with these nutriments (or the usual four) and fields."""
    product = _product(code, US, modified=modified)
    product["nutriments"] = (
        nutriments
        if nutriments is not None
        else {
            "energy-kcal_100g": 42,
            "proteins_100g": 1,
            "carbohydrates_100g": 2,
            "fat_100g": 3,
        }
    )
    product.update(fields)
    return product


def _ready_copy(real: RealDb, products: list[dict[str, Any]]) -> None:
    """A ready copy of these products whose delta cursor is at 20."""
    seed_off_products(real, products)
    real.execute("update public.off_sync_state set delta_cursor = 20")


def _delta_files(
    products: list[dict[str, Any]], name: str = DELTA_FILE
) -> httpx.MockTransport:
    return _files(**{"index.txt": f"{name}\n".encode(), name: _gzip(products)})


async def _delta(
    products: list[dict[str, Any]], name: str = DELTA_FILE
) -> off_sync.DeltaSummary:
    return await off_sync.apply_deltas("us", transport=_delta_files(products, name))


def _counted(line: str) -> str:
    """The line without its count of fallbacks chosen again, which has its own tests
    (``fallbacks=``): what the follow step counted ends the rest."""
    return re.sub(r" fallbacks=\d+", "", line)


def _deltas_line(caplog: pytest.LogCaptureFixture) -> str:
    (line,) = [m for m in caplog.messages if m.startswith("off-sync: deltas")]
    return line


async def test_a_delta_changes_the_household_product_that_followed_off_and_not_the_edited_one(
    real_db: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    seed_household(real_db)
    _follow_on(real_db)
    followed = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE)
    edited = _linked(real_db, "Diet cola", CODE_TWO, id=FOOD_TWO, source="manual")
    held = _row(real_db, edited)
    _ready_copy(real_db, [_offered(CODE_ONE, 10), _offered(CODE_TWO, 10)])
    changed = {"nutriments": CHANGED_NUTRIMENTS, **CHANGED_QUALITY}
    with caplog.at_level(logging.INFO, logger="foodable.off_sync"):
        summary = await _delta(
            [
                _offered(CODE_ONE, 25, **changed),
                _offered(CODE_TWO, 25, **changed),
            ]
        )
    assert _values(real_db, followed) == {
        "calories": 50.0,
        "protein_g": 1.5,
        "carbs_g": 2.0,
        "fat_g": 4.0,
        "fiber_g": 0.5,
        "sugar_g": None,
        "alcohol_g": None,
        "nutrition_source": "openfoodfacts",
        "nutriscore_grade": "b",
        "nova_group": 4,
        "ecoscore_grade": None,
        # OFF sent no additives or allergens, so the household's stay
        "additives_tags": ["en:e330"],
        "allergens_tags": ["en:milk"],
        "traces_tags": None,
        "ingredients_analysis_tags": None,
        "labels_tags": ["en:fair-trade"],
    }
    assert _row(real_db, edited) == held
    # four numbers and three quality fields copied; the additives and allergens that
    # OFF no longer sends were kept
    assert (summary.followed, summary.copied, summary.skipped) == (1, 7, 2)
    assert _counted(_deltas_line(caplog)).endswith(" followed=1 copied=7 skipped=2")


async def test_every_linked_product_is_compared_so_switching_the_flag_on_catches_up(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    food = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE, quality=False)
    _ready_copy(real_db, [_offered(CODE_ONE, 10, CHANGED_NUTRIMENTS)])
    # The flag is off: a delta that does not touch the product changes nothing.
    await _delta([_offered(CODE_TWO, 25)])
    assert _values(real_db, food)["calories"] == 42.0
    _follow_on(real_db)
    # The next delta names another code, and the product still catches up.
    await _delta([_offered(CODE_TWO, 35)], SECOND_DELTA_FILE)
    assert _values(real_db, food)["calories"] == 50.0


@pytest.mark.parametrize("value", [None, "false"], ids=["no row", "switched off"])
async def test_with_off_follow_off_no_household_row_changes(
    real_db: RealDb, caplog: pytest.LogCaptureFixture, value: str | None
) -> None:
    seed_household(real_db)
    if value is not None:
        _follow_on(real_db, value=value)
    food = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE)
    held = _row(real_db, food)
    _ready_copy(real_db, [_offered(CODE_ONE, 10)])
    with caplog.at_level(logging.INFO, logger="foodable.off_sync"):
        summary = await _delta(
            [_offered(CODE_ONE, 25, CHANGED_NUTRIMENTS, **CHANGED_QUALITY)]
        )
    assert _row(real_db, food) == held
    assert (summary.followed, summary.copied, summary.skipped) == (0, 0, 0)
    assert _counted(_deltas_line(caplog)).endswith(" followed=0 copied=0 skipped=0")
    # the copy itself still took the new product
    assert _stored(real_db, CODE_ONE)[1] == 25


async def test_a_household_without_the_flag_keeps_its_product_beside_one_with_it(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    _follow_on(real_db, HOUSEHOLD_ID)
    on = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE)
    off = _linked(
        real_db, "Cola", CODE_ONE, id=OTHER_FOOD, household=OTHER_HOUSEHOLD_ID
    )
    held = _row(real_db, off)
    _ready_copy(real_db, [_offered(CODE_ONE, 10)])
    await _delta([_offered(CODE_ONE, 25, CHANGED_NUTRIMENTS, **CHANGED_QUALITY)])
    assert _values(real_db, on)["calories"] == 50.0
    assert _row(real_db, off) == held


MISSING = object()
UNUSABLE: dict[str, tuple[str, dict[str, Any]]] = {
    "null": ("protein_g", {"proteins_100g": None}),
    "missing": ("protein_g", {"proteins_100g": MISSING}),
    "negative": ("protein_g", {"proteins_100g": -1.5}),
    "text that is no number": ("protein_g", {"proteins_100g": "lots"}),
    "empty text": ("protein_g", {"proteins_100g": ""}),
    "the text Infinity": ("protein_g", {"proteins_100g": "Infinity"}),
    "a boolean": ("protein_g", {"proteins_100g": True}),
    "a list": ("protein_g", {"proteins_100g": [1.5]}),
    "an object": ("protein_g", {"proteins_100g": {"value": 1.5}}),
    "above the macro limit": ("protein_g", {"proteins_100g": 5001}),
    "above the calorie limit": ("calories", {"energy-kcal_100g": 20001}),
    "a negative calorie count": ("calories", {"energy-kcal_100g": -1}),
}


@pytest.mark.parametrize("held", list(UNUSABLE.values()), ids=list(UNUSABLE))
async def test_an_unusable_off_value_leaves_the_household_value_and_is_counted(
    real_db: RealDb, caplog: pytest.LogCaptureFixture, held: tuple[str, dict[str, Any]]
) -> None:
    key, patch = held
    seed_household(real_db)
    _follow_on(real_db)
    food = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE, quality=False)
    _ready_copy(real_db, [_offered(CODE_ONE, 10)])
    nutriments = {
        "energy-kcal_100g": 50,
        "proteins_100g": 1.5,
        "carbohydrates_100g": 2,
        "fat_100g": 4,
    }
    nutriments.update(patch)
    nutriments = {k: v for k, v in nutriments.items() if v is not MISSING}
    with caplog.at_level(logging.INFO, logger="foodable.off_sync"):
        summary = await _delta([_offered(CODE_ONE, 25, nutriments)])
    stored = _values(real_db, food)
    assert stored[key] == HELD_NUMBERS[key]
    # the usable values around it still came across
    expected = {"calories": 50.0, "protein_g": 1.5, "carbs_g": 2.0, "fat_g": 4.0}
    assert {k: stored[k] for k in expected if k != key} == {
        k: v for k, v in expected.items() if k != key
    }
    assert (summary.followed, summary.copied, summary.skipped) == (1, 2, 1)
    assert _counted(_deltas_line(caplog)).endswith(" followed=1 copied=2 skipped=1")


NUMERIC_TEXT: dict[str, tuple[str, float]] = {
    "a decimal": ("12.5", 12.5),
    "a number then its unit": ("12 g", 12.0),
    "an exponent": ("1e1", 10.0),
    "zero": ("0", 0.0),
    "a number in a string": (" 7 ", 7.0),
}


@pytest.mark.parametrize("held", list(NUMERIC_TEXT.values()), ids=list(NUMERIC_TEXT))
async def test_numeric_text_is_read_as_a_barcode_lookup_reads_it(
    real_db: RealDb, held: tuple[str, float]
) -> None:
    text, number = held
    seed_household(real_db)
    _follow_on(real_db)
    food = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE, quality=False)
    _ready_copy(real_db, [_offered(CODE_ONE, 10)])
    nutriments = {**CHANGED_NUTRIMENTS, "proteins_100g": text}
    await _delta([_offered(CODE_ONE, 25, nutriments)])
    assert _values(real_db, food)["protein_g"] == number


async def test_numbers_per_100_g_do_not_overwrite_numbers_per_100_ml(
    real_db: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    seed_household(real_db)
    _follow_on(real_db)
    # Two household drinks held per 100 ml; OFF now gives one of them per 100 g.
    per_weight = _linked(
        real_db, "Cola", CODE_ONE, id=FOOD_ONE, quality=False, nutrition_basis="100ml"
    )
    per_volume = _linked(
        real_db,
        "Cola zero",
        CODE_TWO,
        id=FOOD_TWO,
        quality=False,
        nutrition_basis="100ml",
    )
    _ready_copy(real_db, [_offered(CODE_ONE, 10), _offered(CODE_TWO, 10)])
    with caplog.at_level(logging.INFO, logger="foodable.off_sync"):
        summary = await _delta(
            [
                _offered(CODE_ONE, 25, CHANGED_NUTRIMENTS, nutrition_data_per="100g"),
                _offered(CODE_TWO, 25, CHANGED_NUTRIMENTS, nutrition_data_per="100ml"),
            ]
        )
    # the numbers per 100 g are not the household's numbers per 100 ml: kept, and counted
    assert _values(real_db, per_weight)["calories"] == 42.0
    assert _values(real_db, per_volume)["calories"] == 50.0
    assert (summary.followed, summary.copied, summary.skipped) == (1, 4, 4)
    assert _counted(_deltas_line(caplog)).endswith(" followed=1 copied=4 skipped=4")


async def test_a_quality_list_that_off_now_sends_empty_leaves_the_household_tags(
    real_db: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    seed_household(real_db)
    _follow_on(real_db)
    food = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE)
    _ready_copy(real_db, [_offered(CODE_ONE, 10)])
    with caplog.at_level(logging.INFO, logger="foodable.off_sync"):
        summary = await _delta(
            [
                _offered(
                    CODE_ONE,
                    25,
                    additives_tags=[],
                    labels_tags=[],
                    allergens_tags=None,
                    nutriscore_grade="",
                    nova_group=4,
                )
            ]
        )
    stored = _values(real_db, food)
    assert stored["additives_tags"] == ["en:e330"]
    assert stored["labels_tags"] == ["en:organic"]
    assert stored["allergens_tags"] == ["en:milk"]
    assert stored["nutriscore_grade"] == "c"
    assert stored["nova_group"] == 4
    # the group came across; the empty additives, labels, allergens and grade stayed
    assert (summary.copied, summary.skipped) == (1, 4)
    assert _counted(_deltas_line(caplog)).endswith(" followed=1 copied=1 skipped=4")


async def test_a_product_that_is_gone_from_the_copy_leaves_its_household_food_alone(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    _follow_on(real_db)
    food = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE)
    held = _row(real_db, food)
    _ready_copy(real_db, [_offered(CODE_TWO, 10)])
    summary = await _delta([_offered(CODE_TWO, 25)])
    assert _row(real_db, food) == held
    assert (summary.followed, summary.copied, summary.skipped) == (0, 0, 0)


async def test_a_twelve_digit_barcode_finds_its_zero_padded_product(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    _follow_on(real_db)
    food = _linked(real_db, "Peanut butter", "012345678905", id=FOOD_ONE)
    _ready_copy(real_db, [_offered("0012345678905", 10)])
    await _delta([_offered("0012345678905", 25, CHANGED_NUTRIMENTS)])
    assert _values(real_db, food)["calories"] == 50.0


async def test_the_recipes_are_told_of_each_changed_food_once_its_change_has_committed(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_household(real_db)
    _follow_on(real_db)
    _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE)
    _linked(real_db, "Cola zero", CODE_TWO, id=FOOD_TWO)
    _ready_copy(real_db, [_offered(CODE_ONE, 10), _offered(CODE_TWO, 10)])
    told: list[tuple[str, list[str], float | None]] = []

    async def noted(actor: object, household_id: str, food_ids: Any) -> None:
        told.append(
            (household_id, list(food_ids), _values(real_db, FOOD_ONE)["calories"])
        )

    monkeypatch.setattr(recipe_follow, "after_food_write", noted)
    # only the first product changes; the second food's own row is stored as its
    # fallback for the first time (the numbers it reads are the same), and the
    # recipes are told of it once
    await _delta([_offered(CODE_ONE, 25, CHANGED_NUTRIMENTS), _offered(CODE_TWO, 25)])
    assert told == [(HOUSEHOLD_ID, [FOOD_ONE, FOOD_TWO], 50.0)]


async def test_a_followed_food_moves_the_recipe_meals_planned_from_today(
    real_db: RealDb,
) -> None:
    """The real follower, as the system: an omelette of eggs that came from OFF, eaten
    yesterday and planned for tomorrow, then OFF raises the eggs' calories."""
    from tests.domains.kitchen.conftest import EGGS, seed_kitchen
    from tests.domains.recipes.conftest import plan_day
    from tests.domains.recipes.test_routes import (
        _eat,  # pyright: ignore[reportPrivateUsage]
        _kcal,  # pyright: ignore[reportPrivateUsage]
        _seed,  # pyright: ignore[reportPrivateUsage]
        omelette,
    )

    seed_household(real_db)
    seed_kitchen(real_db)
    _seed(real_db)
    recipe = (await omelette(real_db))["id"]
    await _eat(real_db, OWNER_ID, recipe, plan_day(-1))
    await _eat(real_db, OWNER_ID, recipe, plan_day(1))
    assert _kcal(real_db, OWNER_ID) == [170, 170]
    real_db.execute(
        "update public.foods set nutrition_source = 'openfoodfacts', "
        "off_source_id = %s where id = %s",
        (CODE_ONE, EGGS),
    )
    _follow_on(real_db)
    _ready_copy(real_db, [_offered(CODE_ONE, 10)])
    # the app that made the recipe has set the sync up again, without an agent
    off_sync.configure("us", AGENT)
    raised = {
        "energy-kcal_100g": 200,
        "proteins_100g": 12,
        "carbohydrates_100g": 1,
        "fat_100g": 10,
    }
    await _delta([_offered(CODE_ONE, 25, raised)])
    # an egg portion is 100 g: 60 kcal more, from tomorrow's meal and not yesterday's
    assert _kcal(real_db, OWNER_ID) == [170, 230]


async def test_a_followed_food_moves_the_food_items_planned_from_today(
    real_db: RealDb,
) -> None:
    """The real follower, as the system: eggs that came from OFF, logged in four
    amounts (and once beside milk) for yesterday, today and the days after, then OFF
    raises the eggs' calories. The amounts differ so the follow changes whole and
    fractional figures in one batch."""
    from tests.domains.kitchen.conftest import EGGS, MILK, seed_kitchen
    from tests.domains.recipes.conftest import plan_day
    from tests.domains.recipes.test_routes import (
        _kcal,  # pyright: ignore[reportPrivateUsage]
        _seed,  # pyright: ignore[reportPrivateUsage]
        call,
    )

    seed_household(real_db)
    seed_kitchen(real_db)
    _seed(real_db)
    meals = [  # (day, items: food, amount, unit)
        (plan_day(-1), [(EGGS, 100, "g")]),
        (plan_day(0), [(EGGS, 100, "g")]),
        (plan_day(2), [(EGGS, 25, "g")]),
        (plan_day(3), [(EGGS, 60, "g"), (MILK, 120, "ml")]),
    ]
    for day, items in meals:
        made = await call(
            real_db,
            OWNER_ID,
            "POST",
            "/api/v1/nutrition/meals",
            {
                "meal_type": "dinner",
                "logged_at": day,
                "items": [
                    {"food_id": food, "amount": amount, "unit": unit}
                    for food, amount, unit in items
                ],
            },
        )
        assert made.status_code == 201, made.text
    # 100 g of eggs is 140 kcal, 25 g is 35, 60 g is 84 and 120 ml of milk 72.
    assert _kcal(real_db, OWNER_ID) == [140, 140, 35, 156]
    real_db.execute(
        "update public.foods set nutrition_source = 'openfoodfacts', "
        "off_source_id = %s where id = %s",
        (CODE_ONE, EGGS),
    )
    _follow_on(real_db)
    _ready_copy(real_db, [_offered(CODE_ONE, 10)])
    off_sync.configure("us", AGENT)
    raised = {
        "energy-kcal_100g": 200,
        "proteins_100g": 12,
        "carbohydrates_100g": 1,
        "fat_100g": 10,
    }
    await _delta([_offered(CODE_ONE, 25, raised)])
    # Each item from today takes the new number (and its meal moves by it);
    # yesterday's stays as logged.
    assert _kcal(real_db, OWNER_ID) == [140, 200, 50, 192]
    assert real_db.rows(
        "select i.calories::float8 from public.meal_items i join public.meals m "
        "on m.id = i.meal_id where i.food_id = %s order by m.logged_at",
        (EGGS,),
    ) == [(140.0,), (200.0,), (50.0,), (120.0,)]


def _realistic_product(
    modified: int, nutriments: Mapping[str, Any] | None = None, **fields: Any
) -> dict[str, Any]:
    """A product as OFF sends it: numbers per serving and per 100 g with long
    decimals, the nutrient levels and every quality field."""
    return _offered(
        "3017620422003",
        modified,
        {
            "energy-kcal_100g": 539.2857142857143,
            "energy-kcal_serving": 80.89285714285714,
            "proteins_100g": 6.3,
            "proteins_serving": 0.945,
            "carbohydrates_100g": 57.5,
            "carbohydrates_serving": 8.625,
            "fat_100g": 30.9,
            "fat_serving": 4.635,
            "fiber_100g": 3.4285714285714284,
            "sugars_100g": 56.3,
            "saturated-fat_100g": 10.6,
            **(nutriments or {}),
        },
        **{
            "product_name": "Hazelnut spread",
            "brands": "Brandy, Other",
            "serving_size": "15 g",
            "serving_quantity": 15,
            "serving_quantity_unit": "g",
            "nutrient_levels": {"fat": "high", "sugars": "high", "salt": "low"},
            "nutriscore_grade": "e",
            "nova_group": 4,
            "ecoscore_grade": "d",
            "additives_tags": ["en:e322", "en:e322i"],
            "allergens_tags": ["en:milk", "en:nuts", "en:soybeans"],
            "traces_tags": ["en:gluten"],
            "ingredients_analysis_tags": ["en:palm-oil", "en:non-vegan"],
            "labels_tags": ["en:green-dot"],
            "categories_tags": ["en:spreads"],
            **fields,
        },
    )


async def test_a_pass_over_a_product_that_did_not_change_writes_nothing_to_the_food_made_from_it(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_household(real_db)
    _follow_on(real_db)
    _ready_copy(real_db, [])
    told: list[list[str]] = []

    async def noted(actor: object, household_id: str, food_ids: Any) -> None:
        told.append(list(food_ids))

    monkeypatch.setattr(recipe_follow, "after_food_write", noted)
    await _delta([_realistic_product(25)])
    # a person scans it: the barcode path makes the food from the copy
    async with run(UserActor(OWNER_ID, HOUSEHOLD_ID)) as tx:
        food = await foods_service.find_or_create_food_by_barcode(
            foods_service.store_of(tx), HOUSEHOLD_ID, "3017620422003"
        )
    assert (food.nutrition_source, food.off_source_id) == (
        "openfoodfacts",
        "3017620422003",
    )
    made = _row(real_db, food.id)
    # OFF sends the same product again: only its modified time has moved
    again = await _delta([_realistic_product(35)], SECOND_DELTA_FILE)
    assert (again.followed, again.copied, again.skipped) == (0, 0, 0)
    assert _row(real_db, food.id) == made
    # the food's own row is stored as its fallback the first time a file is seen with
    # it: the numbers it reads are the same, and the recipes are told once
    assert told == [[food.id]]
    # the pass does look at this food: a change of the product is copied
    changed = await _delta(
        [_realistic_product(45, {"energy-kcal_100g": 600}, nutriscore_grade="d")],
        "openfoodfacts_products_40_50.json.gz",
    )
    assert changed.followed == 1
    assert told == [[food.id], [food.id]]
    assert _values(real_db, food.id)["calories"] == 600.0


async def test_a_full_import_follows_the_products_it_wrote(
    real_db: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    seed_household(real_db)
    _follow_on(real_db)
    food = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE, quality=False)
    dump = _gzip([_offered(CODE_ONE, 10, CHANGED_NUTRIMENTS)])
    with caplog.at_level(logging.INFO, logger="foodable.off_sync"):
        summary = await off_sync.full_import(
            "us", transport=_Seen(taxonomy=_taxonomy(OATS), dump=dump)
        )
    assert _values(real_db, food)["calories"] == 50.0
    assert (summary.followed, summary.copied, summary.skipped) == (1, 4, 0)
    (line,) = [m for m in caplog.messages if m.startswith("off-sync: full import")]
    assert " followed=1 copied=4 skipped=0 rewrite=" in _counted(line)


class _FollowFails:
    """Makes the follow step's food write fail from its ``after``th call on."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, after: int = 0) -> None:
        self.calls = 0
        self.broken = True
        real_save = foods_service.save_food

        async def save(store: Any, food: Any) -> Any:
            self.calls += 1
            if self.broken and self.calls > after:
                raise RuntimeError("the food write fails")
            return await real_save(store, food)

        monkeypatch.setattr(foods_service, "save_food", save)


async def test_a_failed_follow_rolls_back_with_the_cursor_and_the_next_tick_catches_up(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 6, 1, 12, tzinfo=UTC)
    now = [fixed]
    monkeypatch.setattr(clock, "wall", lambda: now[0])
    seed_household(real_db)
    _follow_on(real_db)
    first = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE)
    second = _linked(real_db, "Cola zero", CODE_TWO, id=FOOD_TWO)
    held = (_row(real_db, first), _row(real_db, second))
    _recent_copy(real_db, fixed, [_offered(CODE_ONE, 10), _offered(CODE_TWO, 10)])
    real_db.execute(
        "update public.off_sync_state set last_checked_at = %s, delta_cursor = 20",
        (fixed - timedelta(hours=7),),
    )
    changed = [
        _offered(CODE_ONE, 25, CHANGED_NUTRIMENTS),
        _offered(CODE_TWO, 25, CHANGED_NUTRIMENTS),
    ]
    seen = _Seen(
        taxonomy=_taxonomy(OATS),
        dump=b"",
        index=f"{DELTA_FILE}\n".encode(),
        deltas={DELTA_FILE: _gzip(changed)},
    )
    # the second food's write fails after the first one's has been made
    failing = _FollowFails(monkeypatch, after=1)
    await off_sync.sync_tick(transport=seen)
    assert failing.calls == 2
    # the follow and the cursor rolled back together; the file's products stay
    assert (_row(real_db, first), _row(real_db, second)) == held
    assert _field(real_db, "delta_cursor") == 20
    assert _stored(real_db, CODE_ONE)[1] == 25
    assert "RuntimeError: the food write fails" in _field(real_db, "last_error")
    assert _field(real_db, "retry_at") == fixed + timedelta(hours=6)
    # it waits like any failed run: nothing more is asked of OFF
    now[0] = fixed + timedelta(hours=1)
    seen.paths.clear()
    await off_sync.sync_tick(transport=seen)
    assert seen.paths == []
    # six hours on the file is read again, its products write nothing, and the
    # follow compares the rows as they are
    failing.broken = False
    now[0] = fixed + timedelta(hours=6)
    await off_sync.sync_tick(transport=seen)
    assert seen.paths == ["/data/delta/index.txt", f"/data/delta/{DELTA_FILE}"]
    assert _values(real_db, first)["calories"] == 50.0
    assert _values(real_db, second)["calories"] == 50.0
    assert _field(real_db, "delta_cursor") == 30
    assert _field(real_db, "last_error") is None


async def test_a_failed_follow_after_a_full_import_keeps_the_state_and_the_dump_waits(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = datetime(2026, 6, 1, 12, tzinfo=UTC)
    now = [fixed]
    monkeypatch.setattr(clock, "wall", lambda: now[0])
    seed_household(real_db)
    _follow_on(real_db)
    food = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE, quality=False)
    held = _row(real_db, food)
    seen = _Seen(
        taxonomy=_taxonomy(OATS),
        dump=_gzip([_offered(CODE_ONE, 10, CHANGED_NUTRIMENTS)]),
    )
    failing = _FollowFails(monkeypatch)
    await off_sync.sync_tick(transport=seen)
    # the products are written, but the copy is not ready: its state rolled back
    assert _stored(real_db, CODE_ONE)[1] == 10
    assert _field(real_db, "ready") is False
    assert real_db.scalar("select last_full_at from public.off_sync_state") is None
    assert _row(real_db, food) == held
    assert "RuntimeError" in _field(real_db, "last_error")
    assert _field(real_db, "retry_at") == fixed + timedelta(hours=6)
    # the 14 GB dump is not asked for again before the recorded wait is over
    seen.paths.clear()
    now[0] = fixed + timedelta(hours=5, minutes=59)
    await off_sync.sync_tick(transport=seen)
    assert seen.paths == []
    failing.broken = False
    now[0] = fixed + timedelta(hours=6)
    await off_sync.sync_tick(transport=seen)
    assert any(path.endswith(".jsonl.gz") for path in seen.paths)
    assert _field(real_db, "ready") is True
    assert _values(real_db, food)["calories"] == 50.0


# ---- the copy never goes back: a rewrite keeps a row that is newer than the dump's ----

# What a food holds after it followed a delta file that took the product to 30.
NEWER_NUMBERS: dict[str, Any] = {
    "calories": 50.0,
    "protein_g": 1.5,
    "carbs_g": 2.0,
    "fat_g": 4.0,
    "fiber_g": 0.5,
}
# The dump is older than that file: the same product at 10, with the old numbers.
OLDER_DUMP = _gzip([_offered(CODE_ONE, 10)])
FIRST_FILE = "openfoodfacts_products_10_20.json.gz"
THIRD_FILE = "openfoodfacts_products_40_50.json.gz"
CODE_THREE = "3333333333333"


def _ahead_of_the_dump(
    real: RealDb, *, rewrite_owed: bool, held: dict[str, Any] | None = None
) -> str:
    """A food that follows OFF, beside a copy a delta file took to 30 (cursor at 30),
    which the older dump served by these tests holds at 10."""
    seed_household(real)
    _follow_on(real)
    food = _linked(real, "Cola", CODE_ONE, id=FOOD_ONE, quality=False, **(held or {}))
    _ready_copy(real, [_offered(CODE_ONE, 30, CHANGED_NUTRIMENTS)])
    real.execute("update public.off_sync_state set delta_cursor = 30")
    if rewrite_owed:
        _set_kept_version(real, 0)
    return food


async def test_a_forced_rewrite_leaves_the_row_a_delta_file_took_past_the_dump_and_the_food_made_from_it(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    food = _ahead_of_the_dump(real_db, rewrite_owed=True, held=NEWER_NUMBERS)
    held = _row(real_db, food)
    saved = _saves_of(monkeypatch)
    summary = await off_sync.full_import(
        "us", transport=_Seen(taxonomy=_taxonomy(OATS), dump=OLDER_DUMP)
    )
    assert summary.rewrote
    assert _field(real_db, "kept_version") == off_sync.KEPT_VERSION
    # the dump holds the product as it was at 10: the copy stays at the file's version
    product, modified, _ = _stored(real_db, CODE_ONE)
    assert (modified, product["nutriments"]["energy-kcal_100g"]) == (30, 50)
    # and the food, compared with that row, has nothing to take
    assert (summary.followed, summary.copied, summary.skipped) == (0, 0, 0)
    assert saved == []
    assert _row(real_db, food) == held


async def test_a_forced_rewrite_follows_a_food_from_the_row_it_kept_not_the_older_one_in_the_dump(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the food still holds the numbers of the version at 10, which the dump also has
    food = _ahead_of_the_dump(real_db, rewrite_owed=True)
    saved = _saves_of(monkeypatch)
    summary = await off_sync.full_import(
        "us", transport=_Seen(taxonomy=_taxonomy(OATS), dump=OLDER_DUMP)
    )
    assert summary.rewrote
    assert _stored(real_db, CODE_ONE)[1] == 30
    assert (summary.followed, summary.copied, summary.skipped) == (1, 4, 0)
    assert saved == [food]
    assert _values(real_db, food)["calories"] == 50.0


async def test_a_forced_rewrite_leaves_a_food_and_the_recipe_meal_planned_from_it_at_the_numbers_a_delta_file_brought(
    real_db: RealDb,
) -> None:
    """The real follower, as the system, through the tick that runs the rewrite: an
    omelette of eggs that came from OFF, eaten yesterday and planned for tomorrow,
    after a delta file raised the eggs' calories. The dump is older than that file."""
    from tests.domains.kitchen.conftest import EGGS, seed_kitchen
    from tests.domains.recipes.conftest import plan_day
    from tests.domains.recipes.test_routes import (
        _eat,  # pyright: ignore[reportPrivateUsage]
        _kcal,  # pyright: ignore[reportPrivateUsage]
        _seed,  # pyright: ignore[reportPrivateUsage]
        omelette,
    )

    seed_household(real_db)
    seed_kitchen(real_db)
    _seed(real_db)
    recipe = (await omelette(real_db))["id"]
    await _eat(real_db, OWNER_ID, recipe, plan_day(-1))
    await _eat(real_db, OWNER_ID, recipe, plan_day(1))
    real_db.execute(
        "update public.foods set nutrition_source = 'openfoodfacts', "
        "off_source_id = %s where id = %s",
        (CODE_ONE, EGGS),
    )
    _follow_on(real_db)
    _ready_copy(real_db, [_offered(CODE_ONE, 10)])
    # the app that made the recipe has set the sync up again, without an agent
    off_sync.configure("us", AGENT)
    raised = {
        "energy-kcal_100g": 200,
        "proteins_100g": 12,
        "carbohydrates_100g": 1,
        "fat_100g": 10,
    }
    await _delta([_offered(CODE_ONE, 25, raised)])
    # an egg portion is 100 g: 60 kcal more, from tomorrow's meal and not yesterday's
    assert _values(real_db, EGGS)["calories"] == 200.0
    assert _kcal(real_db, OWNER_ID) == [170, 230]
    # the rewrite is owed, and the dump holds the product as it was at 10, with
    # other numbers than the file's and than the eggs'
    _set_kept_version(real_db, 0)
    older = {
        "energy-kcal_100g": 120,
        "proteins_100g": 9,
        "carbohydrates_100g": 3,
        "fat_100g": 7,
    }
    seen = _Seen(
        taxonomy=_taxonomy(OATS),
        dump=_gzip([_offered(CODE_ONE, 10, older)]),
        index=f"{FIRST_FILE}\n".encode(),
        deltas={FIRST_FILE: _gzip([_offered(CODE_ONE, 18, raised)])},
    )
    await off_sync.sync_tick(transport=seen)
    # the rewrite ran, and the copy stays at the file's version
    assert any(path.endswith(".jsonl.gz") for path in seen.paths)
    assert _field(real_db, "kept_version") == off_sync.KEPT_VERSION
    product, modified, _ = _stored(real_db, CODE_ONE)
    assert (modified, product["nutriments"]["energy-kcal_100g"]) == (25, 200)
    # so the eggs and the meal planned from them still hold the file's numbers
    assert (_values(real_db, EGGS)["calories"], _kcal(real_db, OWNER_ID)) == (
        200.0,
        [170, 230],
    )
    # the next delta check reads a file older than the copy's row: nothing is written
    seen.paths.clear()
    await off_sync.sync_tick(transport=seen)
    assert seen.paths == ["/data/delta/index.txt", f"/data/delta/{FIRST_FILE}"]
    assert _stored(real_db, CODE_ONE)[1] == 25
    assert (_values(real_db, EGGS)["calories"], _kcal(real_db, OWNER_ID)) == (
        200.0,
        [170, 230],
    )


async def test_a_weekly_import_follows_a_copy_that_a_delta_file_took_past_the_dump(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    food = _ahead_of_the_dump(real_db, rewrite_owed=False)
    saved = _saves_of(monkeypatch)
    summary = await off_sync.full_import(
        "us", transport=_Seen(taxonomy=_taxonomy(OATS), dump=OLDER_DUMP)
    )
    # a weekly import writes only what is newer, so the copy is not behind
    assert not summary.rewrote
    assert _stored(real_db, CODE_ONE)[1] == 30
    assert (summary.followed, summary.copied, summary.skipped) == (1, 4, 0)
    assert saved == [food]
    assert _values(real_db, food)["calories"] == 50.0


async def test_a_rewrite_that_stops_half_way_leaves_the_newer_rows_and_the_deltas_that_run_while_it_waits_follow(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [datetime(2026, 6, 1, 12, tzinfo=UTC)]
    monkeypatch.setattr(clock, "wall", lambda: now[0])
    # Each row commits on its own, so a dump that stops at its end leaves its rows.
    monkeypatch.setattr(off_sync, "UPSERT_BATCH", 1)
    food = _ahead_of_the_dump(real_db, rewrite_owed=True, held=NEWER_NUMBERS)
    real_db.execute(
        "update public.off_sync_state set last_checked_at = %s",
        (now[0] - timedelta(hours=7),),
    )
    saved = _saves_of(monkeypatch)
    # the dump's version of the product: other categories, and one known ingredient
    dump = _gzip(
        [
            _offered(
                CODE_ONE,
                10,
                categories_tags=["en:old"],
                ingredients_tags=["en:oat"],
            )
        ]
    )
    # the file after the cursor takes the product on, with other categories and a
    # concept of its own
    newest = {**CHANGED_NUTRIMENTS, "energy-kcal_100g": 60}
    seen = _Seen(
        taxonomy=_taxonomy(OATS),
        dump=_ends_short(dump),
        index=f"{SECOND_DELTA_FILE}\n".encode(),
        deltas={
            SECOND_DELTA_FILE: _gzip(
                [
                    _offered(
                        CODE_ONE,
                        35,
                        newest,
                        categories_tags=["en:new"],
                        ingredients_tags=["en:water"],
                    )
                ]
            )
        },
    )
    await off_sync.sync_tick(transport=seen)
    # the rewrite stopped and is still owed; the copy took the file after it
    assert _field(real_db, "kept_version") == 0
    assert "short" in _field(real_db, "last_error")
    assert _field(real_db, "delta_cursor") == 40
    product, modified, concept = _stored(real_db, CODE_ONE)
    assert (modified, concept) == (35, "en:water")
    # and the food follows that file, though the rewrite is owed
    assert saved == [food]
    assert _values(real_db, food)["calories"] == 60.0
    # six hours on the rewrite runs again, to its end, over the row it left
    now[0] += timedelta(hours=6)
    seen.dump = dump
    await off_sync.sync_tick(transport=seen)
    assert _field(real_db, "kept_version") == off_sync.KEPT_VERSION
    product, modified, concept = _stored(real_db, CODE_ONE)
    assert (modified, concept, product["categories_tags"]) == (
        35,
        "en:water",
        ["en:new"],
    )
    assert product["nutriments"]["energy-kcal_100g"] == 60
    assert saved == [food]
    assert _values(real_db, food)["calories"] == 60.0


@pytest.mark.parametrize(
    "shape",
    ["a newer product of another code in the dump", "a dump older than every file"],
)
async def test_a_product_the_dump_holds_older_than_the_file_that_changed_it_keeps_the_files_numbers(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    """A dump that is not one snapshot (a long export of a live database), or one
    older than every file the index lists, puts its cursor where the file that
    changed the product is never read again. The copy must not need that file."""
    food = _ahead_of_the_dump(real_db, rewrite_owed=True, held=NEWER_NUMBERS)
    saved = _saves_of(monkeypatch)
    if shape.startswith("a newer product"):
        # the product at 10 beside another at 35: the cursor ends past the file 20_30
        dump = _gzip([_offered(CODE_ONE, 10), _offered(CODE_TWO, 35)])
        later = "openfoodfacts_products_35_45.json.gz"
        index = f"{DELTA_FILE}\n{later}\n"
        deltas = {
            DELTA_FILE: _gzip([_offered(CODE_ONE, 30, CHANGED_NUTRIMENTS)]),
            later: _gzip([_offered(CODE_TWO, 40)]),
        }
    else:
        # the oldest file the index lists starts after the dump's newest product
        dump = OLDER_DUMP
        later = THIRD_FILE
        index = f"{later}\n"
        deltas = {later: _gzip([_offered(CODE_TWO, 45)])}
    seen = _Seen(
        taxonomy=_taxonomy(OATS),
        dump=dump,
        index=index.encode(),
        deltas=deltas,
    )
    await off_sync.full_import("us", transport=seen)
    assert _stored(real_db, CODE_ONE)[1] == 30
    assert _values(real_db, food)["calories"] == 50.0
    # the first delta check reads only the later file, which does not bring it back
    summary = await off_sync.apply_deltas("us", transport=seen)
    assert summary.files == 1
    product, modified, _ = _stored(real_db, CODE_ONE)
    assert (modified, product["nutriments"]["energy-kcal_100g"]) == (30, 50)
    assert _values(real_db, food)["calories"] == 50.0
    assert saved == []


async def test_a_rewrite_brings_back_no_field_that_off_dropped_from_a_newer_row(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OFF sends numbers in ``nutriments`` or in ``nutrition``, and ``nutrition`` is
    read first. The newer row has only ``nutriments``; the older dump has both."""
    food = _ahead_of_the_dump(real_db, rewrite_owed=True, held=NEWER_NUMBERS)
    held = _row(real_db, food)
    saved = _saves_of(monkeypatch)
    old = {
        "energy-kcal": {"value": 42, "unit": "kcal"},
        "proteins": {"value": 1, "unit": "g"},
        "carbohydrates": {"value": 2, "unit": "g"},
        "fat": {"value": 3, "unit": "g"},
    }
    dump = _gzip(
        [
            _offered(
                CODE_ONE,
                10,
                nutrition={"aggregated_set": {"per": "100g", "nutrients": old}},
                categories_tags=["en:cereals"],
            )
        ]
    )
    summary = await off_sync.full_import(
        "us", transport=_Seen(taxonomy=_taxonomy(OATS), dump=dump)
    )
    assert summary.rewrote
    product, modified, _ = _stored(real_db, CODE_ONE)
    assert modified == 30
    assert "nutrition" not in product
    assert product["categories_tags"] == ["en:cereals"]
    assert saved == []
    assert _row(real_db, food) == held


async def test_a_rewrite_takes_from_the_dump_only_what_a_newer_row_lacks_and_keeps_the_rest(
    real_db: RealDb,
) -> None:
    # a row the older release wrote: newer than the dump, with no categories or concept
    seed_off_products(
        real_db,
        [
            _offered(
                CODE_ONE, 30, CHANGED_NUTRIMENTS, product_name="Stored", nova_group=4
            ),
            # a row this release wrote: it has both
            _offered(
                CODE_TWO,
                30,
                CHANGED_NUTRIMENTS,
                product_name="Stored two",
                categories_tags=["en:own"],
            ),
            # a row older than the dump's: the dump replaces it whole
            _offered(CODE_THREE, 5, product_name="Old three"),
        ],
    )
    real_db.execute(
        "update public.off_products set concept = 'en:oat' where code = %s", (CODE_TWO,)
    )
    _set_kept_version(real_db, 0)
    before = {code: _stored(real_db, code) for code in (CODE_ONE, CODE_TWO)}
    dump = _gzip(
        [
            _offered(
                CODE_ONE,
                10,
                product_name="Dump",
                nova_group=2,
                categories_tags=["en:cereals"],
                ingredients_tags=OAT_FLAKES,
            ),
            _offered(
                CODE_TWO,
                10,
                product_name="Dump two",
                categories_tags=["en:dump"],
                ingredients_tags=OAT_FLAKES,
            ),
            _offered(
                CODE_THREE,
                10,
                product_name="Dump three",
                categories_tags=["en:cereals"],
                ingredients_tags=OAT_FLAKES,
            ),
        ]
    )
    seen = _Seen(taxonomy=_taxonomy(OATS), dump=dump)
    await off_sync.full_import("us", transport=seen)
    # the older release's row: its categories and concept from the dump, the rest its own
    product, modified, concept = _stored(real_db, CODE_ONE)
    assert product == {**before[CODE_ONE][0], "categories_tags": ["en:cereals"]}
    assert (modified, concept) == (30, "en:oat-flakes")
    # this release's row has them: nothing from the dump
    assert _stored(real_db, CODE_TWO) == (before[CODE_TWO][0], 30, "en:oat")
    # the older row is replaced whole
    product, modified, concept = _stored(real_db, CODE_THREE)
    assert (product["product_name"], modified, concept) == (
        "Dump three",
        10,
        "en:oat-flakes",
    )
    assert product["categories_tags"] == ["en:cereals"]
    # a rewrite that runs again over its own rows changes none of them
    after = {code: _stored(real_db, code) for code in (CODE_ONE, CODE_TWO, CODE_THREE)}
    _set_kept_version(real_db, 0)
    await off_sync.full_import("us", transport=seen)
    assert {
        code: _stored(real_db, code) for code in (CODE_ONE, CODE_TWO, CODE_THREE)
    } == after


async def test_a_rewrite_replaces_a_row_at_the_same_version_whole(
    real_db: RealDb,
) -> None:
    """The version of what the copy keeps changed, not the product: a row at the dump's
    own version takes everything from the dump, a field and a concept it no longer has
    included."""
    seed_off_products(
        real_db,
        [
            _offered(
                CODE_ONE,
                10,
                product_name="Old shape",
                nova_group=1,
                labels_tags=["en:old"],
            )
        ],
    )
    real_db.execute(
        "update public.off_products set concept = 'en:water' where code = %s",
        (CODE_ONE,),
    )
    _set_kept_version(real_db, 0)
    dump = _gzip(
        [
            _offered(
                CODE_ONE,
                10,
                product_name="New shape",
                ingredients_tags=["en:oat", "en:water"],
            )
        ]
    )
    await off_sync.full_import(
        "us", transport=_Seen(taxonomy=_taxonomy(OATS), dump=dump)
    )
    product, modified, concept = _stored(real_db, CODE_ONE)
    assert (product["product_name"], modified, concept) == ("New shape", 10, None)
    assert "nova_group" not in product
    assert "labels_tags" not in product


@pytest.mark.parametrize(
    "stored", ["null", "[1, 2]", "7", '"text"'], ids=["null", "list", "number", "text"]
)
async def test_a_newer_row_whose_document_is_no_object_is_replaced_by_the_dumps(
    real_db: RealDb, stored: str
) -> None:
    real_db.execute(
        "insert into public.off_products (code, product, last_modified_t) "
        "values (%s, %s::jsonb, 30)",
        (CODE_ONE, stored),
    )
    _set_kept_version(real_db, 0)
    await off_sync.full_import(
        "us", transport=_Seen(taxonomy=_taxonomy(OATS), dump=OLDER_DUMP)
    )
    product, modified, _ = _stored(real_db, CODE_ONE)
    assert (modified, product["nutriments"]["energy-kcal_100g"]) == (10, 42)


@pytest.mark.parametrize(
    "newer_first", [False, True], ids=["older first", "newer first"]
)
async def test_a_code_twice_in_a_dump_leaves_the_newer_version_in_either_order(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch, newer_first: bool
) -> None:
    # each row commits on its own, so the two versions meet in the table
    monkeypatch.setattr(off_sync, "UPSERT_BATCH", 1)
    _set_kept_version(real_db, 0)
    versions = [
        _offered(CODE_ONE, 20, CHANGED_NUTRIMENTS, product_name="Newer"),
        _offered(CODE_ONE, 10, product_name="Older"),
    ]
    dump = _gzip(versions if newer_first else versions[::-1])
    await off_sync.full_import(
        "us", transport=_Seen(taxonomy=_taxonomy(OATS), dump=dump)
    )
    product, modified, _ = _stored(real_db, CODE_ONE)
    assert (product["product_name"], modified) == ("Newer", 20)
    assert product["nutriments"]["energy-kcal_100g"] == 50


@pytest.mark.parametrize("later_file", [False, True], ids=["last", "middle"])
async def test_a_file_that_fails_keeps_the_ones_before_it_with_their_follow_and_cursor(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch, later_file: bool
) -> None:
    seed_household(real_db)
    _follow_on(real_db)
    food = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE, quality=False)
    _ready_copy(real_db, [_offered(CODE_ONE, 10)])
    saved = _saves_of(monkeypatch)
    names = [DELTA_FILE, SECOND_DELTA_FILE] + ([THIRD_FILE] if later_file else [])
    deltas = {DELTA_FILE: _gzip([_offered(CODE_ONE, 25, CHANGED_NUTRIMENTS)])}
    if later_file:
        deltas[THIRD_FILE] = _gzip([_offered(CODE_TWO, 45)])
    seen = _Seen(
        taxonomy=_taxonomy(OATS),
        dump=b"",
        index="".join(f"{name}\n" for name in names).encode(),
        deltas=deltas,
    )
    # the second file is not there: the check ends at it
    with pytest.raises(SyncError, match="HTTP 404"):
        await off_sync.apply_deltas("us", transport=seen)
    # the first file is kept with its cursor, and the food followed it
    assert _field(real_db, "delta_cursor") == 30
    assert _stored(real_db, CODE_ONE)[1] == 25
    assert saved == [food]
    assert _values(real_db, food)["calories"] == 50.0
    deltas[SECOND_DELTA_FILE] = _gzip([_offered(CODE_TWO, 35)])
    summary = await off_sync.apply_deltas("us", transport=seen)
    # the next check starts at the failed file, and nothing in it changes the food
    assert summary.files == len(names) - 1
    assert _field(real_db, "delta_cursor") == (50 if later_file else 40)
    assert summary.followed == 0
    assert saved == [food]
    assert _values(real_db, food)["calories"] == 50.0


async def _locked_out(real: RealDb) -> bool:
    """Whether some session of this database waits for a row lock."""
    for _ in range(100):
        waiting = real.scalar(
            "select count(*) from pg_stat_activity "
            "where datname = current_database() and wait_event_type = 'Lock'"
        )
        if waiting:
            return True
        await asyncio.sleep(0.05)
    return False


async def test_a_persons_edit_that_holds_the_food_wins_and_the_follow_waits_without_a_deadlock(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    _follow_on(real_db)
    food = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE, quality=False)
    _ready_copy(real_db, [_offered(CODE_ONE, 10)])
    editing = asyncio.Event()
    finish = asyncio.Event()

    async def person() -> None:
        # the edit has taken the food's lock and written, and has not committed
        async with run(SystemActor()) as tx:
            await foods_service.update_food(
                foods_service.store_of(tx),
                HOUSEHOLD_ID,
                food,
                FoodPatch(calories=999),
            )
            editing.set()
            await finish.wait()

    edit = asyncio.create_task(person())
    async with asyncio.timeout(15):
        await editing.wait()
    follow = asyncio.create_task(_delta([_offered(CODE_ONE, 25, CHANGED_NUTRIMENTS)]))
    try:
        assert await _locked_out(real_db)
    finally:
        finish.set()
    async with asyncio.timeout(30):
        await edit
        await follow
    stored = _values(real_db, food)
    assert (stored["calories"], stored["nutrition_source"]) == (999.0, "manual")
    # the product the edit left alone was not taken over either
    assert stored["protein_g"] == 1.0
    assert _field(real_db, "delta_cursor") == 30


async def test_a_persons_edit_that_arrives_while_the_follow_holds_the_food_still_wins(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_household(real_db)
    _follow_on(real_db)
    food = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE, quality=False)
    _ready_copy(real_db, [_offered(CODE_ONE, 10)])
    holding = asyncio.Event()
    release = asyncio.Event()
    real_save = foods_service.save_food

    async def slow_save(store: Any, row: Any) -> Any:
        # the follow has the food's lock; the edit starts now and has to wait
        holding.set()
        await release.wait()
        return await real_save(store, row)

    monkeypatch.setattr(foods_service, "save_food", slow_save)
    follow = asyncio.create_task(_delta([_offered(CODE_ONE, 25, CHANGED_NUTRIMENTS)]))
    try:
        async with asyncio.timeout(15):
            await holding.wait()
    except TimeoutError:
        release.set()
        follow.cancel()
        raise

    async def person() -> None:
        async with run(SystemActor()) as tx:
            await foods_service.update_food(
                foods_service.store_of(tx),
                HOUSEHOLD_ID,
                food,
                FoodPatch(calories=999),
            )

    edit = asyncio.create_task(person())
    try:
        assert await _locked_out(real_db)
    finally:
        release.set()
    async with asyncio.timeout(30):
        await follow
        await edit
    stored = _values(real_db, food)
    # OFF's numbers landed first and the person's edit went on top of them
    assert (stored["calories"], stored["nutrition_source"]) == (999.0, "manual")
    assert stored["protein_g"] == 1.5


async def test_an_undo_of_a_merge_and_the_follow_step_do_not_deadlock(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The merge records the kept food (``a9``), the dropped one (``a5``) and its
    product (``a1``); the follow step takes foods by ascending id. An undo that
    locked them in the recorded order would hold ``a9`` and wait for ``a1`` while the
    step holds ``a1`` and waits for ``a9``: Postgres ends one, and a step it ends
    leaves the sync waiting six hours."""
    from foodable_api.core.guard import UndoResult, undo_agent_action
    from tests.domains.foods.conftest import call_tool, text

    low, mid, high = (
        f"00000000-0000-4000-8000-0000000000{n}" for n in ("a1", "a5", "a9")
    )
    seed_household(real_db)
    _follow_on(real_db)
    real_db.execute("update public.household_members set agents_can_delete = true")
    _linked(real_db, "Cola", CODE_ONE, id=high, quality=False)
    # the dropped food has no numbers of its own, so the kept one still follows OFF
    _linked(
        real_db,
        "Cola typed",
        CODE_ONE,
        id=mid,
        quality=False,
        source="manual",
        off_source_id=None,
        calories=None,
        protein_g=None,
        carbs_g=None,
        fat_g=None,
    )
    _linked(real_db, "Cola can", CODE_TWO, id=low, quality=False, generic_food_id=mid)
    _ready_copy(real_db, [_offered(CODE_ONE, 10), _offered(CODE_TWO, 10)])
    merged = await call_tool(
        UserActor(OWNER_ID, HOUSEHOLD_ID),
        "merge_foods",
        {"keep_id": high, "drop_id": mid},
    )
    assert merged.get("isError") is not True, text(merged)
    action = str(
        real_db.scalar(
            "select id::text from public.agent_actions where tool = 'merge_foods'"
        )
    )
    recorded = real_db.scalar(
        "select snapshot from public.agent_actions where id = %s", (action,)
    )
    assert [c["row"]["id"] for c in recorded["changes"] if c["table"] == "foods"] == [
        high,
        mid,
        low,
    ]
    saved_first = asyncio.Event()
    real_save = foods_service.save_food
    saves = 0

    async def save(store: Any, row: Any) -> Any:
        nonlocal saves
        written = await real_save(store, row)
        saves += 1
        if saves == 1:
            # the step holds ``a1`` and goes on to ``a9`` once the undo is waiting
            saved_first.set()
            assert await _locked_out(real_db)
        return written

    monkeypatch.setattr(foods_service, "save_food", save)
    follow = asyncio.create_task(
        _delta(
            [
                _offered(CODE_ONE, 25, CHANGED_NUTRIMENTS),
                _offered(CODE_TWO, 25, CHANGED_NUTRIMENTS),
            ]
        )
    )
    async with asyncio.timeout(15):
        await saved_first.wait()
    undo = asyncio.create_task(undo_agent_action(HOUSEHOLD_ID, OWNER_ID, action))
    async with asyncio.timeout(60):
        done = await asyncio.gather(follow, undo, return_exceptions=True)
    assert not [r for r in done if isinstance(r, BaseException)], done
    summary, undone = done
    assert isinstance(summary, off_sync.DeltaSummary)
    assert summary.followed == 2
    assert isinstance(undone, UndoResult)
    assert undone.status == "undone"
    assert _field(real_db, "delta_cursor") == 30
    assert _field(real_db, "last_error") is None


async def test_off_follow_on_where_the_sync_does_not_run_changes_no_household_row(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    food = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE)
    held = _row(real_db, food)
    _ready_copy(
        real_db, [_offered(CODE_ONE, 25, CHANGED_NUTRIMENTS, **CHANGED_QUALITY)]
    )
    async with _serving(real_db, FOODABLE_FLAGS="off-follow:all", APP_ENV="test") as (
        app,
        _,
    ):
        names = [task.get_name() for task in app.state.scheduler._tasks]  # pyright: ignore[reportPrivateUsage]
        assert "job:off-sync" not in names
        assert await is_enabled("off-follow", HOUSEHOLD_ID) is True
    assert _row(real_db, food) == held


# ---- a pair merge and the follow step -------------------------------------------

NUMBERS = ("calories", "protein_g", "carbs_g", "fat_g")
# What the dropped food holds in the merges below: not what OFF says of either product.
DROPPED_NUMBERS: dict[str, Any] = {
    "calories": 77.0,
    "protein_g": 7.0,
    "carbs_g": 8.0,
    "fat_g": 9.0,
}


@contextlib.asynccontextmanager
async def _serving(
    real: RealDb, **env: str
) -> AsyncGenerator[tuple[FastAPI, httpx.AsyncClient]]:
    """The api on ``real``. Building it sets the flag overlay and the sync's region
    and User-Agent for the whole process; once it has stopped they are as they were,
    so the test can go on using the sync."""
    before = _process_state()
    app = auth_app(real, **env)
    try:
        async with served(app, real) as client:
            yield app, client
    finally:
        off_sync.configure(*before)
        configure_overlay({})


async def _pair_merge(
    real: RealDb, keep: str, drop: str, picks: Mapping[str, str]
) -> httpx.Response:
    """A member's merge of two foods on the compare page: ``keep`` takes the values
    picked from ``drop`` (a pick names the food it takes the value from)."""
    token = await create_session(MEMBER_ID, None, None)
    async with _serving(real) as (_, client):
        client.cookies.set("nm_session", token)
        return await client.post(
            "/api/v1/foods/pair-merges",
            json={"keep_id": keep, "drop_id": drop, "picks": dict(picks)},
        )


def _held(real: RealDb, food_id: str) -> tuple[Any, ...]:
    """The four numbers, the fibre, the source and the basis the food holds."""
    stored = _values(real, food_id)
    basis = real.scalar(
        "select nutrition_basis from public.foods where id = %s", (food_id,)
    )
    return (
        stored["calories"],
        stored["protein_g"],
        stored["carbs_g"],
        stored["fat_g"],
        stored["fiber_g"],
        stored["nutrition_source"],
        basis,
    )


async def _merge_then_follow(
    real: RealDb,
    keep: Mapping[str, Any],
    drop: Mapping[str, Any],
    from_drop: tuple[str, ...],
    from_keep: tuple[str, ...] = (),
) -> tuple[tuple[Any, ...], tuple[Any, ...], int]:
    """Two foods from OFF (``keep`` and ``drop`` say how each differs from the usual
    one), merged through the route with each number picked from the food named, then
    OFF changes the kept food's product and a delta follows it. Returns what the kept
    food held after the merge, after the delta, and how many foods the delta followed."""
    seed_household(real)
    _follow_on(real)
    kept = _linked(real, "Cola", CODE_ONE, id=FOOD_ONE, quality=False, **keep)
    dropped = _linked(
        real,
        "Cola classic",
        CODE_TWO,
        id=FOOD_TWO,
        quality=False,
        **{**DROPPED_NUMBERS, **drop},
    )
    _ready_copy(
        real,
        [
            _offered(CODE_ONE, 10),
            _offered(
                CODE_TWO,
                10,
                {
                    "energy-kcal_100g": 77,
                    "proteins_100g": 7,
                    "carbohydrates_100g": 8,
                    "fat_100g": 9,
                },
            ),
        ],
    )
    picks = {key: dropped for key in from_drop} | {key: kept for key in from_keep}
    merged = await _pair_merge(real, kept, dropped, picks)
    assert merged.status_code == 200, merged.text
    assert real.scalar(
        "select archived_at is not null from public.foods where id = %s", (dropped,)
    )
    after_merge = _held(real, kept)
    summary = await _delta(
        [
            _offered(CODE_ONE, 25, CHANGED_NUTRIMENTS),
            _offered(CODE_TWO, 25, CHANGED_NUTRIMENTS),
        ]
    )
    return after_merge, _held(real, kept), summary.followed


OFF_NOW = (50.0, 1.5, 2.0, 4.0, 0.5, "openfoodfacts", "100g")
HELD_THEN = (42.0, 1.0, 2.0, 3.0, None, "openfoodfacts", "100g")
PICKED_THEN = (77.0, 7.0, 8.0, 9.0, None, "manual", "100g")
MERGES: dict[str, Any] = {
    "every number picked from a food of another product": (
        {},
        {},
        NUMBERS,
        (),
        PICKED_THEN,
        PICKED_THEN,
        0,
    ),
    "some of the numbers picked from it": (
        {},
        {},
        ("calories", "protein_g"),
        ("carbs_g", "fat_g"),
        (77.0, 7.0, 2.0, 3.0, None, "manual", "100g"),
        (77.0, 7.0, 2.0, 3.0, None, "manual", "100g"),
        0,
    ),
    "a kept food that was typed in, every number picked from a food of OFF": (
        {"source": "manual"},
        {},
        NUMBERS,
        (),
        PICKED_THEN,
        PICKED_THEN,
        0,
    ),
    "a kept food that was typed in, one more value picked from a food of OFF": (
        {"source": "manual", **DROPPED_NUMBERS, "caffeine_mg": 10.0},
        {"caffeine_mg": 20.0},
        ("caffeine_mg",),
        (),
        PICKED_THEN,
        PICKED_THEN,
        0,
    ),
    "some of the numbers picked from a food of the same product": (
        {},
        {"off_source_id": CODE_ONE},
        ("calories", "protein_g"),
        ("carbs_g", "fat_g"),
        (77.0, 7.0, 2.0, 3.0, None, "manual", "100g"),
        (77.0, 7.0, 2.0, 3.0, None, "manual", "100g"),
        0,
    ),
    "numbers picked from a food whose source is not known": (
        {},
        {"source": None},
        NUMBERS,
        (),
        (77.0, 7.0, 8.0, 9.0, None, None, "100g"),
        (77.0, 7.0, 8.0, 9.0, None, None, "100g"),
        0,
    ),
    "numbers picked from a food that was typed in": (
        {},
        {"source": "manual"},
        NUMBERS,
        (),
        PICKED_THEN,
        PICKED_THEN,
        0,
    ),
    "a kept food with no product of its own": (
        {"off_source_id": None},
        {},
        NUMBERS,
        (),
        PICKED_THEN,
        PICKED_THEN,
        0,
    ),
    "neither food with a product of its own": (
        {"off_source_id": None},
        {"off_source_id": None},
        NUMBERS,
        (),
        PICKED_THEN,
        PICKED_THEN,
        0,
    ),
    "numbers picked from a food typed in on the same product": (
        {"caffeine_mg": 10.0},
        {"source": "manual", "off_source_id": CODE_ONE, "caffeine_mg": 20.0},
        NUMBERS,
        ("caffeine_mg",),
        PICKED_THEN,
        PICKED_THEN,
        0,
    ),
    "fibre picked alone from a food of another product": (
        {},
        {**HELD_NUMBERS, "fiber_g": 3.0},
        ("fiber_g",),
        (),
        (42.0, 1.0, 2.0, 3.0, 3.0, "manual", "100g"),
        (42.0, 1.0, 2.0, 3.0, 3.0, "manual", "100g"),
        0,
    ),
    "sugar picked alone from a food of another product": (
        {},
        {**HELD_NUMBERS, "sugar_g": 3.0},
        ("sugar_g",),
        (),
        (42.0, 1.0, 2.0, 3.0, None, "manual", "100g"),
        (42.0, 1.0, 2.0, 3.0, None, "manual", "100g"),
        0,
    ),
    "alcohol picked alone from a food of another product": (
        {},
        {**HELD_NUMBERS, "alcohol_g": 3.0},
        ("alcohol_g",),
        (),
        (42.0, 1.0, 2.0, 3.0, None, "manual", "100g"),
        (42.0, 1.0, 2.0, 3.0, None, "manual", "100g"),
        0,
    ),
    "numbers picked from a food that is an estimate": (
        {},
        {"source": "estimate"},
        NUMBERS,
        (),
        (77.0, 7.0, 8.0, 9.0, None, "estimate", "100g"),
        (77.0, 7.0, 8.0, 9.0, None, "estimate", "100g"),
        0,
    ),
    # OFF supplies no caffeine, but it is one of the eight nutrients a person types:
    # picking it makes the numbers the person's, and the follow step leaves them be
    "only caffeine picked from a food of another product": (
        {"caffeine_mg": 10.0},
        {**HELD_NUMBERS, "caffeine_mg": 20.0},
        ("caffeine_mg",),
        (),
        (42.0, 1.0, 2.0, 3.0, None, "manual", "100g"),
        (42.0, 1.0, 2.0, 3.0, None, "manual", "100g"),
        0,
    ),
    "only caffeine picked from a food of OFF, for a kept food that is an estimate": (
        {"source": "estimate", "caffeine_mg": 10.0},
        {**HELD_NUMBERS, "caffeine_mg": 20.0},
        ("caffeine_mg",),
        (),
        (42.0, 1.0, 2.0, 3.0, None, "estimate", "100g"),
        (42.0, 1.0, 2.0, 3.0, None, "estimate", "100g"),
        0,
    ),
    "only caffeine picked from a food that was typed in": (
        {"caffeine_mg": 10.0},
        {**HELD_NUMBERS, "caffeine_mg": 20.0, "source": "manual"},
        ("caffeine_mg",),
        (),
        (42.0, 1.0, 2.0, 3.0, None, "manual", "100g"),
        (42.0, 1.0, 2.0, 3.0, None, "manual", "100g"),
        0,
    ),
    # the amount the numbers are per changes with it: they no longer follow a product
    # of numbers per 100 g
    "only caffeine picked from a food per 100 ml": (
        {"caffeine_mg": 10.0},
        {**HELD_NUMBERS, "caffeine_mg": 20.0, "nutrition_basis": "100ml"},
        ("caffeine_mg",),
        (),
        (42.0, 1.0, 2.0, 3.0, None, "manual", "100ml"),
        (42.0, 1.0, 2.0, 3.0, None, "manual", "100ml"),
        0,
    ),
    "numbers per 100 ml carried over with the picks": (
        {},
        {"nutrition_basis": "100ml"},
        NUMBERS,
        (),
        (77.0, 7.0, 8.0, 9.0, None, "manual", "100ml"),
        (77.0, 7.0, 8.0, 9.0, None, "manual", "100ml"),
        0,
    ),
    # nothing is picked when the kept food knows no number: the dropped food's fill
    # what it did not know, which is no edit, and the kept food follows its own product
    "numbers filled in for a kept food that had none": (
        dict.fromkeys(NUMBERS),
        {},
        (),
        (),
        (77.0, 7.0, 8.0, 9.0, None, "openfoodfacts", "100g"),
        OFF_NOW,
        1,
    ),
    "no number picked": ({}, {}, (), (), HELD_THEN, OFF_NOW, 1),
    "every number picked from the kept food": (
        {},
        {},
        (),
        NUMBERS,
        HELD_THEN,
        OFF_NOW,
        1,
    ),
    "numbers picked from a food of the same product": (
        {},
        {"off_source_id": CODE_ONE},
        NUMBERS,
        (),
        (77.0, 7.0, 8.0, 9.0, None, "openfoodfacts", "100g"),
        OFF_NOW,
        1,
    ),
}


@pytest.mark.parametrize("case", list(MERGES.values()), ids=list(MERGES))
async def test_a_pair_merge_leaves_picked_numbers_to_the_person_and_the_follow_step_leaves_them_be(
    real_db: RealDb, case: tuple[Any, ...]
) -> None:
    keep, drop, from_drop, from_keep, merged, followed, count = case
    after_merge, after_follow, followed_count = await _merge_then_follow(
        real_db, keep, drop, from_drop, from_keep
    )
    assert after_merge == merged
    assert after_follow == followed
    assert followed_count == count


@pytest.mark.parametrize(
    ("basis", "saturated_fat"),
    [("100ml", 5.0), ("100g", 1.0)],
    ids=["the basis changes", "the basis stays"],
)
async def test_a_pair_merge_that_changes_the_basis_takes_the_dropped_foods_saturated_fat(
    real_db: RealDb, basis: str, saturated_fat: float
) -> None:
    seed_household(real_db)
    kept = _linked(
        real_db, "Cola", CODE_ONE, id=FOOD_ONE, quality=False, saturated_fat_g=1.0
    )
    dropped = _linked(
        real_db,
        "Cola classic",
        CODE_TWO,
        id=FOOD_TWO,
        quality=False,
        nutrition_basis=basis,
        saturated_fat_g=5.0,
        **DROPPED_NUMBERS,
    )
    merged = await _pair_merge(real_db, kept, dropped, dict.fromkeys(NUMBERS, dropped))
    assert merged.status_code == 200, merged.text
    stored = real_db.scalar(
        "select nutrition_basis from public.foods where id = %s", (kept,)
    )
    assert stored == basis
    assert (
        float(
            real_db.scalar(
                "select saturated_fat_g from public.foods where id = %s", (kept,)
            )
        )
        == saturated_fat
    )


# ---- what the follow step shares a transaction with, and what it leaves alone -------


def _refuse_state_moves(real: RealDb) -> None:
    """From now on the sync's state row refuses a new cursor and a switch to ready,
    as a failing disk or a lost connection would at that update."""
    real.execute(
        "create function public.refuse_state_move() returns trigger "
        "language plpgsql as $$ begin "
        "if new.delta_cursor is distinct from old.delta_cursor "
        "or new.ready is distinct from old.ready "
        "then raise exception 'the state update fails'; end if; return new; end $$"
    )
    real.execute(
        "create trigger refuse_state_move before update on public.off_sync_state "
        "for each row execute function public.refuse_state_move()"
    )


def _allow_state_moves(real: RealDb) -> None:
    real.execute("drop trigger refuse_state_move on public.off_sync_state")


def _saves_of(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The ids of the foods whose numbers get written, as the writes are made."""
    saved: list[str] = []
    real_save = foods_service.save_food

    async def save(store: Any, food: Any) -> Any:
        saved.append(food.id)
        return await real_save(store, food)

    monkeypatch.setattr(foods_service, "save_food", save)
    return saved


async def test_a_cursor_update_that_fails_takes_the_follow_step_back_with_it(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_household(real_db)
    _follow_on(real_db)
    food = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE)
    held = _row(real_db, food)
    _ready_copy(real_db, [_offered(CODE_ONE, 10)])
    saved = _saves_of(monkeypatch)
    changed = [_offered(CODE_ONE, 25, CHANGED_NUTRIMENTS, **CHANGED_QUALITY)]
    _refuse_state_moves(real_db)
    with pytest.raises(SyncError, match="the state update fails"):
        await _delta(changed)
    # the step had written the food when the cursor update failed, and the write went
    # with it; the file's products stay, and so does the cursor
    assert saved == [food]
    assert _row(real_db, food) == held
    assert _field(real_db, "delta_cursor") == 20
    assert _stored(real_db, CODE_ONE)[1] == 25
    _allow_state_moves(real_db)
    await _delta(changed)
    assert saved == [food, food]
    assert _values(real_db, food)["calories"] == 50.0
    assert _values(real_db, food)["nutriscore_grade"] == "b"
    assert _field(real_db, "delta_cursor") == 30


async def test_a_state_update_that_fails_takes_the_follow_step_of_a_full_import_back_with_it(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_household(real_db)
    _follow_on(real_db)
    food = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE, quality=False)
    held = _row(real_db, food)
    saved = _saves_of(monkeypatch)
    seen = _Seen(
        taxonomy=_taxonomy(OATS),
        dump=_gzip([_offered(CODE_ONE, 10, CHANGED_NUTRIMENTS)]),
    )
    _refuse_state_moves(real_db)
    with pytest.raises(SyncError, match="the state update fails"):
        await off_sync.full_import("us", transport=seen)
    assert saved == [food]
    assert _row(real_db, food) == held
    assert _field(real_db, "ready") is False
    assert _stored(real_db, CODE_ONE)[1] == 10
    _allow_state_moves(real_db)
    await off_sync.full_import("us", transport=seen)
    assert saved == [food, food]
    assert _values(real_db, food)["calories"] == 50.0
    assert _field(real_db, "ready") is True


async def _follow() -> off_sync.Followed:
    async with run(SystemActor()) as tx:
        return await off_sync.follow_off_changes(tx)


async def test_an_archived_food_is_not_read_and_counts_nothing(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    _follow_on(real_db)
    food = _linked(
        real_db,
        "Cola",
        CODE_ONE,
        id=FOOD_ONE,
        quality=False,
        archived_at="2026-02-01T00:00:00Z",
    )
    held = _row(real_db, food)
    # the household has a live food too, so its foods are read
    _linked(real_db, "Cola zero", CODE_TWO, id=FOOD_TWO, quality=False)
    # OFF sends no protein any more, and nothing else differs: a live food would count
    # the held protein as skipped
    kept_numbers = {
        "energy-kcal_100g": 42,
        "proteins_100g": None,
        "carbohydrates_100g": 2,
        "fat_100g": 3,
    }
    _ready_copy(real_db, [_offered(CODE_ONE, 25, kept_numbers), _offered(CODE_TWO, 25)])
    followed = await _follow()
    assert (followed.followed, followed.copied, followed.skipped) == (0, 0, 0)
    assert _row(real_db, food) == held


async def test_a_food_archived_while_the_follow_waits_for_it_is_left_alone(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    _follow_on(real_db)
    food = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE, quality=False)
    _ready_copy(real_db, [_offered(CODE_ONE, 10)])
    archiving = asyncio.Event()
    finish = asyncio.Event()

    async def person() -> None:
        # the archive has the food's lock and has written, and has not committed
        async with run(SystemActor()) as tx:
            await foods_service.update_food(
                foods_service.store_of(tx),
                HOUSEHOLD_ID,
                food,
                FoodPatch(archived=True),
            )
            archiving.set()
            await finish.wait()

    archive = asyncio.create_task(person())
    async with asyncio.timeout(15):
        await archiving.wait()
    follow = asyncio.create_task(_delta([_offered(CODE_ONE, 25, CHANGED_NUTRIMENTS)]))
    try:
        assert await _locked_out(real_db)
    finally:
        finish.set()
    async with asyncio.timeout(30):
        await archive
        summary = await follow
    # the follow read the food while it was live, and found it archived once it held it
    assert (summary.followed, summary.copied) == (0, 0)
    assert _values(real_db, food)["calories"] == 42.0
    assert real_db.scalar(
        "select archived_at is not null from public.foods where id = %s", (food,)
    )


async def test_a_food_linked_to_another_product_while_the_follow_waits_for_it_is_left_alone(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    _follow_on(real_db)
    food = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE, quality=False)
    other = {
        "energy-kcal_100g": 77,
        "proteins_100g": 7,
        "carbohydrates_100g": 8,
        "fat_100g": 9,
    }
    _ready_copy(real_db, [_offered(CODE_ONE, 10), _offered(CODE_TWO, 10, other)])
    relinking = asyncio.Event()
    finish = asyncio.Event()

    async def person() -> None:
        # the food now names the other product; the change has not committed
        async with run(SystemActor()) as tx:
            await tx.execute(
                "update public.foods set off_source_id = %s where id = %s",
                (CODE_TWO, food),
            )
            relinking.set()
            await finish.wait()

    relink = asyncio.create_task(person())
    async with asyncio.timeout(15):
        await relinking.wait()
    follow = asyncio.create_task(_delta([_offered(CODE_ONE, 25, CHANGED_NUTRIMENTS)]))
    try:
        assert await _locked_out(real_db)
    finally:
        finish.set()
    async with asyncio.timeout(30):
        await relink
        summary = await follow
    # the first product's numbers were read for it; they are not the new product's
    assert (summary.followed, summary.copied) == (0, 0)
    assert _values(real_db, food)["calories"] == 42.0
    # the next pass compares it with the product it names now
    assert (await _follow()).followed == 1
    assert _values(real_db, food)["calories"] == 77.0


AT_THE_LIMIT: dict[str, tuple[str, dict[str, Any], float]] = {
    "the calorie limit": ("calories", {"energy-kcal_100g": 20000}, 20000.0),
    "the macro limit": ("protein_g", {"proteins_100g": 5000}, 5000.0),
}


@pytest.mark.parametrize("held", list(AT_THE_LIMIT.values()), ids=list(AT_THE_LIMIT))
async def test_a_value_exactly_at_the_limit_is_copied(
    real_db: RealDb, held: tuple[str, dict[str, Any], float]
) -> None:
    key, patch, limit = held
    seed_household(real_db)
    _follow_on(real_db)
    food = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE, quality=False)
    _ready_copy(real_db, [_offered(CODE_ONE, 10)])
    nutriments = {
        "energy-kcal_100g": 50,
        "proteins_100g": 1.5,
        "carbohydrates_100g": 2,
        "fat_100g": 4,
        **patch,
    }
    summary = await _delta([_offered(CODE_ONE, 25, nutriments)])
    assert _values(real_db, food)[key] == limit
    assert (summary.followed, summary.copied, summary.skipped) == (1, 3, 0)


async def test_a_quality_block_not_newer_than_the_households_stays_and_is_counted_as_skipped(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    _follow_on(real_db)
    # quality stamped after this run's clock, as a replica whose clock runs ahead does
    food = _linked(
        real_db,
        "Cola",
        CODE_ONE,
        id=FOOD_ONE,
        off_quality_fetched_at="2999-01-01T00:00:00Z",
    )
    _ready_copy(real_db, [_offered(CODE_ONE, 10)])
    summary = await _delta(
        [_offered(CODE_ONE, 25, CHANGED_NUTRIMENTS, **CHANGED_QUALITY)]
    )
    stored = _values(real_db, food)
    assert stored["calories"] == 50.0
    assert (stored["nutriscore_grade"], stored["nova_group"]) == ("c", 3)
    assert stored["labels_tags"] == ["en:organic"]
    # four numbers copied; the grade, the group and the labels were refused, and the
    # additives and allergens OFF no longer sends were kept: five held back
    assert (summary.followed, summary.copied, summary.skipped) == (1, 4, 5)


# What a person's edit does to a food that follows OFF: (what it holds and is after
# the edit, then after a follow step, and how many foods that step followed).
EDITS: dict[str, tuple[FoodPatch, tuple[Any, ...]]] = {
    "the name alone": (
        FoodPatch(name="My cola"),
        (10.0, "openfoodfacts", 42.0, "openfoodfacts", 1),
    ),
    "a number changed": (
        FoodPatch(calories=999),
        (999.0, "manual", 999.0, "manual", 0),
    ),
    "a number cleared": (
        FoodPatch(calories=None),
        (None, "manual", None, "manual", 0),
    ),
}


@pytest.mark.parametrize("edit", list(EDITS.values()), ids=list(EDITS))
async def test_an_edit_of_the_name_alone_leaves_a_food_following_and_an_edit_of_a_number_stops_it(
    real_db: RealDb, edit: tuple[FoodPatch, tuple[Any, ...]]
) -> None:
    patch, (edited, source, followed, follows, count) = edit
    seed_household(real_db)
    _follow_on(real_db)
    food = _linked(real_db, "Cola", CODE_ONE, id=FOOD_ONE, quality=False, calories=10.0)
    _ready_copy(real_db, [_offered(CODE_ONE, 10)])
    async with run(SystemActor()) as tx:
        await foods_service.update_food(
            foods_service.store_of(tx), HOUSEHOLD_ID, food, patch
        )
    held = _values(real_db, food)
    assert (held["calories"], held["nutrition_source"]) == (edited, source)
    assert (await _follow()).followed == count
    after = _values(real_db, food)
    assert (after["calories"], after["nutrition_source"]) == (followed, follows)


@pytest.mark.parametrize(
    ("held_fat", "source", "fat_after"),
    [(None, "manual", 7.0), (7.0, "openfoodfacts", 3.0)],
    ids=["a missing macro typed", "the four macros it already holds"],
)
async def test_a_macro_typed_in_add_a_usual_stops_a_food_from_following(
    real_db: RealDb, held_fat: float | None, source: str, fat_after: float
) -> None:
    seed_household(real_db)
    _follow_on(real_db)
    four = {"energy-kcal_100g": 42, "proteins_100g": 1, "carbohydrates_100g": 2}
    food = _linked(
        real_db,
        "Cola",
        CODE_ONE,
        id=FOOD_ONE,
        quality=False,
        fat_g=held_fat,
    )
    _ready_copy(real_db, [_offered(CODE_ONE, 10, four)])
    typed = foods_service.ByHand(
        name="Cola",
        basis="per_100g",
        serving_amount=None,
        serving_unit=None,
        calories=42,
        protein_g=1,
        carbs_g=2,
        fat_g=7,
        barcode=None,
        purchase=None,
        created_by=OWNER_ID,
    )
    async with run(UserActor(OWNER_ID, HOUSEHOLD_ID)) as tx:
        await foods_service.add_usual_by_hand(
            foods_service.store_of(tx), HOUSEHOLD_ID, typed, None
        )
    held = _values(real_db, food)
    assert (held["fat_g"], held["nutrition_source"]) == (7.0, source)
    await _delta([_offered(CODE_ONE, 25, {**four, "fat_100g": 3})])
    after = _values(real_db, food)
    assert (after["fat_g"], after["nutrition_source"]) == (fat_after, source)


# ---- the fallbacks of plain foods, chosen again after each file -----------------

OAT_ROW = "3333333333333"
OTHER_OAT_ROW = "4444444444444"
PLAIN_OATS = "00000000-0000-4000-8000-0000000000c1"
OAT_NUTRIMENTS: dict[str, Any] = {
    "energy-kcal_100g": 42,
    "proteins_100g": 1,
    "carbohydrates_100g": 2,
    "fat_100g": 3,
}


def _plain_food(
    real: RealDb,
    name: str = "Oats",
    *,
    id: str = PLAIN_OATS,
    concept: str | None = "en:oat-flakes",
    **columns: Any,
) -> str:
    """A plain food of the household: no numbers of its own unless given."""
    row: dict[str, Any] = {
        "id": id,
        "household_id": HOUSEHOLD_ID,
        "kind": "food",
        "name": name,
        "normalized_name": name.lower(),
        "concept": concept,
        **columns,
    }
    names = ", ".join(row)
    marks = ", ".join(["%s"] * len(row))
    real.execute(
        f"insert into public.foods ({names}) values ({marks})",  # noqa: S608 - fixed names
        tuple(row.values()),
    )
    return id


# Two older oat flakes of the same numbers: an ingredient with fewer than three rows reads
# none, so a copy a test searches holds them beside the rows it names. They lose every
# tie to a row a test brings (older, and no closer a name).
OAT_COMPANY = ["5555555555501", "5555555555502"]


async def _concept_copy(real: RealDb, products: list[dict[str, Any]]) -> None:
    """A ready copy of these products and of two older oat flakes (``OAT_COMPANY``)
    whose cursor is at 20, with the taxonomy loaded."""
    await off_sync.load_concepts(
        transport=_files(**{"ingredients.json": _taxonomy(OATS)})
    )
    _ready_copy(real, [*products, *(_oat_row(5, code=c) for c in OAT_COMPANY)])
    real.execute(
        "update public.off_products set concept = 'en:oat-flakes' where code = any(%s)",
        (OAT_COMPANY,),
    )
    real.execute(
        "update public.off_sync_state set kept_version = %s", (off_sync.KEPT_VERSION,)
    )


def _oat_row(
    modified: int,
    nutriments: dict[str, Any] | None = None,
    code: str = OAT_ROW,
    **fields: Any,
) -> dict[str, Any]:
    """An OFF product that is oat flakes (so its concept is ``en:oat-flakes``)."""
    return _offered(
        code,
        modified,
        OAT_NUTRIMENTS if nutriments is None else nutriments,
        ingredients_tags=OAT_FLAKES,
        **fields,
    )


def _file_name(after: int) -> str:
    return f"openfoodfacts_products_{after}_{after + 10}.json.gz"


async def _next_delta(
    products: list[dict[str, Any]], after: int
) -> off_sync.DeltaSummary:
    """The delta file that follows the cursor at ``after``."""
    return await _delta(products, _file_name(after))


def _stored_fallback(real: RealDb, food: str) -> tuple[str | None, str | None]:
    """The product and the OFF code a plain food holds as its fallback."""
    row = real.rows(
        "select fallback_product_id::text, fallback_off_code from public.foods "
        "where id = %s",
        (food,),
    )[0]
    return row[0], row[1]


async def _reads(food: str) -> tuple[str, float | None]:
    """Where a plain food's numbers come from, and its calories, as every reader sees."""
    async with run(SystemActor()) as tx:
        found = await foods_service.effective_foods_by_ids(
            foods_service.store_of(tx), HOUSEHOLD_ID, [food]
        )
    return found[food].source, found[food].food.calories


async def test_a_delta_that_brings_a_row_for_a_plain_food_gives_it_that_row(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    food = _plain_food(real_db)
    assert await _reads(food) == ("own", None)
    summary = await _next_delta([_oat_row(25)], 20)
    assert summary.fallbacks == 1
    assert _stored_fallback(real_db, food) == (None, OAT_ROW)
    assert await _reads(food) == ("fallback", 42.0)


async def test_a_plain_food_with_no_concept_and_no_code_of_its_own_gets_nothing(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is not even looked at: the refresh takes a lock on each food it reads."""
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    food = _plain_food(real_db, concept=None)
    with_concept = _plain_food(real_db, "Rolled oats", id=FOOD_ONE)
    looked: list[str] = []
    choose = foods_service.refresh_fallback

    async def spy(store: Any, household: str, ids: Any, **kw: Any) -> list[str]:
        looked.extend(ids)
        return await choose(store, household, ids, **kw)

    monkeypatch.setattr(foods_service, "refresh_fallback", spy)
    summary = await _next_delta([_oat_row(25)], 20)
    assert summary.fallbacks == 1
    assert looked == [with_concept]
    assert _stored_fallback(real_db, food) == (None, None)


async def test_a_plain_food_with_custom_numbers_or_a_usual_is_left_alone(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    typed = _plain_food(
        real_db,
        "Typed oats",
        id=FOOD_ONE,
        nutrition_source="manual",
        **HELD_NUMBERS,
    )
    held = _plain_food(real_db)
    product = _linked(real_db, "Quaker", CODE_TWO, id=FOOD_TWO, quality=False)
    real_db.execute(
        "update public.foods set generic_food_id = %s, nutrition_source = 'manual' "
        "where id = %s",
        (held, product),
    )
    real_db.execute(
        "update public.foods set usual_product_id = %s where id = %s", (product, held)
    )
    before = (_row(real_db, typed), _row(real_db, held))
    summary = await _next_delta([_oat_row(25)], 20)
    assert summary.fallbacks == 0
    assert (_row(real_db, typed), _row(real_db, held)) == before


async def test_a_usual_with_no_nutrients_leaves_the_food_to_the_sync(
    real_db: RealDb,
) -> None:
    """The food reads through such a usual as if it had none, so it is looked at as a
    food with none is: once OFF gains a product for it, it reads those numbers."""
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    food = _plain_food(real_db)
    product = _plain_food(real_db, "Bought oats", id=FOOD_TWO, concept=None)
    real_db.execute(
        "update public.foods set generic_food_id = %s where id = %s", (food, product)
    )
    real_db.execute(
        "update public.foods set usual_product_id = %s where id = %s", (product, food)
    )
    assert await _reads(food) == ("own", None)
    summary = await _next_delta([_oat_row(25)], 20)
    assert summary.fallbacks == 1
    assert _stored_fallback(real_db, food) == (None, OAT_ROW)
    assert await _reads(food) == ("fallback", 42.0)


HOW_A_ROW_STOPS_QUALIFYING: dict[str, tuple[Callable[[], dict[str, Any]], str]] = {
    "it leaves the region": (lambda: _product(OAT_ROW, FR, modified=35), "gone"),
    "OFF marks it obsolete": (lambda: _oat_row(35, obsolete=1), "obsolete"),
    "OFF drops its fat": (
        lambda: _oat_row(
            35, {k: v for k, v in OAT_NUTRIMENTS.items() if k != "fat_100g"}
        ),
        "short",
    ),
}


@pytest.mark.parametrize(
    "stops",
    list(HOW_A_ROW_STOPS_QUALIFYING.values()),
    ids=list(HOW_A_ROW_STOPS_QUALIFYING),
)
async def test_a_fallback_keeps_its_last_numbers_when_its_row_stops_qualifying_and_follows_when_it_returns(
    real_db: RealDb, stops: tuple[Callable[[], dict[str, Any]], str]
) -> None:
    """The sync, a recipe's meal and ``get_food`` through one flow: the food keeps
    reading the numbers it had, then the new ones once OFF has the row again."""
    from tests.domains.foods.conftest import call_tool
    from tests.domains.recipes.conftest import plan_day

    make_row, how = stops
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    food = _plain_food(real_db)
    await _next_delta([_oat_row(25)], 20)
    assert await _reads(food) == ("fallback", 42.0)
    # a recipe that uses the food, put on tomorrow's plan for its owner
    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(real_db), real_db) as client:
        client.cookies.set("nm_session", token)
        made = await client.post(
            "/api/v1/recipes/recipes", json={"name": "Porridge", "yield_portions": 1}
        )
        assert made.status_code == 201, made.text
        recipe = made.json()["id"]
        added = await client.post(
            f"/api/v1/recipes/recipes/{recipe}/ingredients",
            json={"food_id": food, "amount": 100, "unit": "g"},
        )
        assert added.status_code == 201, added.text
        logged = await client.post(
            f"/api/v1/recipes/recipes/{recipe}/log",
            json={
                "date": plan_day(1),
                "meal_type": "dinner",
                "people": [{"member_id": OWNER_ID, "portions": 1}],
            },
        )
        assert logged.status_code == 201, logged.text
    off_sync.configure("us", AGENT)  # building the app set the sync up again

    def meal() -> float:
        return float(
            real_db.scalar(
                "select calories from public.meals where user_id = %s", (OWNER_ID,)
            )
        )

    async def shown() -> float:
        found = await call_tool(
            UserActor(OWNER_ID, HOUSEHOLD_ID), "get_food", {"food_id": food}
        )
        return float(found["structuredContent"]["calories"])

    assert (meal(), await shown()) == (42.0, 42.0)
    # the row stops qualifying: the food, the meal and get_food keep the last numbers
    await _next_delta([make_row()], 30)
    if how == "gone":
        assert OAT_ROW not in _codes(real_db)
    if how == "obsolete":
        assert _stored(real_db, OAT_ROW)[0]["obsolete"] == 1
    assert _stored_fallback(real_db, food) == (None, OAT_ROW)
    assert await _reads(food) == ("fallback", 42.0)
    assert (meal(), await shown()) == (42.0, 42.0)
    # the row returns with new values: they follow, in the meal too
    changed = {**OAT_NUTRIMENTS, "energy-kcal_100g": 60}
    await _next_delta([_oat_row(45, changed)], 40)
    assert _stored_fallback(real_db, food) == (None, OAT_ROW)
    assert await _reads(food) == ("fallback", 60.0)
    assert (meal(), await shown()) == (60.0, 60.0)


async def test_a_row_that_stops_qualifying_is_replaced_by_another_of_its_concept(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    food = _plain_food(real_db)
    spare = {**OAT_NUTRIMENTS, "energy-kcal_100g": 50}
    # the better-named row is chosen first, the other is there when it goes
    await _next_delta([_oat_row(25), _oat_row(25, spare, code=OTHER_OAT_ROW)], 20)
    first = _stored_fallback(real_db, food)[1]
    assert first in (OAT_ROW, OTHER_OAT_ROW)
    left = OTHER_OAT_ROW if first == OAT_ROW else OAT_ROW
    await _next_delta([_product(str(first), FR, modified=35)], 30)
    assert _stored_fallback(real_db, food) == (None, left)


async def test_a_fallback_row_that_still_qualifies_is_kept_when_a_better_one_appears(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    food = _plain_food(real_db)
    await _next_delta([_oat_row(25)], 20)
    better = {**OAT_NUTRIMENTS, "energy-kcal_100g": 40, "fiber_100g": 9}
    await _next_delta(
        [_oat_row(35, better, code=OTHER_OAT_ROW, nutriscore_grade="a")], 30
    )
    assert _stored_fallback(real_db, food) == (None, OAT_ROW)


async def test_a_row_that_changes_is_copied_into_the_fallback_with_off_follow_off(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    food = _plain_food(real_db)
    await _next_delta([_oat_row(25)], 20)
    await _next_delta([_oat_row(35, {**OAT_NUTRIMENTS, "energy-kcal_100g": 55})], 30)
    assert await _reads(food) == ("fallback", 55.0)


async def test_the_summary_counts_the_fallbacks_a_file_changed(
    real_db: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    _plain_food(real_db)
    _plain_food(real_db, "Rolled oats", id=FOOD_ONE)
    with caplog.at_level(logging.INFO, logger="foodable.off_sync"):
        summary = await _next_delta([_oat_row(25)], 20)
    assert summary.fallbacks == 2
    assert "fallbacks=2" in _deltas_line(caplog)


async def test_a_full_import_chooses_the_fallbacks_too(real_db: RealDb) -> None:
    seed_household(real_db)
    food = _plain_food(real_db)
    dump = _gzip([_oat_row(10), *(_oat_row(5, code=c) for c in OAT_COMPANY)])
    seen = _Seen(taxonomy=_taxonomy(OATS), dump=dump)
    summary = await off_sync.full_import("us", transport=seen)
    assert summary.fallbacks == 1
    assert _stored_fallback(real_db, food) == (None, OAT_ROW)


async def test_a_state_update_that_fails_takes_the_fallbacks_back_with_it(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    food = _plain_food(real_db)
    held = _row(real_db, food)
    _refuse_state_moves(real_db)
    chose: list[int] = []
    choose = off_sync.refresh_off_fallbacks

    async def spy(tx: Any, *rest: Any, **named: Any) -> Any:
        followed = await choose(tx, *rest, **named)
        chose.append(followed.fallbacks)
        return followed

    monkeypatch.setattr(off_sync, "refresh_off_fallbacks", spy)
    with pytest.raises(SyncError, match="the state update fails"):
        await _next_delta([_oat_row(25)], 20)
    # The step chose the food's numbers; the state update that failed took them back.
    assert chose == [1]
    assert _row(real_db, food) == held
    monkeypatch.setattr(off_sync, "refresh_off_fallbacks", choose)
    _allow_state_moves(real_db)
    await _next_delta([_oat_row(25)], 20)
    assert _stored_fallback(real_db, food) == (None, OAT_ROW)


async def _wait_until(done: Callable[[], bool], what: str) -> None:
    async with asyncio.timeout(30):
        while not done():  # noqa: ASYNC110 - polls a database row
            await asyncio.sleep(0.05)


async def test_a_food_held_by_a_person_s_write_is_not_waited_for(
    real_db: RealDb,
) -> None:
    """The refresh never waits for a lock inside the step: a food a person's write
    holds is left out, the file commits with the rest, and the food is chosen again
    as soon as that write lets go."""
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    held = _plain_food(real_db)
    free = _plain_food(real_db, "Rolled oats", id=FOOD_ONE)
    holding = asyncio.Event()
    finish = asyncio.Event()

    async def person() -> None:
        async with run(SystemActor()) as tx:
            await foods_service.store_of(tx).lock_foods(
                HOUSEHOLD_ID, {held: "no key update"}
            )
            holding.set()
            await finish.wait()

    writer = asyncio.create_task(person())
    async with asyncio.timeout(15):
        await holding.wait()
    delta = asyncio.create_task(_next_delta([_oat_row(25)], 20))
    try:
        # the file has committed: the free food chose, and the held one did not
        await _wait_until(
            lambda: _stored_fallback(real_db, free) == (None, OAT_ROW), "the file"
        )
        assert _stored_fallback(real_db, held) == (None, None)
        assert not delta.done()
    finally:
        finish.set()
        await writer
    summary = await asyncio.wait_for(delta, 30)
    assert summary.fallbacks == 1
    # once the person's write let go, the food chose again
    assert _stored_fallback(real_db, held) == (None, OAT_ROW)


async def test_a_product_a_person_holds_is_not_waited_for(real_db: RealDb) -> None:
    """Storing a pick takes a key lock on the product it names: a plain food one of
    whose products is held in a conflicting mode (an archive) is left out, not waited
    for, and is chosen again once the file has committed and the holder let go."""
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    plain = _plain_food(real_db)
    product = _plain_food(
        real_db,
        "Bought oats",
        id=FOOD_ONE,
        concept=None,
        generic_food_id=plain,
        calories=380,
        protein_g=13,
        carbs_g=67,
        fat_g=7,
        nutrition_source="manual",
    )
    holding = asyncio.Event()
    finish = asyncio.Event()

    async def person() -> None:
        async with run(SystemActor()) as tx:
            await foods_service.store_of(tx).lock_foods(
                HOUSEHOLD_ID, {product: "update"}
            )
            holding.set()
            await finish.wait()

    writer = asyncio.create_task(person())
    async with asyncio.timeout(15):
        await holding.wait()
    delta = asyncio.create_task(_next_delta([_oat_row(25)], 20))
    try:
        await _wait_until(
            lambda: (
                real_db.scalar(
                    "select delta_cursor from public.off_sync_state where id = 1"
                )
                > 20
            ),
            "the file",
        )
        assert _stored_fallback(real_db, plain) == (None, None)
        assert not delta.done()
    finally:
        finish.set()
        await writer
    await asyncio.wait_for(delta, 30)
    assert _stored_fallback(real_db, plain) == (product, None)


async def test_the_recipes_are_told_of_a_food_whose_fallback_changed_once_the_file_has_committed(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    food = _plain_food(real_db)
    told: list[tuple[str, list[str], str | None]] = []

    async def follow(_actor: object, household: str, ids: Any) -> None:
        told.append(
            (household, list(ids), _stored_fallback(real_db, food)[1])
        )  # what the database holds when the recipes are told

    monkeypatch.setattr(recipe_follow, "_follow", follow)
    await _next_delta([_oat_row(25)], 20)
    assert told == [(HOUSEHOLD_ID, [food], OAT_ROW)]


# ---- a barcode scanned without its leading zero ----------------------------------

SCANNED = "012345678905"
STORED_AS = "0012345678905"


async def test_a_food_scanned_as_twelve_digits_reads_the_row_stored_with_thirteen(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    _ready_copy(real_db, [_offered(STORED_AS, 10), _offered(CODE_ONE, 10)])
    # one macro of its own, from OFF: the row of its own code is its fallback
    food = _plain_food(
        real_db,
        "Scanned",
        concept=None,
        nutrition_source="openfoodfacts",
        off_source_id=SCANNED,
        calories=1,
        nutrition_basis="100g",
    )
    async with run(SystemActor()) as tx:
        store = foods_service.store_of(tx)
        assert await foods_service.refresh_fallback(store, HOUSEHOLD_ID, [food]) == [
            food
        ]
    assert _stored_fallback(real_db, food) == (None, STORED_AS)
    # the sync reads the same row: choosing it again changes nothing, and a change of
    # the row reaches the food through both steps
    real_db.execute(
        "update public.foods set fallback_off_code = null, fallback_off = null "
        "where id = %s",
        (food,),
    )
    summary = await _delta(
        [_offered(STORED_AS, 25, {**OAT_NUTRIMENTS, "energy-kcal_100g": 90})]
    )
    assert summary.fallbacks == 1
    assert _stored_fallback(real_db, food) == (None, STORED_AS)
    assert await _reads(food) == ("fallback", 90.0)


async def test_choosing_every_plain_foods_fallback_after_a_file_takes_a_moment(
    real_db: RealDb,
) -> None:
    """A concept of 20,000 rows and 100 plain foods that each search it: the file's
    transaction searches ``SEARCH_BATCH`` of them, and the other foods are chosen once
    it has committed, ``SEARCH_BATCH`` at a time."""
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    template = json.dumps(_oat_row(25))
    real_db.execute(
        "insert into public.off_products (code, product, last_modified_t, concept) "
        "select lpad(g::text, 13, '0'), %s::jsonb || jsonb_build_object("
        "'code', lpad(g::text, 13, '0'), 'product_name', 'Oat flakes ' || g), 25, "
        "'en:oat-flakes' from generate_series(1, 20000) g",
        (template,),
    )
    foods = 100
    for n in range(foods):
        _plain_food(
            real_db,
            f"Oat flakes {n * 7}",
            id=f"00000000-0000-4000-8000-{n + 1:012d}",
        )
    started = time.perf_counter()
    async with run(SystemActor()) as tx:
        followed = await off_sync.refresh_off_fallbacks(tx)
    took = time.perf_counter() - started
    print(f"refresh_off_fallbacks: {foods} foods, 20,000 rows: {took:.2f}s")
    assert followed.fallbacks == off_sync.SEARCH_BATCH
    assert len(followed.unpicked[HOUSEHOLD_ID]) == foods - off_sync.SEARCH_BATCH
    assert (
        real_db.scalar(
            "select count(*) from public.foods where fallback_off_code is not null"
        )
        == off_sync.SEARCH_BATCH
    )
    await off_sync._tell_recipes(followed)  # pyright: ignore[reportPrivateUsage]
    assert followed.fallbacks == foods
    assert (
        real_db.scalar(
            "select count(*) from public.foods where fallback_off_code is not null"
        )
        == foods
    )
    # nothing is searched again once every food holds a row that still qualifies
    started = time.perf_counter()
    async with run(SystemActor()) as tx:
        again = await off_sync.refresh_off_fallbacks(tx)
    quiet = time.perf_counter() - started
    print(f"refresh_off_fallbacks again, nothing to search: {quiet:.2f}s")
    assert again.fallbacks == 0
    assert quiet < took
    assert took < 120


# ---- the foods a file leaves out are chosen again, each at its own cost -----------


async def _a_concept_with_one_usable_row(real: RealDb) -> None:
    await _concept_copy(real, [_oat_row(10)])
    real.execute("update public.off_products set concept = 'en:oat-flakes'")


async def test_a_full_import_hands_the_products_it_completed_to_their_plain_food(
    real_db: RealDb,
) -> None:
    """The plain food has no concept and no code, so only the product the file gave
    its fourth macro leads to it."""
    seed_household(real_db)
    _follow_on(real_db)
    plain = _plain_food(real_db, "Cola", concept=None)
    product = _linked(
        real_db,
        "Bought cola",
        CODE_ONE,
        id=FOOD_ONE,
        quality=False,
        generic_food_id=plain,
        fat_g=None,
    )
    dump = _gzip([_offered(CODE_ONE, 10)])
    await off_sync.full_import(
        "us", transport=_Seen(taxonomy=_taxonomy(OATS), dump=dump)
    )
    assert _values(real_db, product)["fat_g"] == 3.0
    assert _stored_fallback(real_db, plain) == (product, None)


async def test_every_food_a_file_leaves_out_is_chosen_again_once_it_has_committed(
    real_db: RealDb,
) -> None:
    """A food only its concept leads to is held by a person's write when the file's
    step runs: the next file would search it again, and it is chosen again anyway
    once this one has committed."""
    seed_household(real_db)
    await _a_concept_with_one_usable_row(real_db)
    held = _plain_food(real_db)
    free = _plain_food(real_db, "Rolled oats", id=FOOD_ONE)
    with psycopg.connect(real_db.owner_url) as outside:
        outside.execute("select 1 from public.foods where id = %s for update", (held,))
        async with run(SystemActor()) as tx:
            step = await off_sync.refresh_off_fallbacks(tx)
        assert step.deferred == {HOUSEHOLD_ID: [held]}
        assert step.changed == {HOUSEHOLD_ID: [free]}
        outside.rollback()
    assert _stored_fallback(real_db, held) == (None, None)
    await off_sync._tell_recipes(step)  # pyright: ignore[reportPrivateUsage]
    assert _stored_fallback(real_db, held) == (None, OAT_ROW)
    assert step.changed == {HOUSEHOLD_ID: [free, held]}


async def test_a_food_still_held_when_the_step_chooses_again_costs_only_itself(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three foods were left out: one is free again, one is held until the step comes
    back to it and waits for its holder, one is held for longer than a statement may
    wait. The held one is given up (logged), the other two are chosen: a transaction
    for the whole household would have lost all three."""
    seed_household(real_db)
    await _a_concept_with_one_usable_row(real_db)
    held = _plain_food(real_db)
    free = _plain_food(real_db, "Rolled oats", id=FOOD_ONE)
    late = _plain_food(real_db, "Oat bran", id=FOOD_TWO)
    monkeypatch.setattr(db, "DEFAULT_TIMEOUT_MS", 1500)
    choose = foods_service.refresh_after_commit
    timers: list[threading.Timer] = []
    with (
        psycopg.connect(real_db.owner_url) as holder,
        psycopg.connect(real_db.owner_url) as passer,
        psycopg.connect(real_db.owner_url) as waiter,
    ):

        async def spy(actor: Any, household: str, ids: Any, **kwargs: Any) -> list[str]:
            # the first food chosen again alone waits for its holder, who lets go soon
            if kwargs.get("wait", True) and not timers:
                timers.append(threading.Timer(0.3, waiter.rollback))
                timers[0].start()
            return await choose(actor, household, ids, **kwargs)

        monkeypatch.setattr(foods_service, "refresh_after_commit", spy)
        for food, connection in ((held, holder), (free, passer), (late, waiter)):
            connection.execute(
                "select 1 from public.foods where id = %s for update", (food,)
            )
        async with run(SystemActor()) as tx:
            step = await off_sync.refresh_off_fallbacks(tx)
        assert sorted(step.deferred[HOUSEHOLD_ID]) == sorted([held, free, late])
        passer.rollback()
        started = time.perf_counter()
        async with asyncio.timeout(30):
            await off_sync._tell_recipes(step)  # pyright: ignore[reportPrivateUsage]
        took = time.perf_counter() - started
        holder.rollback()
        for timer in timers:
            timer.cancel()
    assert took < 15
    assert _stored_fallback(real_db, free) == (None, OAT_ROW)
    assert _stored_fallback(real_db, late) == (None, OAT_ROW)
    assert _stored_fallback(real_db, held) == (None, None)


async def test_foods_left_out_and_free_again_are_chosen_in_batches_that_never_wait(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hundreds of foods left out cost a handful of transactions, none of which waits
    for a lock: only a food still held is chosen again alone, and waits."""
    seed_household(real_db)
    calls: list[tuple[int, bool]] = []
    choose = foods_service.refresh_after_commit

    async def spy(actor: Any, household: str, ids: Any, **kwargs: Any) -> list[str]:
        calls.append((len(ids), kwargs.get("wait", True)))
        return await choose(actor, household, ids, **kwargs)

    monkeypatch.setattr(foods_service, "refresh_after_commit", spy)
    ids = [
        f"00000000-0000-4000-8000-{n + 1:012d}"
        for n in range(off_sync.FOLLOW_BATCH + 7)
    ]
    for n, food in enumerate(ids):
        _plain_food(real_db, f"Oats {n}", id=food, concept=None)
    await off_sync._tell_recipes(  # pyright: ignore[reportPrivateUsage]
        off_sync.Followed(deferred={HOUSEHOLD_ID: ids})
    )
    assert calls == [(off_sync.FOLLOW_BATCH, False), (7, False)]


# ---- the first match of every plain food to an ingredient, and its numbers ---------

ASSIGN_OATS = "00000000-0000-4000-8000-0000000d0001"
ASSIGN_FLAKES = "00000000-0000-4000-8000-0000000d0002"
ASSIGN_MYSTERY = "00000000-0000-4000-8000-0000000d0003"
ASSIGN_BRANDED = "00000000-0000-4000-8000-0000000d0004"
ASSIGN_SUPPLY = "00000000-0000-4000-8000-0000000d0005"
ASSIGN_QUICK = "00000000-0000-4000-8000-0000000d0006"
ASSIGN_PRODUCT = "00000000-0000-4000-8000-0000000d0007"
ASSIGN_SCANNED = "00000000-0000-4000-8000-0000000d0008"
ASSIGN_CHOSEN = "00000000-0000-4000-8000-0000000d0009"
ASSIGN_ARCHIVED = "00000000-0000-4000-8000-0000000d000a"


def _assign_world(real: RealDb) -> None:
    """A household whose plain foods have no ingredient yet, a loaded taxonomy and a
    copy with a row of oat flakes."""
    seed_household(real)
    _plain_food(real, "Oats", id=ASSIGN_OATS, concept=None)
    _plain_food(real, "Oat flakes", id=ASSIGN_FLAKES, concept=None)
    _plain_food(real, "Mystery", id=ASSIGN_MYSTERY, concept=None)
    _plain_food(real, "Cereal", id=ASSIGN_BRANDED, concept=None, brand="Kellogg")
    _plain_food(real, "Sugar", id=ASSIGN_SUPPLY, concept=None, kind="supply")
    _plain_food(real, "Water", id=ASSIGN_QUICK, concept=None, quick_logged=True)
    _plain_food(
        real, "Sugar", id=ASSIGN_PRODUCT, concept=None, generic_food_id=ASSIGN_OATS
    )
    _plain_food(
        real,
        "Sugars",
        id=ASSIGN_SCANNED,
        concept=None,
        off_source_id="5000112637922",
        nutrition_source="openfoodfacts",
    )
    _plain_food(
        real,
        "Water drink",
        id=ASSIGN_CHOSEN,
        concept="en:water",
        concept_source="person",
    )
    _plain_food(
        real,
        "Cereals",
        id=ASSIGN_ARCHIVED,
        concept=None,
        archived_at="2026-12-01T00:00:00+00:00",
    )


def _concepts_of(real: RealDb, *ids: str) -> dict[str, tuple[Any, ...]]:
    return {
        i: real.rows(
            "select concept, concept_source, fallback_off_code "
            "from public.foods where id = %s",
            (i,),
        )[0]
        for i in ids
    }


async def _assign_copy(real: RealDb) -> None:
    await _concept_copy(real, [_oat_row(10)])
    real.execute(
        "update public.off_products set concept = 'en:oat-flakes' where code = %s",
        (OAT_ROW,),
    )


def _assigned_at(real: RealDb) -> Any:
    return real.scalar("select concepts_assigned_at from public.off_sync_state")


async def test_the_first_assignment_matches_the_names_of_plain_foods_and_chooses_their_rows(
    real_db: RealDb,
) -> None:
    _assign_world(real_db)
    await _assign_copy(real_db)
    assert _assigned_at(real_db) is None

    await off_sync.assign_concepts_and_fallbacks_all()

    got = _concepts_of(
        real_db,
        ASSIGN_OATS,
        ASSIGN_FLAKES,
        ASSIGN_MYSTERY,
        ASSIGN_BRANDED,
        ASSIGN_SUPPLY,
        ASSIGN_QUICK,
        ASSIGN_PRODUCT,
        ASSIGN_SCANNED,
        ASSIGN_CHOSEN,
        ASSIGN_ARCHIVED,
    )
    assert got[ASSIGN_OATS] == ("en:oat", "name", None)
    assert got[ASSIGN_FLAKES] == ("en:oat-flakes", "name", OAT_ROW)
    assert got[ASSIGN_MYSTERY] == (None, None, None)
    # Skipped: a branded food, a supply, a quick log, a product, a scanned food.
    for skipped in (
        ASSIGN_BRANDED,
        ASSIGN_SUPPLY,
        ASSIGN_QUICK,
        ASSIGN_PRODUCT,
        ASSIGN_SCANNED,
    ):
        assert got[skipped][:2] == (None, None), skipped
    # A person's choice stands, and a food that is archived is left alone.
    assert got[ASSIGN_CHOSEN][:2] == ("en:water", "person")
    assert got[ASSIGN_ARCHIVED][:2] == (None, None)
    assert _assigned_at(real_db) is not None


async def test_the_assignment_runs_with_the_follow_flag_off_and_on(
    real_db: RealDb,
) -> None:
    _assign_world(real_db)
    await _assign_copy(real_db)
    _follow_on(real_db, value="false")

    await off_sync.assign_concepts_and_fallbacks_all()
    off = _concepts_of(real_db, ASSIGN_FLAKES)[ASSIGN_FLAKES]
    real_db.execute("update public.foods set concept = null, concept_source = null")
    real_db.execute(
        "update public.foods set concept = 'en:water', concept_source = 'person' "
        "where id = %s",
        (ASSIGN_CHOSEN,),
    )
    real_db.execute(
        "update public.foods set fallback_off_code = null, fallback_off = null"
    )
    _follow_on(real_db, value="true")
    await off_sync.assign_concepts_and_fallbacks_all()

    assert off == _concepts_of(real_db, ASSIGN_FLAKES)[ASSIGN_FLAKES]
    assert off == ("en:oat-flakes", "name", OAT_ROW)


async def test_the_assignment_never_overwrites_a_persons_choice_or_clearing(
    real_db: RealDb,
) -> None:
    _assign_world(real_db)
    await _assign_copy(real_db)
    # A person cleared the ingredient of "Oat flakes" (a person's none), and gave
    # "Oats" another one.
    real_db.execute(
        "update public.foods set concept = null, concept_source = 'person' "
        "where id = %s",
        (ASSIGN_FLAKES,),
    )
    real_db.execute(
        "update public.foods set concept = 'en:water', concept_source = 'person' "
        "where id = %s",
        (ASSIGN_OATS,),
    )

    await off_sync.assign_concepts_and_fallbacks_all()

    got = _concepts_of(real_db, ASSIGN_FLAKES, ASSIGN_OATS)
    assert got[ASSIGN_FLAKES][:2] == (None, "person")
    assert got[ASSIGN_OATS][:2] == ("en:water", "person")


async def test_the_assignment_goes_in_batches_of_500_each_committed_before_the_next(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_household(real_db)
    await _assign_copy(real_db)
    real_db.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name) "
        "select ('00000000-0000-4000-9000-' || lpad(n::text, 12, '0'))::uuid, "
        "%s, 'food', 'Oats ' || n, 'oats ' || n from generate_series(1, 1201) as n",
        (HOUSEHOLD_ID,),
    )
    # The first of the 1,201 by id: the first batch matches it, the others find it done.
    real_db.execute("update public.foods set name = 'Oat flakes' where name = 'Oats 1'")
    sizes: list[int] = []
    committed: list[int] = []
    original = off_sync._assign_batch  # pyright: ignore[reportPrivateUsage]

    async def watched(after: str | None) -> Any:
        committed.append(
            real_db.scalar(
                "select count(*) from public.foods where concept is not null"
            )
        )
        done = await original(after)
        sizes.append(done[0])
        return done

    monkeypatch.setattr(off_sync, "_assign_batch", watched)

    await off_sync.assign_concepts_and_fallbacks_all()

    assert sizes == [500, 500, 201]
    # Each batch began after the one before it had committed (only "Oat flakes" matches).
    assert committed == [0, 1, 1]
    assert (
        real_db.scalar("select count(*) from public.foods where concept is not null")
        == 1
    )


async def test_a_failed_batch_leaves_the_finished_ones_and_the_next_run_resumes(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assign_world(real_db)
    await _assign_copy(real_db)
    monkeypatch.setattr(off_sync, "ASSIGN_BATCH", 1)
    calls = 0
    original = off_sync._assign_batch  # pyright: ignore[reportPrivateUsage]

    async def flaky(after: str | None) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise SyncError("write", "batch failed")
        return await original(after)

    monkeypatch.setattr(off_sync, "_assign_batch", flaky)

    done = await off_sync.assign_concepts_and_fallbacks_all()

    assert done is False
    assert _assigned_at(real_db) is None
    matched = real_db.scalar(
        "select count(*) from public.foods where concept_source = 'name'"
    )
    # One food was matched by the batch before the one that failed.
    assert matched == 1
    monkeypatch.setattr(off_sync, "_assign_batch", original)

    again = await off_sync.assign_concepts_and_fallbacks_all()

    assert again is True
    assert _assigned_at(real_db) is not None
    assert _concepts_of(real_db, ASSIGN_OATS, ASSIGN_FLAKES) == {
        ASSIGN_OATS: ("en:oat", "name", None),
        ASSIGN_FLAKES: ("en:oat-flakes", "name", OAT_ROW),
    }


def _count_batches(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """Where each transaction of the first match began (the id it came after)."""
    began: list[str | None] = []
    original = off_sync._assign_batch  # pyright: ignore[reportPrivateUsage]

    async def spy(after: str | None) -> Any:
        began.append(after)
        return await original(after)

    monkeypatch.setattr(off_sync, "_assign_batch", spy)
    return began


def _quiet_copy(real: RealDb, monkeypatch: pytest.MonkeyPatch) -> datetime:
    """A tick with nothing to ask OFF for: the last import and check are an hour old."""
    fixed = datetime(2026, 6, 1, 8, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)
    real.execute(
        "update public.off_sync_state set last_full_at = %s, last_checked_at = %s",
        (fixed - timedelta(hours=1), fixed - timedelta(hours=1)),
    )
    return fixed


@pytest.mark.parametrize("value", ["true", "false"])
async def test_a_tick_gives_the_foods_their_first_ingredients_once_with_off_follow_on_or_off(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    _assign_world(real_db)
    await _assign_copy(real_db)
    _quiet_copy(real_db, monkeypatch)
    _follow_on(real_db, value=value)
    began = _count_batches(monkeypatch)
    seen = _Seen(taxonomy=_taxonomy(OATS), dump=b"")

    await off_sync.sync_tick(transport=seen)

    assert seen.paths == []
    assert began == [None]
    assert _assigned_at(real_db) is not None
    assert _concepts_of(real_db, ASSIGN_FLAKES)[ASSIGN_FLAKES] == (
        "en:oat-flakes",
        "name",
        OAT_ROW,
    )
    # It is done: the next tick reads no food.
    await off_sync.sync_tick(transport=seen)
    assert began == [None]


@pytest.mark.parametrize("missing", ["the taxonomy", "the rewrite"])
async def test_the_first_assignment_waits_for_a_copy_that_is_whole(
    real_db: RealDb, missing: str
) -> None:
    _assign_world(real_db)
    if missing == "the rewrite":
        await _assign_copy(real_db)
        _set_kept_version(real_db, 0)
    before = real_db.rows(
        "select id, concept, concept_source from public.foods order by id"
    )

    assert await off_sync.assign_concepts_and_fallbacks_all() is False

    assert _assigned_at(real_db) is None
    assert before == real_db.rows(
        "select id, concept, concept_source from public.foods order by id"
    )


async def test_the_first_tick_of_a_new_copy_matches_the_foods_once(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first import loads the taxonomy, which is also what a weekly import does:
    one pass at the end of the tick covers both."""
    _assign_world(real_db)
    dump = _gzip(
        [
            _product(code, US, modified=10, ingredients=OAT_FLAKES)
            for code in ("1111111111111", "1111111111112", "1111111111113")
        ]
    )
    seen = _Seen(taxonomy=_taxonomy(OATS), dump=dump)
    began = _count_batches(monkeypatch)

    await off_sync.sync_tick(transport=seen)

    assert _field(real_db, "ready") is True
    assert began == [None]
    assert _assigned_at(real_db) is not None
    assert _concepts_of(real_db, ASSIGN_FLAKES)[ASSIGN_FLAKES] == (
        "en:oat-flakes",
        "name",
        "1111111111111",
    )


async def test_the_first_match_runs_after_the_cursor_has_committed(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not a step of the file's transaction: when the first batch starts, the delta
    cursor the file moved is already committed."""
    _assign_world(real_db)
    await _assign_copy(real_db)
    fixed = _quiet_copy(real_db, monkeypatch)
    real_db.execute(
        "update public.off_sync_state set last_checked_at = %s, delta_cursor = 20",
        (fixed - timedelta(hours=7),),
    )
    cursors: list[Any] = []
    original = off_sync._assign_batch  # pyright: ignore[reportPrivateUsage]

    async def spy(after: str | None) -> Any:
        cursors.append(_field(real_db, "delta_cursor"))
        return await original(after)

    monkeypatch.setattr(off_sync, "_assign_batch", spy)
    seen = _Seen(
        taxonomy=_taxonomy(OATS),
        dump=b"",
        index=f"{DELTA_FILE}\n".encode(),
        deltas={DELTA_FILE: _gzip([_oat_row(25)])},
    )

    await off_sync.sync_tick(transport=seen)

    assert cursors == [30]
    assert _assigned_at(real_db) is not None


async def test_a_failed_file_does_not_stop_the_first_match(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assign_world(real_db)
    await _assign_copy(real_db)
    fixed = _quiet_copy(real_db, monkeypatch)
    real_db.execute(
        "update public.off_sync_state set last_checked_at = %s, delta_cursor = 20",
        (fixed - timedelta(hours=7),),
    )
    seen = _Seen(taxonomy=_taxonomy(OATS), dump=b"", index=b"")

    await off_sync.sync_tick(transport=seen)

    assert _assigned_at(real_db) is not None
    assert _field(real_db, "last_error") is not None


@pytest.mark.parametrize("edit", ["rename", "ingredient"])
async def test_a_food_a_person_holds_is_skipped_not_waited_for_and_the_person_wins(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch, edit: str
) -> None:
    _assign_world(real_db)
    await _assign_copy(real_db)
    monkeypatch.setattr(off_sync, "_HELD_PAUSE_S", 0.01)
    with psycopg.connect(real_db.owner_url) as person:
        person.execute(
            "select 1 from public.foods where id = %s for update", (ASSIGN_FLAKES,)
        )
        async with asyncio.timeout(20):
            done = await off_sync.assign_concepts_and_fallbacks_all()
        assert done is False
        assert _assigned_at(real_db) is None
        # The other food was matched; the held one was not read.
        assert _concepts_of(real_db, ASSIGN_OATS, ASSIGN_FLAKES) == {
            ASSIGN_OATS: ("en:oat", "name", None),
            ASSIGN_FLAKES: (None, None, None),
        }
        if edit == "rename":
            person.execute(
                "update public.foods set name = 'Sugar' where id = %s", (ASSIGN_FLAKES,)
            )
        else:
            person.execute(
                "update public.foods set concept = 'en:water', "
                "concept_source = 'person' where id = %s",
                (ASSIGN_FLAKES,),
            )
        person.commit()

    assert await off_sync.assign_concepts_and_fallbacks_all() is True

    want = ("en:sugar", "name") if edit == "rename" else ("en:water", "person")
    assert _concepts_of(real_db, ASSIGN_FLAKES)[ASSIGN_FLAKES][:2] == want
    assert _assigned_at(real_db) is not None


async def test_a_food_held_only_for_a_moment_is_matched_by_the_same_pass(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assign_world(real_db)
    await _assign_copy(real_db)
    monkeypatch.setattr(off_sync, "_HELD_PAUSE_S", 0.3)
    with psycopg.connect(real_db.owner_url) as person:
        person.execute(
            "select 1 from public.foods where id = %s for update", (ASSIGN_FLAKES,)
        )
        let_go = threading.Timer(0.1, person.rollback)
        let_go.start()
        try:
            async with asyncio.timeout(20):
                done = await off_sync.assign_concepts_and_fallbacks_all()
        finally:
            let_go.cancel()
    assert done is True
    assert _concepts_of(real_db, ASSIGN_FLAKES)[ASSIGN_FLAKES][:2] == (
        "en:oat-flakes",
        "name",
    )


async def test_the_writes_of_the_first_match_leave_what_a_person_chose(
    real_db: RealDb,
) -> None:
    """Whatever happened since the foods were read: a person's ingredient, or their
    none, is not overwritten or cleared."""
    _assign_world(real_db)
    real_db.execute(
        "update public.foods set concept = null, concept_source = 'person' "
        "where id = %s",
        (ASSIGN_FLAKES,),
    )
    real_db.execute(
        "update public.foods set concept = 'en:gone', concept_source = 'name' "
        "where id = %s",
        (ASSIGN_MYSTERY,),
    )
    async with run(SystemActor()) as tx:
        await off_sync._write_concepts(  # pyright: ignore[reportPrivateUsage]
            tx,
            {ASSIGN_CHOSEN: "en:oat", ASSIGN_FLAKES: "en:oat", ASSIGN_OATS: "en:oat"},
        )
        await off_sync._clear_concepts(  # pyright: ignore[reportPrivateUsage]
            tx, [ASSIGN_CHOSEN, ASSIGN_MYSTERY]
        )
    got = _concepts_of(
        real_db, ASSIGN_CHOSEN, ASSIGN_FLAKES, ASSIGN_OATS, ASSIGN_MYSTERY
    )
    assert got[ASSIGN_CHOSEN][:2] == ("en:water", "person")
    assert got[ASSIGN_FLAKES][:2] == (None, "person")
    assert got[ASSIGN_OATS][:2] == ("en:oat", "name")
    assert got[ASSIGN_MYSTERY][:2] == (None, None)


async def test_a_food_that_stopped_qualifying_after_it_was_read_is_not_matched_once_locked(
    real_db: RealDb,
) -> None:
    """The batch reads the page, then locks the foods and reads them again: a food
    that was branded, scanned, archived, filed under another or made a supply or a
    quick log since, or given an ingredient by a person, is left as it is."""
    _assign_world(real_db)
    await _assign_copy(real_db)
    others = [
        ASSIGN_BRANDED,
        ASSIGN_SUPPLY,
        ASSIGN_QUICK,
        ASSIGN_PRODUCT,
        ASSIGN_SCANNED,
        ASSIGN_ARCHIVED,
        ASSIGN_CHOSEN,
    ]

    async with run(SystemActor()) as tx:
        held, found = await off_sync._assign_ids(  # pyright: ignore[reportPrivateUsage]
            tx, [ASSIGN_OATS, *others]
        )

    assert (held, found) == ([], 1)
    got = _concepts_of(real_db, ASSIGN_OATS, *others)
    assert got[ASSIGN_OATS][:2] == ("en:oat", "name")
    for other in others:
        assert got[other][:2] == (
            ("en:water", "person") if other == ASSIGN_CHOSEN else (None, None)
        ), other


async def test_a_stale_ingredient_a_person_is_writing_keeps_the_pass_from_finishing(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    await _assign_copy(real_db)
    stale = "00000000-0000-4000-8000-000000000001"
    # It holds a pick already, so the only thing the pass could not finish is the clear.
    _plain_food(
        real_db,
        "Thing",
        id=stale,
        concept="en:gone",
        concept_source="name",
        fallback_off_code=OAT_ROW,
        fallback_off=json.dumps({"code": OAT_ROW}),
    )
    with psycopg.connect(real_db.owner_url) as person:
        person.execute("select 1 from public.foods where id = %s for update", (stale,))
        async with asyncio.timeout(20):
            done = await off_sync.assign_concepts_and_fallbacks_all()
        assert done is False
        assert _assigned_at(real_db) is None
        assert _concepts_of(real_db, stale)[stale][:2] == ("en:gone", "name")

    assert await off_sync.assign_concepts_and_fallbacks_all() is True

    assert _concepts_of(real_db, stale)[stale][:2] == (None, None)
    assert _assigned_at(real_db) is not None


NEW_OATS: dict[str, object] = {
    "en:cereal": {"name": {"en": "cereal"}},
    "en:oat": {"name": {"en": "oat"}, "parents": ["en:cereal"]},
    "en:rolled-oats": {"name": {"en": "oat flakes"}, "parents": ["en:oat"]},
    "en:water": {"name": {"en": "water"}},
    "en:mystery": {"name": {"en": "mystery"}},
}


async def test_a_tick_that_loads_the_taxonomy_again_matches_the_foods_again(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assign_world(real_db)
    await _assign_copy(real_db)
    assert await off_sync.assign_concepts_and_fallbacks_all() is True
    flakes = _concepts_of(real_db, ASSIGN_FLAKES)[ASSIGN_FLAKES]
    assert flakes == ("en:oat-flakes", "name", OAT_ROW)
    held = await _reads(ASSIGN_FLAKES)
    # A weekly import at night, whose taxonomy has no "oat flakes" entry by that id.
    fixed = datetime(2026, 6, 9, 8, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)
    real_db.execute(
        "update public.off_sync_state set last_full_at = %s, last_checked_at = %s",
        (fixed - timedelta(days=8), fixed - timedelta(days=8)),
    )
    began = _count_batches(monkeypatch)
    seen = _Seen(
        taxonomy=_taxonomy(NEW_OATS),
        dump=_gzip([_product(OAT_ROW, US, modified=10, ingredients=OAT_FLAKES)]),
    )

    await off_sync.sync_tick(transport=seen)

    assert began == [None]
    got = _concepts_of(
        real_db, ASSIGN_FLAKES, ASSIGN_MYSTERY, ASSIGN_OATS, ASSIGN_CHOSEN
    )
    # Lost and matched again; the pick it chose keeps its numbers.
    assert got[ASSIGN_FLAKES] == ("en:rolled-oats", "name", OAT_ROW)
    assert await _reads(ASSIGN_FLAKES) == held
    assert got[ASSIGN_MYSTERY][:2] == ("en:mystery", "name")
    assert got[ASSIGN_OATS][:2] == ("en:oat", "name")
    # A person's ingredient is not touched.
    assert got[ASSIGN_CHOSEN][:2] == ("en:water", "person")


async def test_a_tick_that_does_not_load_the_taxonomy_matches_nothing_again(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assign_world(real_db)
    await _assign_copy(real_db)
    assert await off_sync.assign_concepts_and_fallbacks_all() is True
    _quiet_copy(real_db, monkeypatch)
    began = _count_batches(monkeypatch)

    await off_sync.sync_tick(transport=_Seen(taxonomy=_taxonomy(OATS), dump=b""))

    assert began == []


async def test_a_pass_cut_short_after_the_taxonomy_was_loaded_again_is_made_again_by_the_next_tick(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assign_world(real_db)
    await _assign_copy(real_db)
    first = datetime(2026, 6, 1, 8, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: first)
    assert await off_sync.assign_concepts_and_fallbacks_all() is True
    assert _assigned_at(real_db) == first
    # The weekly import at night loads the taxonomy again, and its pass is cut short.
    night = datetime(2026, 6, 9, 8, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: night)
    real_db.execute(
        "update public.off_sync_state set last_full_at = %s, last_checked_at = %s",
        (night - timedelta(days=8), night - timedelta(days=8)),
    )
    original = off_sync._assign_batch  # pyright: ignore[reportPrivateUsage]
    cut_short = [True]

    async def flaky(after: str | None) -> Any:
        if cut_short:
            cut_short.clear()
            raise SyncError("write", "batch failed")
        return await original(after)

    monkeypatch.setattr(off_sync, "_assign_batch", flaky)
    seen = _Seen(
        taxonomy=_taxonomy(NEW_OATS),
        dump=_gzip([_product(OAT_ROW, US, modified=10, ingredients=OAT_FLAKES)]),
    )
    await off_sync.sync_tick(transport=seen)
    assert _concepts_of(real_db, ASSIGN_MYSTERY)[ASSIGN_MYSTERY][:2] == (None, None)
    assert _assigned_at(real_db) == first

    # A quiet tick two hours later: nothing for OFF, and the pass is owed.
    later = night + timedelta(hours=2)
    monkeypatch.setattr(clock, "wall", lambda: later)
    real_db.execute(
        "update public.off_sync_state set last_checked_at = %s",
        (night + timedelta(hours=1),),
    )
    began = _count_batches(monkeypatch)
    quiet = _Seen(taxonomy=_taxonomy(NEW_OATS), dump=b"")
    await off_sync.sync_tick(transport=quiet)

    assert began == [None]
    assert _concepts_of(real_db, ASSIGN_MYSTERY)[ASSIGN_MYSTERY][:2] == (
        "en:mystery",
        "name",
    )
    assert _assigned_at(real_db) == later
    # The pass that finished is not made again.
    await off_sync.sync_tick(transport=quiet)
    assert began == [None]


async def test_a_pass_is_owed_once_a_full_import_has_finished_after_the_last_one(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assign_world(real_db)
    await _assign_copy(real_db)
    first = datetime(2026, 6, 1, 8, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: first)
    assert await off_sync.assign_concepts_and_fallbacks_all() is True
    began = _count_batches(monkeypatch)
    quiet = _Seen(taxonomy=_taxonomy(OATS), dump=b"")
    monkeypatch.setattr(clock, "wall", lambda: first + timedelta(hours=2))
    for imported, owed in [
        (first - timedelta(hours=1), False),
        (first, False),
        (first + timedelta(hours=1), True),
    ]:
        real_db.execute(
            "update public.off_sync_state set last_full_at = %s, last_checked_at = %s",
            (imported, first + timedelta(hours=1)),
        )
        began.clear()

        await off_sync.sync_tick(transport=quiet)

        assert began == ([None] if owed else []), imported


async def test_an_automatic_ingredient_the_new_file_lacks_is_cleared_in_batches(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_household(real_db)
    await _assign_copy(real_db)
    monkeypatch.setattr(off_sync, "ASSIGN_BATCH", 2)
    for n in range(5):
        _plain_food(
            real_db,
            f"Thing {n}",
            id=f"00000000-0000-4000-8000-{n + 1:012d}",
            concept="en:gone",
            concept_source="name",
        )
    _plain_food(
        real_db,
        "Keeper",
        id="00000000-0000-4000-8000-000000000099",
        concept="en:gone",
        concept_source="person",
    )

    assert await off_sync.assign_concepts_and_fallbacks_all() is True

    assert (
        real_db.scalar("select count(*) from public.foods where concept = 'en:gone'")
        == 1
    )
    assert (
        real_db.scalar(
            "select concept_source from public.foods where concept = 'en:gone'"
        )
        == "person"
    )


async def test_a_choice_made_while_the_first_pass_chooses_rows_gets_its_row(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person's write that runs while the pass chooses rows reads the copy as not
    yet matched, so it stores no row; the pass chooses the foods that came to need
    one after it read its candidates, once it has said it is done."""
    _assign_world(real_db)
    await _assign_copy(real_db)
    original = off_sync._choose_again  # pyright: ignore[reportPrivateUsage]
    fired: list[bool] = []

    async def choose(*args: Any, **kwargs: Any) -> list[str]:
        if not fired:
            fired.append(True)
            async with run(UserActor(OWNER_ID, HOUSEHOLD_ID)) as tx:
                await foods_service.set_concept(
                    foods_service.store_of(tx),
                    HOUSEHOLD_ID,
                    ASSIGN_MYSTERY,
                    "en:oat-flakes",
                )
            assert _stored_fallback(real_db, ASSIGN_MYSTERY) == (None, None)
        return await original(*args, **kwargs)

    monkeypatch.setattr(off_sync, "_choose_again", choose)

    assert await off_sync.assign_concepts_and_fallbacks_all() is True

    assert fired == [True]
    assert _concepts_of(real_db, ASSIGN_MYSTERY)[ASSIGN_MYSTERY] == (
        "en:oat-flakes",
        "person",
        OAT_ROW,
    )


WINDOW_EGGS = "00000000-0000-4000-8000-0000000e0001"
WINDOW_EGG = "00000000-0000-4000-8000-0000000e0002"
WINDOW_WORSE = "0000000000017"
WINDOW_BETTER = "0000000000024"
WINDOW_THIRD = "0000000000032"
WINDOW_TAXONOMY: dict[str, object] = {"en:egg": {"name": {"en": "egg"}}}


def _a_third_egg(*, ingredients: bool = True) -> dict[str, Any]:
    """A third row of the ingredient, as near the food's name as the worse one: an
    ingredient with fewer than three rows reads none."""
    return _product(
        WINDOW_THIRD,
        US,
        modified=10,
        name="Hen eggs",
        ingredients=["en:egg"] if ingredients else None,
    )


def _window_dump() -> bytes:
    """Three rows of one ingredient, the worse one first: a batch of one row leaves the
    copy holding only the worse one until the better is written."""
    return _gzip(
        [
            _product(
                WINDOW_WORSE,
                US,
                modified=10,
                name="Powdered whole egg mix",
                ingredients=["en:egg"],
            ),
            _product(
                WINDOW_BETTER, US, modified=10, name="Eggs", ingredients=["en:egg"]
            ),
            _a_third_egg(),
        ]
    )


def _on_the_first_batch(
    monkeypatch: pytest.MonkeyPatch, event: Callable[[], Awaitable[None]]
) -> None:
    """Runs ``event`` once, as soon as the import has written its first row."""
    monkeypatch.setattr(off_sync, "UPSERT_BATCH", 1)
    original = off_sync._upsert  # pyright: ignore[reportPrivateUsage]
    fired: list[bool] = []

    async def upsert(rows: list[Any], **kwargs: Any) -> None:
        await original(rows, **kwargs)
        if not fired:
            fired.append(True)
            await event()

    monkeypatch.setattr(off_sync, "_upsert", upsert)


async def _a_person_gives_the_window_eggs_their_ingredient() -> None:
    async with run(UserActor(OWNER_ID, HOUSEHOLD_ID)) as tx:
        await foods_service.set_concept(
            foods_service.store_of(tx), HOUSEHOLD_ID, WINDOW_EGGS, "en:egg"
        )


@pytest.mark.parametrize("why", ["a rewrite", "a region change"])
async def test_a_food_given_an_ingredient_while_a_rewrite_or_a_region_change_fills_the_copy_gets_its_row_when_the_import_ends(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """The first pass finished long ago, and a later import fills the copy again: a
    search of it while it is half written would keep the only row there, for good."""
    seed_household(real_db)
    _plain_food(real_db, "Eggs", id=WINDOW_EGGS, concept=None)
    _plain_food(real_db, "Egg", id=WINDOW_EGG, concept=None)
    real_db.execute(
        "update public.off_sync_state set ready = true, region = %s, kept_version = %s, "
        "concepts_assigned_at = now() - interval '30 days', "
        "last_full_at = now() - interval '2 days', "
        "last_checked_at = now() - interval '2 hours', row_count = 0 where id = 1",
        (
            "europe" if why == "a region change" else "us",
            off_sync.KEPT_VERSION - (1 if why == "a rewrite" else 0),
        ),
    )
    seen: dict[str, Any] = {}

    async def a_person_edits_while_one_row_is_in() -> None:
        seen["whole"] = await foods_service.off_concepts_assigned()
        await _a_person_gives_the_window_eggs_their_ingredient()
        seen["pick"] = _stored_fallback(real_db, WINDOW_EGGS)

    _on_the_first_batch(monkeypatch, a_person_edits_while_one_row_is_in)
    original_pass = off_sync._assign_if_due  # pyright: ignore[reportPrivateUsage]

    async def the_pass_owed() -> None:
        seen["before the pass"] = (
            _stored_fallback(real_db, WINDOW_EGGS),
            _concepts_of(real_db, WINDOW_EGG)[WINDOW_EGG],
        )
        await original_pass()

    monkeypatch.setattr(off_sync, "_assign_if_due", the_pass_owed)

    await off_sync.sync_tick(
        transport=_Seen(taxonomy=_taxonomy(WINDOW_TAXONOMY), dump=_window_dump())
    )

    # While the copy held one of its three rows no event searched it: no row was stored.
    assert (seen["whole"], seen["pick"]) == (False, (None, None))
    # The import's own refresh chose the food's row once the copy was whole, before the
    # pass that is owed, which then matched the name of a food no one had touched.
    assert seen["before the pass"] == (
        (None, WINDOW_BETTER),
        (None, None, None),
    )
    assert _concepts_of(real_db, WINDOW_EGG)[WINDOW_EGG] == (
        "en:egg",
        "name",
        WINDOW_BETTER,
    )
    assert _stored_fallback(real_db, WINDOW_EGGS) == (None, WINDOW_BETTER)
    assert await foods_service.off_concepts_assigned() is True
    assert real_db.scalar(
        "select concepts_assigned_at > now() - interval '1 day' "
        "from public.off_sync_state"
    )


@pytest.mark.parametrize("where", ["in the file's step", "after its commit"])
async def test_a_delta_file_taken_while_a_rewrite_is_owed_searches_no_ingredient(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """A rewrite that keeps failing leaves the better row without its ingredient, and
    the delta brings a worse one that has it: the food waits for the whole copy."""
    now = [datetime(2026, 6, 1, 12, tzinfo=UTC)]
    monkeypatch.setattr(clock, "wall", lambda: now[0])
    seed_household(real_db)
    await off_sync.load_concepts(
        transport=_Seen(taxonomy=_taxonomy(WINDOW_TAXONOMY), dump=b"")
    )
    _plain_food(
        real_db, "Eggs", id=WINDOW_EGGS, concept="en:egg", concept_source="person"
    )
    if where == "after its commit":
        # The one search the step makes goes to the food with the lower id.
        monkeypatch.setattr(off_sync, "SEARCH_BATCH", 1)
        first = WINDOW_EGGS.replace("0001", "0000")
        _plain_food(real_db, "Egg", id=first, concept="en:egg", concept_source="person")
    better = _product(
        WINDOW_BETTER, US, modified=10, name="Eggs", ingredients=["en:egg"]
    )
    _recent_copy(
        real_db, now[0], [_product(WINDOW_BETTER, US, modified=10, name="Eggs")]
    )
    real_db.execute(
        "update public.off_sync_state set last_checked_at = %s, delta_cursor = 20",
        (now[0] - timedelta(hours=7),),
    )
    _set_kept_version(real_db, off_sync.KEPT_VERSION - 1)
    name = "openfoodfacts_products_20_30.json.gz"
    worse = _product(
        WINDOW_WORSE,
        US,
        modified=25,
        name="Powdered whole egg mix",
        ingredients=["en:egg"],
    )
    seen = _Seen(
        taxonomy=_taxonomy(WINDOW_TAXONOMY),
        dump=lambda: httpx.Response(500),
        index=f"{name}\n".encode(),
        deltas={name: _gzip([worse])},
    )
    await off_sync.sync_tick(transport=seen)
    assert _field(real_db, "delta_cursor") == 30
    assert _stored(real_db, WINDOW_WORSE)[2] == "en:egg"
    assert _stored_fallback(real_db, WINDOW_EGGS) == (None, None)

    # The rewrite ends six hours on, and its own refresh searches the whole copy.
    now[0] += timedelta(hours=6)
    seen.dump = _gzip([worse, better, _a_third_egg()])
    await off_sync.sync_tick(transport=seen)
    assert _field(real_db, "kept_version") == off_sync.KEPT_VERSION
    assert _stored_fallback(real_db, WINDOW_EGGS) == (None, WINDOW_BETTER)


async def test_a_weekly_import_of_a_whole_copy_leaves_it_whole_for_the_events_that_run_during_it(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same version and region only update rows in place, each with its concept
    in the same statement: a copy that was whole stays whole, and an event searches."""
    fixed = datetime(2026, 6, 8, 8, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: fixed)
    seed_household(real_db)
    _plain_food(real_db, "Eggs", id=WINDOW_EGGS, concept=None)
    _recent_copy(
        real_db,
        fixed,
        [
            _product(WINDOW_WORSE, US, modified=10, name="Powdered whole egg mix"),
            _product(WINDOW_BETTER, US, modified=10, name="Eggs"),
            _a_third_egg(ingredients=False),
        ],
    )
    real_db.execute("update public.off_products set concept = 'en:egg'")
    real_db.execute(
        "update public.off_sync_state set last_full_at = %s, "
        "concepts_assigned_at = %s where id = 1",
        (fixed - timedelta(days=8), fixed - timedelta(days=8)),
    )
    seen: dict[str, Any] = {}

    async def a_person_edits_while_a_row_is_rewritten() -> None:
        seen["whole"] = await foods_service.off_concepts_assigned()
        await _a_person_gives_the_window_eggs_their_ingredient()
        seen["pick"] = _stored_fallback(real_db, WINDOW_EGGS)

    _on_the_first_batch(monkeypatch, a_person_edits_while_a_row_is_rewritten)
    dump = _gzip(
        [
            _product(
                WINDOW_WORSE,
                US,
                modified=20,
                name="Powdered whole egg mix",
                ingredients=["en:egg"],
            ),
            _product(
                WINDOW_BETTER, US, modified=20, name="Eggs", ingredients=["en:egg"]
            ),
            _a_third_egg(),
        ]
    )

    await off_sync.sync_tick(
        transport=_Seen(taxonomy=_taxonomy(WINDOW_TAXONOMY), dump=dump)
    )

    assert (seen["whole"], seen["pick"]) == (True, (None, WINDOW_BETTER))
    assert real_db.scalar("select last_full_at from public.off_sync_state") == fixed


async def test_the_pass_logs_one_line_of_counts_and_no_names(
    real_db: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    _assign_world(real_db)
    await _assign_copy(real_db)

    with caplog.at_level(logging.INFO, logger="foodable.off_sync"):
        assert await off_sync.assign_concepts_and_fallbacks_all() is True

    (line,) = [r.message for r in caplog.records if "ingredients matched" in r.message]
    # Two foods matched by name (Oats, Oat flakes); one found a row (Oat flakes); seven
    # read no four numbers: the five plain foods with no ingredient row, the product
    # and the scanned food with none of their own (a supply and an archived food are
    # not counted).
    assert re.fullmatch(
        r"off-sync: ingredients matched=2 held=0 fallbacks=1 without_numbers=7 "
        r"done=True took=\d+\.\d{3}",
        line,
    ), line


async def test_a_count_of_the_foods_without_numbers_that_fails_never_stops_the_pass(
    real_db: RealDb, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assign_world(real_db)
    await _assign_copy(real_db)

    async def broken(*_: Any) -> list[Any]:
        raise RuntimeError("unreadable")

    monkeypatch.setattr(foods_service, "foods_without_numbers", broken)
    with caplog.at_level(logging.INFO, logger="foodable.off_sync"):
        assert await off_sync.assign_concepts_and_fallbacks_all() is True

    assert _assigned_at(real_db) is not None
    assert "without_numbers=None" in caplog.text
    assert "foods without numbers were not counted" in caplog.text


async def test_the_pass_chooses_a_pick_for_a_food_a_person_gave_an_ingredient_before_it(
    real_db: RealDb,
) -> None:
    """A person's ingredient set before the first match had a pick searched for it
    only once the copy was known to be whole: the pass chooses it."""
    _assign_world(real_db)
    await _assign_copy(real_db)
    real_db.execute(
        "update public.foods set concept = 'en:oat-flakes', concept_source = 'person' "
        "where id = %s",
        (ASSIGN_MYSTERY,),
    )

    assert await off_sync.assign_concepts_and_fallbacks_all() is True

    assert _concepts_of(real_db, ASSIGN_MYSTERY)[ASSIGN_MYSTERY] == (
        "en:oat-flakes",
        "person",
        OAT_ROW,
    )


async def test_the_recipes_are_told_in_pieces_once_the_picks_have_committed(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_household(real_db)
    await _assign_copy(real_db)
    monkeypatch.setattr(off_sync, "SEARCH_BATCH", 2)
    monkeypatch.setattr(off_sync, "TELL_CHUNK", 2)
    foods = [
        _plain_food(
            real_db,
            f"Oat flakes {n}",
            id=f"00000000-0000-4000-8000-{n + 1:012d}",
            concept="en:oat-flakes",
            concept_source="person",
        )
        for n in range(5)
    ]
    chosen: list[tuple[int, int]] = []
    pieces: list[int] = []
    pick = foods_service.refresh_after_commit

    async def choose(actor: Any, household: str, ids: Any, **kwargs: Any) -> list[str]:
        chosen.append((len(ids), kwargs.get("search_off", False)))
        return await pick(actor, household, ids, **kwargs)

    async def follow(_actor: object, household: str, ids: Any) -> None:
        pieces.append(len(ids))
        # what the database holds when the recipes are told: every pick of the piece
        assert all(_stored_fallback(real_db, i)[1] == OAT_ROW for i in ids)

    monkeypatch.setattr(foods_service, "refresh_after_commit", choose)
    monkeypatch.setattr(recipe_follow, "after_food_write", follow)

    assert await off_sync.assign_concepts_and_fallbacks_all() is True

    assert [size for size, _ in chosen] == [2, 2, 1]
    assert pieces == [2, 2, 1]
    assert all(search for _, search in chosen)
    assert {_stored_fallback(real_db, i)[1] for i in foods} == {OAT_ROW}


async def test_a_file_that_changed_hundreds_of_foods_tells_the_recipes_in_pieces(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_household(real_db)
    pieces: list[int] = []

    async def follow(_actor: object, household: str, ids: Any) -> None:
        pieces.append(len(ids))

    monkeypatch.setattr(recipe_follow, "after_food_write", follow)
    ids = [f"00000000-0000-4000-8000-{n + 1:012d}" for n in range(207)]
    await off_sync._tell_recipes(  # pyright: ignore[reportPrivateUsage]
        off_sync.Followed(changed={HOUSEHOLD_ID: ids})
    )
    assert pieces == [100, 100, 7]


async def test_a_pick_that_could_not_be_chosen_keeps_the_pass_from_finishing(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assign_world(real_db)
    await _assign_copy(real_db)
    choose = foods_service.refresh_after_commit
    broken = [True]

    async def flaky(actor: Any, household: str, ids: Any, **kwargs: Any) -> list[str]:
        if broken[0]:
            raise RuntimeError("the pick fails")
        return await choose(actor, household, ids, **kwargs)

    monkeypatch.setattr(foods_service, "refresh_after_commit", flaky)

    assert await off_sync.assign_concepts_and_fallbacks_all() is False
    assert _assigned_at(real_db) is None
    # The names were matched and stay; the next try chooses the picks.
    assert _concepts_of(real_db, ASSIGN_FLAKES)[ASSIGN_FLAKES] == (
        "en:oat-flakes",
        "name",
        None,
    )
    broken[0] = False

    assert await off_sync.assign_concepts_and_fallbacks_all() is True
    assert _concepts_of(real_db, ASSIGN_FLAKES)[ASSIGN_FLAKES][2] == OAT_ROW
    assert _assigned_at(real_db) is not None


async def test_a_file_searches_a_batch_of_foods_in_its_transaction_and_the_rest_after_it(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Foods with a concept and no pick search it again after every file: the
    transaction that holds the cursor searches ``SEARCH_BATCH`` of them, never more,
    and the others are searched once it has committed, a batch at a time, so a person's
    write waits for a batch and not for the whole household."""
    seed_household(real_db)
    await _a_concept_with_one_usable_row(real_db)
    monkeypatch.setattr(off_sync, "SEARCH_BATCH", 10)
    foods = [
        _plain_food(
            real_db,
            f"Oat flakes {n}",
            id=f"00000000-0000-4000-8000-{n + 1:012d}",
        )
        for n in range(60)
    ]
    searched: list[tuple[int, bool]] = []
    choose = foods_service.refresh_after_commit

    async def spy(actor: Any, household: str, ids: Any, **kwargs: Any) -> list[str]:
        searched.append((len(ids), kwargs.get("wait", True)))
        return await choose(actor, household, ids, **kwargs)

    monkeypatch.setattr(foods_service, "refresh_after_commit", spy)
    async with run(SystemActor()) as tx:
        step = await off_sync.refresh_off_fallbacks(tx)

    assert step.fallbacks == 10
    assert len(step.unpicked[HOUSEHOLD_ID]) == 50
    assert (
        real_db.scalar(
            "select count(*) from public.foods where fallback_off_code is not null"
        )
        == 10
    )
    assert searched == []

    await off_sync._tell_recipes(step)  # pyright: ignore[reportPrivateUsage]

    assert searched == [(10, False)] * 5
    assert step.fallbacks == 60
    assert {_stored_fallback(real_db, f)[1] for f in foods} == {OAT_ROW}


@pytest.mark.parametrize("replaced", [True, False])
async def test_foods_whose_held_row_went_bad_count_in_the_batch_a_file_searches(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch, replaced: bool
) -> None:
    """A food whose row became impossible wants a search as one with no pick does, after
    every file while nothing replaces it: the step searches ``SEARCH_BATCH`` of both
    together, and the rest keep their last numbers until it has committed."""
    seed_household(real_db)
    impossible = {**OAT_NUTRIMENTS, "energy-kcal_100g": 950}
    third = [_oat_row(9, code=OTHER_OAT_ROW)] if replaced else []
    await _concept_copy(real_db, [_oat_row(10, impossible), *third])
    real_db.execute("update public.off_products set concept = 'en:oat-flakes'")
    monkeypatch.setattr(off_sync, "SEARCH_BATCH", 3)
    last = json.dumps({"code": OAT_ROW, "nutriments": OAT_NUTRIMENTS})
    held = [
        _plain_food(
            real_db,
            f"Oat flakes {n}",
            id=f"00000000-0000-4000-8000-{n + 1:012d}",
            fallback_off_code=OAT_ROW,
            fallback_off=last,
        )
        for n in range(6)
    ]
    unpicked = [
        _plain_food(
            real_db, f"Oat flakes {n}", id=f"00000000-0000-4000-8000-{n + 1:012d}"
        )
        for n in range(6, 8)
    ]
    searched: list[int] = []
    load = foods_service.load_off_rows

    async def spy(store: Any, codes: Any, searches: Any) -> Any:
        if searches:
            searched.append(len(searches))
        return await load(store, codes, searches)

    monkeypatch.setattr(foods_service, "load_off_rows", spy)
    async with run(SystemActor()) as tx:
        step = await off_sync.refresh_off_fallbacks(tx)

    assert searched == [3]
    assert sorted(step.unpicked[HOUSEHOLD_ID]) == [*held[3:], *unpicked]
    assert {_stored_fallback(real_db, f)[1] for f in held[3:]} == {OAT_ROW}
    assert [(await _reads(f))[1] for f in held[3:]] == [42, 42, 42]

    await off_sync._tell_recipes(step)  # pyright: ignore[reportPrivateUsage]

    assert searched == [3, 3, 2]
    picks = {_stored_fallback(real_db, f)[1] for f in held}
    assert picks == ({OTHER_OAT_ROW} if replaced else {OAT_ROW})
    assert {_stored_fallback(real_db, f)[1] for f in unpicked} == (
        {OTHER_OAT_ROW} if replaced else {None}
    )


async def test_a_delta_gives_every_food_with_a_concept_its_pick_whatever_the_batch(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    monkeypatch.setattr(off_sync, "SEARCH_BATCH", 3)
    foods = [
        _plain_food(
            real_db,
            f"Oat flakes {n}",
            id=f"00000000-0000-4000-8000-{n + 1:012d}",
        )
        for n in range(8)
    ]
    told: list[tuple[int, str | None]] = []

    async def follow(_actor: object, household: str, ids: Any) -> None:
        told.append((len(ids), _stored_fallback(real_db, ids[0])[1]))

    monkeypatch.setattr(recipe_follow, "after_food_write", follow)

    summary = await _next_delta([_oat_row(25)], 20)

    assert summary.fallbacks == 8
    assert {_stored_fallback(real_db, f)[1] for f in foods} == {OAT_ROW}
    # The recipes were told once every pick had committed.
    assert told == [(8, OAT_ROW)]


# ---- the copy a pass may search: whole, or filled for the sync's own passes ---------


@pytest.mark.parametrize(
    ("ready", "version", "region", "filled"),
    [
        (True, off_sync.KEPT_VERSION, "us", True),
        (False, off_sync.KEPT_VERSION, "us", False),
        (True, off_sync.KEPT_VERSION - 1, "us", False),
        (True, off_sync.KEPT_VERSION + 1, "us", False),
        (True, off_sync.KEPT_VERSION, "europe", False),
        (True, off_sync.KEPT_VERSION, None, False),
    ],
    ids=[
        "ready, of the version and the region",
        "not ready",
        "an older version",
        "a newer version",
        "another region",
        "no region",
    ],
)
def test_a_copy_is_filled_only_when_ready_of_the_version_and_of_the_region(
    ready: bool, version: int, region: str | None, filled: bool
) -> None:
    assert (
        foods_service.off_copy_is_filled(
            ready=ready,
            kept_version=version,
            region=region,
            expected_version=off_sync.KEPT_VERSION,
            expected_region="us",
        )
        is filled
    )
    # a person's write asks the same and that the first match has finished too
    for matched in (True, False):
        state = foods_service.OffCopyState(matched, ready, version, region)
        assert foods_service.off_copy_is_whole(
            state, kept_version=off_sync.KEPT_VERSION, region="us"
        ) is (filled and matched)
    assert not foods_service.off_copy_is_whole(
        None, kept_version=off_sync.KEPT_VERSION, region="us"
    )


class _BrokenDump(httpx.SyncByteStream):
    """A dump that sends its first part, then the connection drops."""

    def __init__(self, first: bytes) -> None:
        self.first = first

    def __iter__(self) -> Iterator[bytes]:
        yield self.first
        time.sleep(1.0)
        raise httpx.ReadError("connection reset")


def _a_dump_that_drops(first: dict[str, Any]) -> httpx.Response:
    """The first row and enough filler that the import has written it by the time the
    connection drops."""
    filler = b"".join(
        json.dumps(
            _product(f"9{n:012d}", FR, name=os.urandom(64).hex()),
        ).encode()
        + b"\n"
        for n in range(30000)
    )
    packer = zlib.compressobj(wbits=31)
    part = packer.compress(json.dumps(first).encode() + b"\n" + filler)
    part += packer.flush(zlib.Z_SYNC_FLUSH)
    assert len(part) > 2 * 1024 * 1024
    return httpx.Response(
        200, headers={"content-length": "10000000"}, stream=_BrokenDump(part)
    )


@pytest.mark.parametrize(
    "how", ["the dump drops", "a write fails", "ready reset, the dump drops"]
)
async def test_a_pass_after_an_import_that_failed_half_way_does_not_search_the_copy_it_left(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """A region change (or a copy reset) whose import fails after its first rows leaves
    a copy that holds some rows of an ingredient and not the others. The pass that
    follows in the same tick must not choose from it: a pick made now is kept for good
    even when the whole copy holds a better row."""
    now = [datetime(2026, 6, 1, 12, tzinfo=UTC)]
    monkeypatch.setattr(clock, "wall", lambda: now[0])
    seed_household(real_db)
    # A whole copy of another region, matched long ago; the deploy now says "us".
    _recent_copy(
        real_db, now[0], [_product("0000000000048", FR, modified=10, name="Cola")]
    )
    reset = how.startswith("ready")
    real_db.execute(
        "update public.off_sync_state set region = %s, ready = %s, kept_version = %s, "
        "concepts_assigned_at = %s, last_full_at = %s where id = 1",
        (
            "us" if reset else "europe",
            not reset,
            off_sync.KEPT_VERSION,
            now[0] - timedelta(days=30),
            now[0] - timedelta(days=2),
        ),
    )
    # Eggs was given its ingredient by a person while the copy was not whole: no pick.
    _plain_food(
        real_db, "Eggs", id=WINDOW_EGGS, concept="en:egg", concept_source="person"
    )
    # Egg has no ingredient yet: the pass matches its name.
    _plain_food(real_db, "Egg", id=WINDOW_EGG, concept=None)
    assert await foods_service.off_concepts_assigned() is False
    rows = [
        _product(
            WINDOW_WORSE,
            US,
            modified=10,
            name="Powdered whole egg mix",
            ingredients=["en:egg"],
        ),
        _product(WINDOW_BETTER, US, modified=10, name="Eggs", ingredients=["en:egg"]),
        _a_third_egg(),
    ]
    monkeypatch.setattr(off_sync, "UPSERT_BATCH", 1)
    original = off_sync._upsert  # pyright: ignore[reportPrivateUsage]
    if how.endswith("the dump drops"):
        dump: Any = lambda: _a_dump_that_drops(rows[0])  # noqa: E731
    else:
        written: list[int] = []

        async def upsert(batch: list[Any], **kwargs: Any) -> None:
            written.append(len(batch))
            if len(written) > 1:
                raise SyncError("write", "canceling statement due to statement timeout")
            await original(batch, **kwargs)

        monkeypatch.setattr(off_sync, "_upsert", upsert)
        dump = _gzip(rows)
    seen = _Seen(taxonomy=_taxonomy(WINDOW_TAXONOMY), dump=dump)

    await off_sync.sync_tick(transport=seen)

    assert _field(real_db, "last_error") is not None
    assert (
        _stored_fallback(real_db, WINDOW_EGGS),
        _stored_fallback(real_db, WINDOW_EGG),
    ) == ((None, None), (None, None))

    # The import succeeds when its wait is over, and chooses from the whole copy.
    monkeypatch.setattr(off_sync, "_upsert", original)
    now[0] += timedelta(hours=7)
    seen.dump = _gzip(rows)
    await off_sync.sync_tick(transport=seen)
    assert _stored_fallback(real_db, WINDOW_EGGS) == (None, WINDOW_BETTER)
    assert _stored_fallback(real_db, WINDOW_EGG) == (None, WINDOW_BETTER)


# ---- a food a person holds while a rewrite is owed is not searched into a worse row

WINDOW_FOURTH = "0000000000040"


async def _a_rewrite_is_owed_and_a_file_brings_three_eggs(
    real: RealDb, monkeypatch: pytest.MonkeyPatch
) -> _Seen:
    """A copy a rewrite is owed on (an older ``kept_version``), whose next delta file
    brings three rows of the ingredient ``en:egg``: a search of the copy now would
    choose one of them, and a pick made from a copy that is not whole is kept for good."""
    now = datetime(2026, 6, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(clock, "wall", lambda: now)
    seed_household(real)
    await off_sync.load_concepts(
        transport=_Seen(taxonomy=_taxonomy(WINDOW_TAXONOMY), dump=b"")
    )
    _recent_copy(real, now, [_product(WINDOW_BETTER, US, modified=10, name="Eggs")])
    real.execute(
        "update public.off_sync_state set last_checked_at = %s, delta_cursor = 20",
        (now - timedelta(hours=7),),
    )
    _set_kept_version(real, off_sync.KEPT_VERSION - 1)
    name = "openfoodfacts_products_20_30.json.gz"
    delta = _gzip(
        [
            _product(
                WINDOW_WORSE,
                US,
                modified=25,
                name="Powdered whole egg mix",
                ingredients=["en:egg"],
            ),
            _a_third_egg(),
            _product(
                WINDOW_FOURTH,
                US,
                modified=25,
                name="Egg powder",
                ingredients=["en:egg"],
            ),
        ]
    )
    return _Seen(
        taxonomy=_taxonomy(WINDOW_TAXONOMY),
        dump=lambda: httpx.Response(500),
        index=f"{name}\n".encode(),
        deltas={name: delta},
    )


@pytest.mark.parametrize(
    "held", ["during the step", "during the step and the batch after it"]
)
async def test_a_food_held_while_a_rewrite_is_owed_is_not_searched_when_it_is_told_later(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    """A person's write holds Eggs while a delta file's step runs and a rewrite of the
    copy is owed: the step defers the food, and the deferred food (then the one retried
    alone) must not search the copy that is not whole yet, whatever the file brought."""
    seen = await _a_rewrite_is_owed_and_a_file_brings_three_eggs(real_db, monkeypatch)
    _plain_food(
        real_db, "Eggs", id=WINDOW_EGGS, concept="en:egg", concept_source="person"
    )
    holder: list[psycopg.Connection[Any]] = []
    step = off_sync.refresh_off_fallbacks
    after_commit = foods_service.refresh_after_commit

    async def holding_step(tx: Any, *rest: Any, **named: Any) -> Any:
        conn = psycopg.connect(real_db.owner_url)
        conn.execute(
            "select 1 from public.foods where id = %s for update", (WINDOW_EGGS,)
        )
        holder.append(conn)
        return await step(tx, *rest, **named)

    async def letting_go(*rest: Any, **named: Any) -> Any:
        if holder and (
            held == "during the step" or named.get("wait", True) is not False
        ):
            conn = holder.pop()
            conn.rollback()
            conn.close()
        return await after_commit(*rest, **named)

    monkeypatch.setattr(off_sync, "refresh_off_fallbacks", holding_step)
    monkeypatch.setattr(foods_service, "refresh_after_commit", letting_go)
    try:
        await off_sync.sync_tick(transport=seen)
    finally:
        for conn in holder:
            conn.rollback()
            conn.close()

    assert _field(real_db, "delta_cursor") == 30
    assert _stored_fallback(real_db, WINDOW_EGGS) == (None, None)


async def test_the_foods_left_for_after_a_file_s_commit_are_not_searched_while_a_rewrite_is_owed(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With ``SEARCH_BATCH`` of one, the step leaves the second food with no pick to
    the search after the commit, which must ask the same of the copy."""
    seen = await _a_rewrite_is_owed_and_a_file_brings_three_eggs(real_db, monkeypatch)
    monkeypatch.setattr(off_sync, "SEARCH_BATCH", 1)
    _plain_food(
        real_db, "Eggs", id=WINDOW_EGGS, concept="en:egg", concept_source="person"
    )
    _plain_food(
        real_db, "Egg", id=WINDOW_EGG, concept="en:egg", concept_source="person"
    )

    await off_sync.sync_tick(transport=seen)

    assert _field(real_db, "delta_cursor") == 30
    assert (
        _stored_fallback(real_db, WINDOW_EGGS),
        _stored_fallback(real_db, WINDOW_EGG),
    ) == ((None, None), (None, None))


# ---- a held pick follows the rule only to let go of an impossible row ---------------


def _oat_figures(kcal: float) -> dict[str, Any]:
    return {**OAT_NUTRIMENTS, "energy-kcal_100g": kcal}


async def test_a_held_row_that_a_delta_makes_impossible_is_chosen_again(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    food = _plain_food(real_db)
    await _next_delta([_oat_row(25)], 20)
    assert _stored_fallback(real_db, food) == (None, OAT_ROW)
    assert await _reads(food) == ("fallback", 42.0)
    # the row now says 950 kcal in 100 g; another row of the ingredient is there
    await _next_delta(
        [
            _oat_row(35, _oat_figures(950)),
            _oat_row(35, _oat_figures(50), code=OTHER_OAT_ROW),
        ],
        30,
    )
    assert _stored_fallback(real_db, food) == (None, OTHER_OAT_ROW)
    assert await _reads(food) == ("fallback", 50.0)


async def test_a_held_row_that_a_delta_makes_impossible_with_nothing_to_replace_it_keeps_the_last_numbers(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    food = _plain_food(real_db)
    await _next_delta([_oat_row(25)], 20)
    assert await _reads(food) == ("fallback", 42.0)
    # only the two older oat flakes are left beside it: no row to choose from
    await _next_delta([_oat_row(35, _oat_figures(950))], 30)
    assert _stored_fallback(real_db, food) == (None, OAT_ROW)
    assert await _reads(food) == ("fallback", 42.0)
    # and the next file that touches it does not search it into something else
    await _next_delta([_oat_row(45, _oat_figures(950))], 40)
    assert _stored_fallback(real_db, food) == (None, OAT_ROW)
    assert await _reads(food) == ("fallback", 42.0)


async def test_a_held_row_stays_when_a_delta_moves_the_median_away_from_it(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    food = _plain_food(real_db)
    await _next_delta([_oat_row(25)], 20)
    assert _stored_fallback(real_db, food) == (None, OAT_ROW)
    # four rows of 200 kcal: the median of the ingredient is now 200, so the held row
    # of 42 is out of reach of it; the file also brings the held row again, so the food
    # is looked at (a food whose row did not change is not)
    moved = [
        _oat_row(35, {**OAT_NUTRIMENTS, "fiber_100g": 1}),
        *(_oat_row(35, _oat_figures(200), code=f"6666666666{n:03d}") for n in range(4)),
    ]
    await _next_delta(moved, 30)
    assert _stored_fallback(real_db, food) == (None, OAT_ROW)
    assert await _reads(food) == ("fallback", 42.0)
    # a food given the ingredient now reads the new median, so the rule did move
    real_db.execute("update public.off_sync_state set concepts_assigned_at = now()")
    fresh = _plain_food(real_db, "Rolled oats", id=FOOD_ONE)
    async with run(SystemActor()) as tx:
        await foods_service.refresh_for_event(
            foods_service.store_of(tx), HOUSEHOLD_ID, [fresh]
        )
    assert _stored_fallback(real_db, fresh) == (None, "6666666666000")


# ---- the first pass, an event, a file's step and after its commit: one rule ---------

STRAY_ROW = "7777777777701"
WINDOW_OATS = ["7777777777711", "7777777777712", "7777777777713"]


def _rows_of_one_rule() -> list[dict[str, Any]]:
    """Three oat flakes of 42 kcal, and one of 500 kcal that is the closest name and the
    best grade: only the rows within reach of the median stand for the ingredient."""
    window = [
        _oat_row(25, code=code, product_name="Rolled oats") for code in WINDOW_OATS
    ]
    stray = _oat_row(
        25,
        _oat_figures(500),
        code=STRAY_ROW,
        product_name="Oat flakes",
        nutriscore_grade="a",
    )
    return [*window, stray]


def _oat_flakes_that_are_chosen(real: RealDb, *ids: str) -> list[str | None]:
    return [_stored_fallback(real, food)[1] for food in ids]


async def test_the_first_pass_chooses_by_the_rule(real_db: RealDb) -> None:
    seed_household(real_db)
    food = _plain_food(real_db, "Oat flakes", concept=None)
    seen = _Seen(taxonomy=_taxonomy(OATS), dump=_gzip(_rows_of_one_rule()))

    await off_sync.sync_tick(transport=seen)

    assert _concepts_of(real_db, food)[food][:2] == ("en:oat-flakes", "name")
    assert _oat_flakes_that_are_chosen(real_db, food) == [WINDOW_OATS[0]]


async def test_an_event_chooses_by_the_rule(real_db: RealDb) -> None:
    seed_household(real_db)
    await _concept_copy(real_db, _rows_of_one_rule())
    real_db.execute("update public.off_products set concept = 'en:oat-flakes'")
    real_db.execute("update public.off_sync_state set concepts_assigned_at = now()")
    food = _plain_food(real_db, "Oat flakes")
    assert await foods_service.off_concepts_assigned() is True

    async with run(SystemActor()) as tx:
        await foods_service.refresh_for_event(
            foods_service.store_of(tx), HOUSEHOLD_ID, [food]
        )

    assert _oat_flakes_that_are_chosen(real_db, food) == [WINDOW_OATS[0]]


async def test_a_file_s_step_chooses_by_the_rule(real_db: RealDb) -> None:
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    food = _plain_food(real_db, "Oat flakes")

    await _next_delta(_rows_of_one_rule(), 20)

    assert _oat_flakes_that_are_chosen(real_db, food) == [WINDOW_OATS[0]]


async def test_the_choice_after_a_file_s_commit_follows_the_rule(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_household(real_db)
    await _concept_copy(real_db, [_offered(CODE_ONE, 10)])
    # the step's one search goes to the food with the lower id; the other is chosen
    # once the file has committed
    monkeypatch.setattr(off_sync, "SEARCH_BATCH", 1)
    first = _plain_food(
        real_db, "Oat flakes", id="00000000-0000-4000-8000-0000000000a1"
    )
    second = _plain_food(
        real_db, "Oat flakes 2", id="00000000-0000-4000-8000-0000000000a2"
    )
    told: list[bool] = []
    after_commit = foods_service.refresh_after_commit

    async def spy(*rest: Any, **named: Any) -> Any:
        told.append(True)
        return await after_commit(*rest, **named)

    monkeypatch.setattr(foods_service, "refresh_after_commit", spy)

    await _next_delta(_rows_of_one_rule(), 20)

    assert told
    assert _oat_flakes_that_are_chosen(real_db, first, second) == [
        WINDOW_OATS[0],
        WINDOW_OATS[0],
    ]
