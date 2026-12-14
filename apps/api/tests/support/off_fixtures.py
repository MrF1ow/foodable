"""Open Food Facts from canned JSON: no test reaches the network.

The same files the TypeScript recording served (``apps/server/tests/parity/network.ts``),
through the transport a parity run's api uses (``food_source.canned_transport``).
``seed_off_products`` loads those products into the local copy instead.
"""

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

import httpx

from foodable_api.core.food_source import (
    OFF_HOST,
    NetworkOffError,
    OffFoodSource,
    canned_transport,
)

OFF_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "off"

__all__ = ["OFF_DIR", "OFF_HOST", "NetworkOffError", "fixture_source", "requests"]

# Every request the fixture source answered, for the test that shows no call left.
requests: list[httpx.Request] = []


def fixture_source(user_agent: str | None = "Foodable tests") -> OffFoodSource:
    """The real client over a transport that serves the fixtures."""
    return OffFoodSource(
        user_agent, transport=canned_transport(OFF_DIR, requests.append)
    )


class _Exec(Protocol):
    def execute(self, query: str, params: Any = None) -> None: ...

    def scalar(self, query: str, params: Any = None) -> Any: ...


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
        "update public.off_sync_state set region = %s, ready = true, "
        "delta_cursor = null, last_full_at = null, last_checked_at = null, "
        "row_count = %s, last_run_at = null, last_error = null, retry_at = null "
        "where id = 1",
        (region, count),
    )
