"""``python -m foodable_api.cli merge-duplicate-foods`` on a real database.

The expected output in ``tests/fixtures/merge_duplicate_foods/`` is what the TypeScript job
(``scripts/merge-duplicate-foods.ts`` at d3bb0311) printed for this same seed,
less the one line its database pool logged when no app URL was set: the Python
command prints the same report, byte for byte.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from foodable_api.core.actor import SystemActor
from foodable_api.core.db import run
from foodable_api.domains.foods import service
from foodable_api.domains.foods.repository import FoodsStore
from tests.cli.conftest import food, seed_duplicates
from tests.core.conftest import HOUSEHOLD_ID, OWNER_ID, RealDb, seed_household
from tests.domains.recipes.conftest import plan_day
from tests.domains.recipes.test_routes import (
    _eat,  # pyright: ignore[reportPrivateUsage]
    _totals,  # pyright: ignore[reportPrivateUsage]
    call,
)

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


# ---- the follow-up a merge runs once it has committed

KEEP = "00000000-0000-4000-8000-0f0000000a01"
DROP = "00000000-0000-4000-8000-0f0000000a02"
OATLY = "00000000-0000-4000-8000-0f0000000a03"


def _seed_oat_milk(real: RealDb) -> None:
    """Two plain foods of one name: "Oat milk" (older, kept) holds no numbers, and
    "Oat-milk" reads 46 kcal and 1 g of protein through the product it holds, Oatly,
    the pick stored on it as the backfill stores one."""
    for food_id, name, created in (
        (KEEP, "Oat milk", "2026-01-01T00:00:00Z"),
        (DROP, "Oat-milk", "2026-01-02T00:00:00Z"),
    ):
        real.execute(
            "insert into public.foods (id, household_id, kind, name, normalized_name, "
            "default_unit, created_at) values (%s, %s, 'food', %s, lower(%s), 'ml', %s)",
            (food_id, HOUSEHOLD_ID, name, name, created),
        )
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "generic_food_id, calories, protein_g, carbs_g, fat_g, nutrition_basis, "
        "nutrition_source) values (%s, %s, 'food', 'Oatly', 'oatly', %s, 46, 1, 6.6, "
        "1.5, '100ml', 'manual')",
        (OATLY, HOUSEHOLD_ID, DROP),
    )
    real.execute(
        "update public.foods set fallback_product_id = %s where id = %s", (OATLY, DROP)
    )


async def _effective(food_id: str) -> tuple[float | None, float | None]:
    async with run(SystemActor()) as tx:
        found = await service.effective_foods_by_ids(
            FoodsStore(tx), HOUSEHOLD_ID, [food_id]
        )
    eaten = found[food_id].food
    return eaten.calories, eaten.protein_g


async def _plan_a_meal_of(
    real: RealDb, name: str, food_id: str, day: str, unit: str = "ml"
) -> str:
    """A recipe of 200 ml (or ``unit``) of this food, and a meal of it planned for
    ``day``."""
    made = await call(
        real, OWNER_ID, "POST", "/recipes", {"name": name, "yield_portions": 1}
    )
    assert made.status_code == 201, made.text
    recipe = made.json()["id"]
    added = await call(
        real,
        OWNER_ID,
        "POST",
        f"/recipes/{recipe}/ingredients",
        {"food_id": food_id, "amount": 200, "unit": unit},
    )
    assert added.status_code == 201, added.text
    return await _eat(real, OWNER_ID, recipe, day)


async def test_the_kept_food_reads_the_numbers_of_the_product_it_took_in(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    _seed_oat_milk(real_db)
    assert await _effective(KEEP) == (None, None)
    done = _cli("--apply", url=real_db.owner_url)
    assert (done.returncode, done.stderr) == (0, "")
    assert 'KEEP "Oat milk"' in done.stdout
    assert (
        real_db.scalar(
            "select generic_food_id::text from public.foods where id = %s", (OATLY,)
        )
        == KEEP
    )
    assert await _effective(KEEP) == (46, 1)


async def test_planned_recipe_meals_of_either_food_carry_what_the_recipe_makes_now(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    _seed_oat_milk(real_db)
    day = plan_day(3)
    of_kept = await _plan_a_meal_of(real_db, "Oat porridge", KEEP, day)
    of_dropped = await _plan_a_meal_of(real_db, "Oat latte", DROP, day)
    # 200 ml: the dropped food's recipe made 92 kcal and 2 g of protein, the kept one's
    # none, before the merge.
    assert _totals(real_db, of_dropped)[:2] == (92, 2)
    assert _totals(real_db, of_kept)[:2] == (None, None)
    done = _cli("--apply", url=real_db.owner_url)
    assert (done.returncode, done.stderr) == (0, "")
    # Both recipes read the kept food now, and a meal logged after the merge says
    # what each makes.
    fresh_kept = await _plan_a_meal_of(real_db, "Oat porridge again", KEEP, day)
    assert _totals(real_db, fresh_kept)[:2] == (92, 2)
    assert _totals(real_db, of_kept) == _totals(real_db, fresh_kept)
    assert _totals(real_db, of_dropped) == _totals(real_db, fresh_kept)


OAT_CODE = "7394376616228"
OAT_MILK = (46, 1, 6.6, 1.5)


async def _seed_oat_milk_from_off(real: RealDb, shape: str) -> None:
    """ "Oat milk" (older, kept) holds no numbers, and "Oat-milk" reads 46 kcal, 1 g of
    protein, 6.6 g of carbs and 1.5 g of fat through the pair it stores from the
    Open Food Facts copy: with its own code and the first three of them of its own
    (``typed``), or with none of its own, matched by its concept (``concept``)."""
    document = json.dumps(
        {
            "product_name": "Oat milk",
            "nutriments": {
                "energy-kcal_100g": 46,
                "proteins_100g": 1,
                "carbohydrates_100g": 6.6,
                "fat_100g": 1.5,
            },
        }
    )
    # An ingredient with fewer than three rows reads none: two older rows of the same
    # numbers stand beside it and lose every tie to it.
    for code, modified in ((OAT_CODE, 1), ("7394376616229", 0), ("7394376616230", 0)):
        real.execute(
            "insert into public.off_products (code, product, last_modified_t, concept) "
            "values (%s, %s::jsonb, %s, 'en:milk-substitute')",
            (code, document, modified),
        )
    own: dict[str, Any] = {}
    if shape == "typed":
        own = {
            "off_source_id": OAT_CODE,
            "nutrition_source": "openfoodfacts",
            "nutrition_basis": "100g",
            "calories": 46,
            "protein_g": 1,
            "carbs_g": 6.6,
        }
    for food_id, name, created, fields in (
        (KEEP, "Oat milk", "2026-01-01T00:00:00Z", {}),
        (DROP, "Oat-milk", "2026-01-02T00:00:00Z", own),
    ):
        columns = ", ".join(
            [
                "id",
                "household_id",
                "kind",
                "name",
                "normalized_name",
                "created_at",
                *fields,
            ]
        )
        marks = ", ".join(["%s"] * (6 + len(fields)))
        real.execute(
            f"insert into public.foods ({columns}) values ({marks})",  # noqa: S608
            (
                food_id,
                HOUSEHOLD_ID,
                "food",
                name,
                name.lower(),
                created,
                *fields.values(),
            ),
        )
    if shape == "concept":
        real.execute(
            "update public.foods set concept = 'en:milk-substitute', "
            "concept_source = 'name' where id = %s",
            (DROP,),
        )
    async with run(SystemActor()) as tx:
        await service.refresh_fallback(FoodsStore(tx), HOUSEHOLD_ID, [DROP])
    assert (
        real.scalar("select fallback_off_code from public.foods where id = %s", (DROP,))
        == OAT_CODE
    )


async def _reads(food_id: str) -> tuple[float | None, ...]:
    async with run(SystemActor()) as tx:
        found = await service.effective_foods_by_ids(
            FoodsStore(tx), HOUSEHOLD_ID, [food_id]
        )
    eaten = found[food_id].food
    return eaten.calories, eaten.protein_g, eaten.carbs_g, eaten.fat_g


@pytest.mark.parametrize("shape", ["typed", "concept"])
async def test_the_kept_food_reads_the_numbers_the_dropped_food_read_from_open_food_facts(
    real_db: RealDb, shape: str
) -> None:
    seed_household(real_db)
    await _seed_oat_milk_from_off(real_db, shape)
    day = plan_day(3)
    # one reference each, so the older food is kept
    of_kept = await _plan_a_meal_of(real_db, "Oat porridge", KEEP, day, "g")
    of_dropped = await _plan_a_meal_of(real_db, "Oat latte", DROP, day, "g")
    held = _totals(real_db, of_dropped)
    assert held[:4] == (92, 2, 13.2, 3)
    assert _totals(real_db, of_kept)[:4] == (None, None, None, None)
    assert await _reads(DROP) == OAT_MILK
    assert await _reads(KEEP) == (None, None, None, None)
    done = _cli("--apply", url=real_db.owner_url)
    assert (done.returncode, done.stderr) == (0, "")
    assert 'KEEP "Oat milk"' in done.stdout
    assert await _reads(KEEP) == OAT_MILK
    # both meals say what the dropped food's recipe said
    assert _totals(real_db, of_dropped) == held
    assert _totals(real_db, of_kept) == held


def _refuse_writes(real: RealDb, table: str, when: str) -> None:
    """Make the database refuse these writes from now on (the seeding is done)."""
    real.execute(
        "create function refuse_for_the_test() returns trigger language plpgsql as $$ "
        "begin raise exception 'refused for the test'; end $$"
    )
    real.execute(
        f"create trigger refuse_for_the_test after update on public.{table} "
        f"for each row when ({when}) execute function refuse_for_the_test()"
    )


@pytest.mark.parametrize(
    ("table", "when", "said"),
    [
        pytest.param(
            "meal_items", "true", "re-snapshot of recipe .* meals failed", id="meals"
        ),
        pytest.param(
            "foods",
            "new.fallback_product_id is not null "
            "and new.fallback_product_id is distinct from old.fallback_product_id",
            "fallbacks were not chosen again after foods",
            id="fallbacks",
        ),
    ],
)
async def test_a_follow_up_that_fails_leaves_the_merge_merged_and_the_others_running(
    real_db: RealDb, table: str, when: str, said: str
) -> None:
    seed_duplicates(real_db)
    _seed_oat_milk(real_db)
    await _plan_a_meal_of(real_db, "Oat porridge", KEEP, plan_day(3))
    _refuse_writes(real_db, table, when)
    done = _cli("--apply", url=real_db.owner_url)
    # The merges are committed and the report says so: five pairs, none failed.
    assert done.returncode == 0
    assert done.stdout.count("  result: merged\n") == 5
    assert done.stdout.rstrip().endswith("Summary: merged 5, failed 0, skipped 3.")
    live = _live_ids(real_db)
    for dropped in (2, 4, 10, 16):
        assert food(dropped) not in live
    assert DROP not in live
    # The line a person reads is on stderr, with the cause.
    assert re.search(said, done.stderr), done.stderr
    assert "refused for the test" in done.stderr
    # A second run finds nothing to merge and so does not run the follow-up again,
    # though the database still refuses it.
    again = _cli("--apply", url=real_db.owner_url)
    assert (again.returncode, again.stderr) == (0, "")
    assert again.stdout.rstrip().endswith("Summary: merged 0, failed 0, skipped 3.")


# ---- a quick log in the job: an ordinary food is kept over it, and no food takes its
# numbers or its weight for one piece


def _two_rices(
    real: RealDb, older: dict[str, Any], newer: dict[str, Any]
) -> tuple[str, str]:
    seed_household(real)
    ids = (food(31), food(32))
    for food_id, name, created, spec in (
        (ids[0], "Brown rice", "2026-01-01T08:00:00Z", older),
        (ids[1], "Brown-rice", "2026-01-02T08:00:00Z", newer),
    ):
        real.execute(
            "insert into public.foods (id, household_id, kind, name, normalized_name, "
            "default_unit, calories, protein_g, carbs_g, fat_g, nutrition_source, "
            "nutrition_basis, quick_logged, grams_per_each, created_at) values "
            "(%s, %s, 'food', %s, lower(%s), 'g', %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                food_id,
                HOUSEHOLD_ID,
                name,
                name,
                spec.get("calories"),
                spec.get("protein_g"),
                spec.get("carbs_g"),
                spec.get("fat_g"),
                "manual" if spec.get("calories") is not None else None,
                "100g" if spec.get("calories") is not None else None,
                spec.get("quick_logged", False),
                spec.get("grams_per_each"),
                created,
            ),
        )
    return ids


# The same four numbers: the job leaves two foods whose numbers differ alone.
ORDINARY = {"calories": 250, "protein_g": 12, "carbs_g": 30, "fat_g": 9}
SERVING = ORDINARY


@pytest.mark.parametrize(
    ("older", "newer", "kept", "expected"),
    [
        pytest.param(
            {**ORDINARY, "grams_per_each": None},
            {**SERVING, "quick_logged": True, "grams_per_each": 340},
            0,
            (250, False, None),
            id="an ordinary food takes neither a dropped quick log's numbers nor its weight",
        ),
        pytest.param(
            {**SERVING, "quick_logged": True, "grams_per_each": 340},
            {**ORDINARY, "grams_per_each": None},
            1,
            (250, False, None),
            id="an ordinary food is kept over an older quick log",
        ),
        pytest.param(
            {**SERVING, "quick_logged": True, "grams_per_each": 340},
            {**SERVING, "quick_logged": True, "grams_per_each": None},
            0,
            (250, True, 340),
            id="of two quick logs the older keeps its numbers, its mark and its weight",
        ),
        pytest.param(
            {**SERVING, "quick_logged": True, "grams_per_each": None},
            {**SERVING, "quick_logged": True, "grams_per_each": 340},
            0,
            (250, True, None),
            id="a kept quick log takes no weight from the quick log it merges",
        ),
        pytest.param(
            {"grams_per_each": None},
            {**SERVING, "quick_logged": True, "grams_per_each": 340},
            0,
            (None, False, None),
            id="a food with no numbers takes none of a dropped quick log's",
        ),
    ],
)
def test_the_job_keeps_an_ordinary_food_over_a_quick_log_and_passes_none_of_its_numbers_on(
    real_db: RealDb,
    older: dict[str, Any],
    newer: dict[str, Any],
    kept: int,
    expected: tuple[float | None, bool, float | None],
) -> None:
    ids = _two_rices(real_db, older, newer)
    done = _cli("--apply", url=real_db.owner_url)
    assert (done.returncode, done.stderr) == (0, "")
    assert "merged 1" in done.stdout, done.stdout
    (row,) = real_db.rows(
        "select id::text, calories::float8, quick_logged, grams_per_each::float8 "
        "from public.foods where archived_at is null and id = any(%s::uuid[])",
        (list(ids),),
    )
    assert row == (ids[kept], *expected)
