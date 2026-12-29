"""``python -m foodable_api.cli <command>``: the api's operator commands.

``merge-duplicate-foods [--dry-run] [--apply] [--json] [--help]`` merges the
duplicate foods of every household (``bun run foods:merge-duplicates`` runs it).
A dry run is the default and writes nothing. It reads only ``DATABASE_URL``, the
owner's: the job runs as the system across households.

``concepts-report`` prints what matching foods to their ingredients would do, in a
transaction the database holds read-only (it writes nothing, and takes no arguments).
"""

import asyncio
import io
import json
import logging
import os
import sys
from collections.abc import Sequence

import psycopg

from foodable_api.cli import concepts_report as concepts_job
from foodable_api.cli import merge_duplicate_foods as merge_job
from foodable_api.core import db
from foodable_api.core.db import Pools
from foodable_api.migrate.runner import with_client_keepalives

# The logger of psycopg's pool, which words every failed connect with the address.
POOL_LOGGER = "psycopg.pool"
COMMANDS = ("merge-duplicate-foods", "concepts-report")
USAGE = "Usage: python -m foodable_api.cli <command> [options]\n\nCommands:\n  " + (
    "\n  ".join(COMMANDS)
)


async def _merge_duplicate_foods(url: str, *, apply: bool) -> merge_job.Report:
    pools = await Pools.open(with_client_keepalives(url), None)
    db.install(pools)
    try:
        return await merge_job.run_job(apply=apply)
    finally:
        db.uninstall()
        await pools.close()


async def _concepts_report(url: str) -> str:
    pools = await Pools.open(
        with_client_keepalives(url),
        None,
        connect_timeout=concepts_job.CONNECT_TIMEOUT_S,
    )
    db.install(pools)
    try:
        return concepts_job.format_report(await concepts_job.collect())
    finally:
        db.uninstall()
        await pools.close()


def merge_duplicate_foods(argv: Sequence[str]) -> int:
    parsed = merge_job.parse_args(argv)
    if isinstance(parsed, str):
        print(parsed, file=sys.stderr)
        return 2
    apply, as_json, show_help = parsed
    if show_help:
        print(merge_job.USAGE)
        return 0
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 1
    try:
        report = asyncio.run(_merge_duplicate_foods(url, apply=apply))
    except psycopg.Error as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(report.wire(), indent=2, ensure_ascii=False))
    else:
        print(merge_job.format_report(report))
    return 1 if report.failed_count > 0 else 0


def _failure_reason(err: BaseException) -> str:
    """Why the report could not be read, without the message of the driver (it names the
    host, the port and the database). A connection that was never made or was lost, the
    pool's timeout included, is "cannot be reached"; a read the server refused keeps its
    sqlstate."""
    cause = err.__cause__ if isinstance(err, db.DatabaseError) else err
    if cause is None or isinstance(
        cause, psycopg.OperationalError | psycopg.InterfaceError | OSError
    ):
        return "the database cannot be reached"
    sqlstate = cause.sqlstate if isinstance(cause, psycopg.Error) else None
    return f"the database refused a read ({sqlstate or type(cause).__name__})"


def concepts_report(argv: Sequence[str]) -> int:
    """Exit 0 with the report on stdout; exit 1 with one ``concepts-report: <reason>``
    line on stderr, never the connection string and never a stack trace."""
    if argv:
        print(f"{concepts_job.USAGE}\n\nIt takes no arguments.", file=sys.stderr)
        return 2
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        print("concepts-report: DATABASE_URL is not set", file=sys.stderr)
        return 1
    # The pool logs every failed connect (host, port, database) before it gives up; the
    # one line below says it, so the logger is quiet for this command and put back.
    pool_log = logging.getLogger(POOL_LOGGER)
    level = pool_log.level
    pool_log.setLevel(logging.CRITICAL + 1)
    try:
        report = asyncio.run(_concepts_report(url))
    except concepts_job.ReportError as refused:
        print(f"concepts-report: {refused}", file=sys.stderr)
        return 1
    except (psycopg.Error, db.DatabaseError, OSError) as err:
        print(f"concepts-report: {_failure_reason(err)}", file=sys.stderr)
        return 1
    finally:
        pool_log.setLevel(level)
    out: object = sys.stdout
    if isinstance(out, io.TextIOWrapper):
        out.reconfigure(errors="replace")
    print(report)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help"}:
        print(USAGE)
        return 0 if args else 2
    command, rest = args[0], args[1:]
    if command == "merge-duplicate-foods":
        return merge_duplicate_foods(rest)
    if command == "concepts-report":
        return concepts_report(rest)
    print(f"{USAGE}\n\nUnknown command: {command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
