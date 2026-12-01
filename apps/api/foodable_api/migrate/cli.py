"""``python -m foodable_api.migrate [--list] [--dir PATH]``.

Reads only ``DATABASE_URL``, the owner's: migrations need the privileges the app's
role does not have, and the migrate step (pre-deploy, compose, ``db:dev``) is handed
no other settings. ``--list`` prints ``applied  <file>`` and ``pending  <file>`` lines
and changes nothing; without it every pending file is applied.
"""

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence
from pathlib import Path

import psycopg

from foodable_api.core.db import Pools
from foodable_api.migrate.errors import MigrationError
from foodable_api.migrate.runner import (
    list_migrations,
    migrate,
    with_client_keepalives,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m foodable_api.migrate",
        description="Apply the pending files of db/migrations to DATABASE_URL.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="show applied and pending files and change nothing",
    )
    parser.add_argument(
        "--dir",
        type=Path,
        default=None,
        help="the folder of .sql files (default: db/migrations of the repo)",
    )
    return parser


def _say(line: str) -> None:
    print(line, flush=True)


async def _run(url: str, *, list_only: bool, directory: Path | None) -> None:
    pools = await Pools.open(with_client_keepalives(url), None)
    try:
        if list_only:
            listing = await list_migrations(pools.owner, directory)
            for label in listing.applied:
                _say(f"applied  {label}")
            for label in listing.pending:
                _say(f"pending  {label}")
            return
        applied = await migrate(pools.owner, directory=directory, log=_say)
        if not applied:
            _say("nothing to apply")
    finally:
        await pools.close()


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 1
    try:
        asyncio.run(_run(url, list_only=args.list, directory=args.dir))
    # A pool that cannot get a connection raises PoolTimeout, a psycopg.OperationalError.
    # A --dir that is missing or unreadable (or any other file error) is a plain
    # message too, not a traceback.
    except (MigrationError, psycopg.Error, OSError) as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    # Ctrl-C: the file in flight rolls back with its connection, so one line will do.
    except KeyboardInterrupt:
        print("error: interrupted", file=sys.stderr)
        return 130
    return 0
