"""Canned Open Food Facts products for the local copy. No test reaches the network.

The files in ``tests/fixtures/off`` are OFF v2 answers; ``seed_off_products``
loads their products into the copy and marks it ready.
"""

import contextlib
import json
from collections.abc import Generator, Mapping, Sequence
from pathlib import Path
from typing import Any, LiteralString, Protocol, cast

import psycopg

from foodable_api.core.food_source import read_canned_products

OFF_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "off"

__all__ = [
    "OFF_DIR",
    "ConnectionSeed",
    "canned_products",
    "copy_locked",
    "seed_off_products",
]


def canned_products() -> list[dict[str, Any]]:
    """The fixture products, read the way a parity run's api reads them."""
    return read_canned_products(OFF_DIR)


class _Exec(Protocol):
    def execute(self, query: str, params: Any = None) -> None: ...

    def scalar(self, query: str, params: Any = None) -> Any: ...


class ConnectionSeed:
    """``seed_off_products`` on an open autocommit connection (a template build)."""

    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self._conn = conn

    def execute(self, query: str, params: Any = None) -> None:
        self._conn.execute(cast("LiteralString", query), params)

    def scalar(self, query: str, params: Any = None) -> Any:
        row = self._conn.execute(cast("LiteralString", query), params).fetchone()
        return None if row is None else row[0]


def seed_off_products(
    db: _Exec, products: Sequence[Mapping[str, Any]], region: str = "us"
) -> None:
    """Replace the copy with ``products`` and mark it ready for ``region``.

    Truncates first, so one test cannot see another's rows.
    """
    db.execute("truncate public.off_products, public.off_import_seen")
    for product in products:
        code = product.get("code")
        if not isinstance(code, str) or not code:
            continue
        modified = product.get("last_modified_t")
        if isinstance(modified, bool) or not isinstance(modified, int):
            modified = 0
        db.execute(
            "insert into public.off_products (code, product, last_modified_t) "
            "values (%s, %s::jsonb, %s)",
            (code, json.dumps(product), modified),
        )
    count = db.scalar("select count(*) from public.off_products")
    db.execute(
        "insert into public.off_sync_state (id, region, ready, row_count) "
        "values (1, %s, true, %s) on conflict (id) do update set "
        "region = excluded.region, ready = true, delta_cursor = null, "
        "last_full_at = null, last_checked_at = null, row_count = excluded.row_count, "
        "last_run_at = null, last_error = null, retry_at = null",
        (region, count),
    )


@contextlib.contextmanager
def copy_locked(owner_url: str) -> Generator[None]:
    """Hold an exclusive lock on ``off_products`` from another connection, so every
    read or write of the copy waits until its statement times out."""
    with psycopg.connect(owner_url) as conn:
        conn.execute("lock table public.off_products in access exclusive mode")
        try:
            yield
        finally:
            conn.rollback()
