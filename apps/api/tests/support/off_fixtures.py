"""Canned Open Food Facts products for the local copy. No test reaches the network.

The same files the TypeScript recording served (``apps/server/tests/parity/network.ts``).
``seed_off_products`` loads them into the copy.
"""

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, cast

OFF_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "off"

__all__ = ["OFF_DIR", "canned_products", "seed_off_products"]


def canned_products() -> list[dict[str, Any]]:
    """The fixture products, ready to insert into ``off_products``."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(product: object) -> None:
        if not isinstance(product, dict):
            return
        row = cast("dict[str, Any]", product)
        code = row.get("code")
        if not isinstance(code, str) or not code or code in seen:
            return
        seen.add(code)
        out.append(row)

    for path in sorted(OFF_DIR.iterdir()):
        if not path.is_file():
            continue
        raw = json.loads(path.read_text(encoding="utf-8"))
        if path.name == "search.json":
            for item in raw.get("products", []):
                add(item)
        elif path.name.startswith("product-") and path.suffix == ".json":
            add(raw.get("product"))
    return out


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
        "insert into public.off_sync_state (id, region, ready, row_count) "
        "values (1, %s, true, %s) on conflict (id) do update set "
        "region = excluded.region, ready = true, delta_cursor = null, "
        "last_full_at = null, last_checked_at = null, row_count = excluded.row_count, "
        "last_run_at = null, last_error = null, retry_at = null",
        (region, count),
    )
