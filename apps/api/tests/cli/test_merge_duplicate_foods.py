"""``python -m foodable_api.cli merge-duplicate-foods`` on a real database.

The expected output in ``tests/fixtures/merge_duplicate_foods/`` is what the TypeScript job
(``scripts/merge-duplicate-foods.ts`` at d3bb0311) printed for this same seed,
less the one line its database pool logged when no app URL was set: the Python
command prints the same report, byte for byte.
"""

import os
import subprocess
import sys
from pathlib import Path

from tests.cli.conftest import food, seed_duplicates
from tests.core.conftest import RealDb

EXPECTED = Path(__file__).parents[1] / "fixtures" / "merge_duplicate_foods"


def _cli(*args: str, url: str | None) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    if url is not None:
        env["DATABASE_URL"] = url
    return subprocess.run(
        [sys.executable, "-m", "foodable_api.cli", "merge-duplicate-foods", *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _expected(name: str) -> str:
    return (EXPECTED / f"{name}.txt").read_text()


def _live_ids(real: RealDb) -> list[str]:
    return [
        str(r[0])
        for r in real.rows(
            "select id::text from public.foods where archived_at is null order by id"
        )
    ]


def test_a_dry_run_prints_the_plan_and_writes_nothing(real_db: RealDb) -> None:
    seed_duplicates(real_db)
    before = _live_ids(real_db)
    done = _cli(url=real_db.owner_url)
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout == _expected("dry")
    assert _live_ids(real_db) == before


def test_json_prints_the_report_as_the_ts_job_did(real_db: RealDb) -> None:
    seed_duplicates(real_db)
    done = _cli("--dry-run", "--json", url=real_db.owner_url)
    assert done.returncode == 0
    assert done.stdout == _expected("dryjson")


def test_apply_merges_each_pair_and_a_second_run_finds_none(real_db: RealDb) -> None:
    seed_duplicates(real_db)
    done = _cli("--apply", url=real_db.owner_url)
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout == _expected("apply")
    live = _live_ids(real_db)
    for dropped in (2, 4, 10, 16):
        assert food(dropped) not in live
    for kept in (1, 3, 9, 15, 13, 14):
        assert food(kept) in live
    # The dropped name became an alias of the kept food.
    assert real_db.scalar(
        "select food_id::text from public.food_aliases where alias = 'brown-rice'"
    ) == food(1)
    again = _cli("--apply", "--json", url=real_db.owner_url)
    assert again.returncode == 0
    assert again.stdout == _expected("again")


def test_a_failed_merge_is_reported_and_exits_1(real_db: RealDb) -> None:
    seed_duplicates(real_db)
    # A merge that cannot write: the trigger refuses archiving the dropped rice.
    real_db.execute(
        "create function pg_temp_refuse() returns trigger language plpgsql as $$ "
        "begin if new.archived_at is not null and old.id = "
        f"'{food(2)}'::uuid then raise exception 'refused for the test'; end if; "
        "return new; end $$"
    )
    real_db.execute(
        "create trigger refuse_rice before update on public.foods "
        "for each row execute function pg_temp_refuse()"
    )
    done = _cli("--apply", url=real_db.owner_url)
    assert done.returncode == 1
    assert "  result: failed — " in done.stdout
    assert "refused for the test" in done.stdout
    assert done.stdout.rstrip().endswith("Summary: merged 3, failed 1, skipped 3.")
    assert food(2) in _live_ids(real_db)


def test_flags_and_settings_answer_as_the_ts_job_did() -> None:
    usage = (
        "Usage: bun run foods:merge-duplicates [--dry-run] [--apply] [--json] [--help]\n"
        "\n"
        "  --dry-run   Plan merges only (default)\n"
        "  --apply     Execute merges\n"
        "  --json      Print JSON report\n"
        "  --help      Show this message"
    )
    shown = _cli("--help", url=None)
    assert (shown.returncode, shown.stdout) == (0, usage + "\n")
    bogus = _cli("--force", url=None)
    assert (bogus.returncode, bogus.stderr) == (
        2,
        f"{usage}\n\nUnknown flag: --force\n",
    )
    both = _cli("--apply", "--dry-run", url=None)
    assert (both.returncode, both.stderr) == (
        2,
        f"{usage}\n\n--apply and --dry-run together are not allowed.\n",
    )
    unset = _cli(url=None)
    assert (unset.returncode, unset.stderr) == (1, "DATABASE_URL is not set\n")


def test_an_unknown_command_is_refused() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "foodable_api.cli", "nope"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 2
    assert done.stderr.endswith("Unknown command: nope\n")
