"""``python -m foodable_api.cli <command>``: the api's operator commands.

``merge-duplicate-foods [--dry-run] [--apply] [--json] [--help]`` merges the
duplicate foods of every household (``bun run foods:merge-duplicates`` runs it).
A dry run is the default and writes nothing. It reads only ``DATABASE_URL``, the
owner's: the job runs as the system across households.
"""

import asyncio
import json
import os
import sys
from collections.abc import Sequence

import psycopg

from foodable_api.cli import merge_duplicate_foods as merge_job
from foodable_api.core import db
from foodable_api.core.db import Pools
from foodable_api.migrate.runner import with_client_keepalives

COMMANDS = ("merge-duplicate-foods",)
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


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help"}:
        print(USAGE)
        return 0 if args else 2
    command, rest = args[0], args[1:]
    if command == "merge-duplicate-foods":
        return merge_duplicate_foods(rest)
    print(f"{USAGE}\n\nUnknown command: {command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
