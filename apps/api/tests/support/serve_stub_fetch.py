"""``python -m tests.support.serve_stub_fetch``: the api as ``foodable_api.serve`` runs
it, with the shared-recipe link fetcher replaced by a stub, for the web's database tests
(``apps/web/tests/db/recipes-shared-import.db.test.ts``) that drive a real api process
and cannot reach into it.

The stub answers what the JSON file named by ``FOODABLE_TEST_FETCH_STUB`` says at the
moment of each fetch, and appends each fetched URL to ``<that file>.calls``:

- ``{"ok": true, "body": "...", "status": 200, "contentType": "application/json"}``
- ``{"ok": false, "reason": "not_found", "status": 404}``
- ``{"throw": true}`` (a fetch the test says must not happen)

It is test support only: the image never runs it.
"""

import json
import os
from collections.abc import Callable, Sequence
from pathlib import Path

from foodable_api import serve
from foodable_api.core import safe_fetch, whatwg_url
from foodable_api.domains.recipes import service


class FileStubFetcher(safe_fetch.SafeFetcher):
    """A fetcher whose every answer comes from the stub file."""

    def __init__(self, path: Path) -> None:  # no network, no robots cache
        self._path = path

    async def robots_allows(self, url: str) -> bool:
        return True

    async def fetch_page(
        self,
        url: str,
        *,
        accept: Sequence[str],
        check_robots: bool = True,
        max_bytes: int = safe_fetch.DEFAULT_MAX_BYTES,
        timeout_s: float | None = None,
        allowed_hosts: Sequence[str] | None = None,
        redirect_allowed: Callable[[whatwg_url.Url], bool] | None = None,
    ) -> safe_fetch.FetchOutcome:
        with self._path.with_name(self._path.name + ".calls").open("a") as calls:
            calls.write(url + "\n")
        spec = json.loads(self._path.read_text())
        if spec.get("throw"):
            raise RuntimeError("no network expected")
        if spec.get("ok"):
            return safe_fetch.FetchOk(
                url=url,
                status=int(spec.get("status", 200)),
                content_type=str(spec.get("contentType", "application/json")),
                body=str(spec["body"]),
            )
        return safe_fetch.FetchFailed(
            spec["reason"], spec.get("status"), str(spec.get("detail", ""))
        )


def main() -> int:
    stub = os.environ.get("FOODABLE_TEST_FETCH_STUB")
    if not stub:
        raise SystemExit("FOODABLE_TEST_FETCH_STUB is not set")
    service.set_shared_recipe_fetcher_for_tests(FileStubFetcher(Path(stub)))
    return serve.main()


if __name__ == "__main__":
    raise SystemExit(main())
