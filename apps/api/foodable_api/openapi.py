"""``python -m foodable_api.openapi``: print the contract as OpenAPI JSON (I13).

``bun run contract:gen`` writes it to ``packages/contract/openapi.json`` and generates
the TypeScript types from it; CI regenerates both and fails on a diff. The spec is built
from the app without a database, and does not depend on the environment or the release
version, so it only changes when the api's routes or schemas do.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from foodable_api.core.config import Settings
from foodable_api.main import create_app


def build_spec() -> dict[str, Any]:
    # Nothing connects: the pools open lazily and only in the app's lifespan.
    settings = Settings.from_env(
        {
            "DATABASE_URL": "postgresql://contract@localhost/contract",
            "SESSION_SECRET": "c" * 32,
            "APP_ENV": "test",
        }
    )
    return create_app(settings).openapi()


def render(spec: dict[str, Any]) -> str:
    return json.dumps(spec, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print the api's OpenAPI contract.")
    parser.add_argument("--out", type=Path, help="write here instead of stdout")
    args = parser.parse_args(argv)
    text = render(build_spec())
    if args.out is None:
        sys.stdout.write(text)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
