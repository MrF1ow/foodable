"""``python -m foodable_api.cli concepts-report``: the read-only report of what matching
foods to their ingredients does, on a real database.

The report asks the api's own matching for every answer, so the checks that matter are
that what it prints is what ``assign_concept`` and ``refresh_fallback`` then store, that
it writes nothing, and that it says so, and exits 1, when its numbers would mean
nothing."""

import logging
import os
import subprocess
import sys
import unicodedata
import uuid
from typing import Any

import psycopg
import psycopg_pool
import pytest

from foodable_api.cli import __main__ as cli_main
from foodable_api.cli import concepts_report
from foodable_api.cli.__main__ import main
from foodable_api.core.actor import SystemActor
from foodable_api.core.auth.viewer import Viewer
from foodable_api.core.db import db_failed, run
from foodable_api.core.errors import ApiError, Code
from foodable_api.domains.flags import service as flags
from foodable_api.domains.foods import service
from foodable_api.domains.foods.repository import FoodsStore
from tests.core.conftest import (
    HOUSEHOLD_ID,
    OTHER_HOUSEHOLD_ID,
    OWNER_ID,
    RealDb,
    seed_household,
)
from tests.domains.foods.conftest import (
    seed_import_copy,
    set_strict_macros,
    table_state,
)

CONCEPT_ENTRIES: dict[str, list[tuple[str, str]]] = {
    "en:oat": [(f"2000000000{n:03d}", f"Rolled oats {n}") for n in range(5)],
    "en:rice": [],
    "en:lentil": [],
    "en:bean": [],
    "en:pea": [],
}
FULL: dict[str, Any] = {
    "calories": 200,
    "protein_g": 10,
    "carbs_g": 20,
    "fat_g": 8,
    "nutrition_source": "manual",
    "nutrition_basis": "100g",
}


def add_food(
    real: RealDb,
    name: str,
    *,
    household: str = HOUSEHOLD_ID,
    day: int = 1,
    **columns: Any,
) -> str:
    """A food row with the given columns, made on a day of January 2026."""
    food_id = str(uuid.uuid4())
    names = ["id", "household_id", "kind", "name", "normalized_name", "created_at"]
    values: list[Any] = [
        food_id,
        household,
        "food",
        name,
        name.lower(),
        f"2026-01-{day:02d}T00:00:00Z",
    ]
    for column, value in columns.items():
        names.append(column)
        values.append(value)
    marks = ", ".join(["%s"] * len(values))
    real.execute(
        f"insert into public.foods ({', '.join(names)}) values ({marks})",  # noqa: S608
        values,
    )
    return food_id


def seed_foods(real: RealDb) -> None:
    """Foods of every answer the report gives: a name for one ingredient (twice, so a
    pair would merge), for several, and for none; one food with a product filed under
    it, one with numbers of its own, a pair of quick logs a merge would refuse."""
    seed_household(real)
    seed_import_copy(real, CONCEPT_ENTRIES)
    # Two entries fold to "rice": the name does not say which.
    real.execute(
        "insert into public.off_concepts (id, name_en, folded, folded_slug) "
        "values ('en:white-rice', 'Rice', 'rice', 'white rice')"
    )
    add_food(real, "Oats", day=1)
    add_food(real, "Oat", day=2)
    add_food(real, "Rice")
    add_food(real, "Mystery mix")
    add_food(real, "Beans", **FULL)
    lentils = add_food(real, "Lentils")
    add_food(real, "Lentils brand", generic_food_id=lentils, brand="Red Mill", **FULL)
    pea = add_food(real, "Pea", quick_logged=True, day=1, **FULL)
    add_food(real, "Peas", quick_logged=True, day=2, **FULL)
    add_food(real, "Pea jar", usual_product_id=pea)


async def store_concepts(real: RealDb) -> dict[str, str | None]:
    """What the match of each plain food's name gives, stored on it as the sync's first
    match does: ``assign_concept`` for every food that is matched by its name, and
    the two quick logs set by hand."""
    stored: dict[str, str | None] = {}
    async with run(SystemActor()) as tx:
        store = FoodsStore(tx)
        for food in await service.list_foods(store, HOUSEHOLD_ID):
            if service.concept_eligible(food):
                stored[food.name] = await service.assign_concept(store, food.name)
    for name, concept in stored.items():
        real.execute(
            "update public.foods set concept = %s, concept_source = 'name' "
            "where name = %s and household_id = %s",
            (concept, name, HOUSEHOLD_ID),
        )
    real.execute(
        "update public.foods set concept = 'en:pea', concept_source = 'name' "
        "where name in ('Pea', 'Peas')"
    )
    return stored


@pytest.fixture
async def seeded(real_db: RealDb) -> RealDb:
    seed_foods(real_db)
    await store_concepts(real_db)
    return real_db


async def home() -> concepts_report.Part:
    """The part of the seeded household (``seed_household`` makes a second, empty one)."""
    return next(
        p for p in await concepts_report.collect() if p.household_id == HOUSEHOLD_ID
    )


def names_in(part: concepts_report.Part) -> dict[str, tuple[str, ...]]:
    return {line.name: line.concepts for line in (*part.one, *part.several, *part.none)}


def printed_fallbacks(part: concepts_report.Part) -> dict[str, tuple[str, str]]:
    return {
        line.name: (kind, line.detail)
        for kind, lines in part.fallbacks.items()
        for line in lines
    }


async def test_the_printed_concepts_and_fallbacks_are_what_the_api_then_stores(
    seeded: RealDb,
) -> None:
    part = await home()
    matched = await store_concepts(seeded)

    # The names and the ingredient each gives are what ``assign_concept`` stores.
    printed = names_in(part)
    assert {name: (c[0] if len(c) == 1 else None) for name, c in printed.items()} == (
        matched
    )
    assert printed["Oats"] == printed["Oat"] == ("en:oat",)
    assert printed["Rice"] == ("en:rice", "en:white-rice")
    assert printed["Mystery mix"] == ()
    assert {line.name for line in part.several} == {"Rice"}

    # The fallbacks are what ``refresh_fallback`` stores once it has run.
    async with run(SystemActor()) as tx:
        store = FoodsStore(tx)
        before = {f.id: f for f in await service.list_foods(store, HOUSEHOLD_ID)}
        plain = [
            f.id
            for f in before.values()
            if f.generic_food_id is None and f.kind == "food"
        ]
        await service.refresh_fallback(store, HOUSEHOLD_ID, plain)
    async with run(SystemActor()) as tx:
        stored = await service.list_foods(FoodsStore(tx), HOUSEHOLD_ID)
    by_id = {f.id: f for f in stored}
    expected: dict[str, tuple[str, str]] = {}
    for food in stored:
        if food.id not in plain:
            continue
        if food.fallback_product_id:
            product = by_id[food.fallback_product_id]
            expected[food.name] = ("product", service.food_display_name(product))
        elif food.fallback_off_code:
            doc = food.fallback_document or {}
            expected[food.name] = (
                "off",
                f"{food.fallback_off_code} {doc.get('product_name')}",
            )
        else:
            expected[food.name] = ("none", "")
    shown = printed_fallbacks(part)
    assert set(shown) == set(expected)
    for name, (kind, detail) in expected.items():
        # A food with numbers of its own has no stored fallback, and its own section.
        assert shown[name][0].replace("own", "none") == kind, name
        if kind != "none":
            assert shown[name][1] == detail, name
    assert expected["Oats"][0] == "off"
    assert expected["Lentils"][0] == "product"
    assert expected["Beans"][0] == expected["Rice"][0] == "none"
    assert shown["Beans"] == ("own", "its own numbers")
    assert shown["Rice"][0] == "none"
    assert part.changed_fallbacks == len(
        [name for name, (kind, _) in expected.items() if kind != "none"]
    )


async def test_the_pairs_that_would_merge_and_the_ones_skipped_are_listed_apart(
    seeded: RealDb,
) -> None:
    part = await home()
    assert [(m.keep, m.drop, m.concept) for m in part.merges] == [
        ("Oats", "Oat", "en:oat")
    ]
    assert part.merges[0].numbers_from == "keep"
    assert [(m.keep, m.drop) for m in part.skipped] == [("Pea", "Peas")]
    assert (
        part.skipped[0].reason == "Pea came from a quick log. Edit its numbers first."
    )
    text = concepts_report.format_household(part)
    assert "Pairs that would merge: 1" in text
    assert (
        "Oats (no calories) <- Oat (no calories), en:oat; numbers: the kept food's"
        in (text)
    )
    assert "Pairs that would be skipped: 1" in text
    assert (
        "Pea (200 kcal) <- Peas (200 kcal), en:pea: Pea came from a quick log. "
        "Edit its numbers first."
    ) in text


async def test_the_report_writes_nothing_and_its_transaction_refuses_a_write(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = table_state(seeded)
    await concepts_report.collect()
    assert table_state(seeded) == before

    # A write inside the transaction the report reads in is refused by Postgres.
    async def writes(store: FoodsStore) -> None:
        await store.tx.execute("update public.foods set name = name || '!'")

    monkeypatch.setattr(concepts_report, "check_ready", writes)
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        await concepts_report.collect()
    assert table_state(seeded) == before


async def test_the_foods_without_numbers_are_the_ones_strict_macros_refuses(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, False)
    part = await home()
    viewer = Viewer(OWNER_ID, None, "s", HOUSEHOLD_ID, "Home", "owner")
    with pytest.raises(ApiError) as refused:
        await flags.set_flag(viewer, service.STRICT_MACROS, True)
    assert refused.value.code == Code.foods_without_numbers
    assert refused.value.ext["count"] == len(part.without_numbers)
    assert refused.value.ext["names"] == part.without_numbers[: flags.NAMES_SHOWN]
    assert {"Oats", "Rice", "Mystery mix", "Lentils"} <= set(part.without_numbers)
    assert "Beans" not in part.without_numbers

    # Once every one of them has its numbers the switch goes on, and none is listed.
    for name in part.without_numbers:
        seeded.execute(
            "update public.foods set calories = 100, protein_g = 1, carbs_g = 2, "
            "fat_g = 3, nutrition_source = 'manual' where name = %s",
            (name,),
        )
    state = await flags.set_flag(viewer, service.STRICT_MACROS, True)
    assert state.value is True
    after = await home()
    assert after.without_numbers == []
    assert "Foods without numbers: 0" in concepts_report.format_household(after)


def _example_lines(text: str, title: str) -> list[str]:
    """The indented lines under a section's heading."""
    lines = text.split("\n")
    start = next(i for i, line in enumerate(lines) if line.startswith(title)) + 1
    found: list[str] = []
    for line in lines[start:]:
        if not line.startswith("  "):
            break
        found.append(line)
    return found


async def test_a_section_prints_fifty_examples_and_its_true_count(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    seed_import_copy(real_db, CONCEPT_ENTRIES)
    for n in range(51):
        add_food(real_db, f"Plain food {n:02d}")
    part = await home()
    text = concepts_report.format_household(part)
    title = "Names that give no ingredient: 51 (first 50 shown)"
    assert title in text
    assert len(_example_lines(text, title)) == 50
    # The foods without numbers are not examples: every one is listed.
    numbers = _example_lines(text, "Foods without numbers: 51")
    assert len(numbers) == 51
    assert "Plain food 50" in numbers[-1]
    # A section under the limit shows its count alone.
    assert "Names that give one ingredient: 0\n" in text


async def test_two_households_get_a_part_each_and_one_gets_none(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    seed_import_copy(real_db, CONCEPT_ENTRIES)
    add_food(real_db, "Home food")
    real_db.execute(
        "delete from public.households where id = %s", (OTHER_HOUSEHOLD_ID,)
    )
    only = concepts_report.format_report(await concepts_report.collect())
    assert "Household" not in only
    assert "Home food" in only
    real_db.execute(
        "insert into public.households (id, name) values (%s, 'Elsewhere')",
        (OTHER_HOUSEHOLD_ID,),
    )
    add_food(real_db, "Other food", household=OTHER_HOUSEHOLD_ID)
    add_food(real_db, "Other food too", household=OTHER_HOUSEHOLD_ID)
    parts = await concepts_report.collect()
    assert sorted(p.household_id for p in parts) == [HOUSEHOLD_ID, OTHER_HOUSEHOLD_ID]
    by_household = {p.household_id: p for p in parts}
    assert set(names_in(by_household[HOUSEHOLD_ID])) == {"Home food"}
    assert set(names_in(by_household[OTHER_HOUSEHOLD_ID])) == {
        "Other food",
        "Other food too",
    }
    text = concepts_report.format_report(parts)
    first, second = (
        text.index(f"=== Household {household} ===")
        for household in (parts[0].household_id, parts[1].household_id)
    )
    assert first < second
    home = text[text.index(f"=== Household {HOUSEHOLD_ID} ===") :]
    assert home.index("Home food") < home.index(f"=== Household {OTHER_HOUSEHOLD_ID}")
    assert text.count("Foods without numbers: ") == 2


HOSTILE = [
    ("plain", "plain"),
    ("red \x1b[31mtext\x1b[0m end", "red text end"),
    ("title\x1b]0;owned\x07 x", "title x"),
    ("line\nbreak", "line break"),
    ("carriage\r\nreturn", "carriage return"),
    ("tab\tsep", "tab sep"),
    ("bell\x07 ring", "bell ring"),
    ("sep\u2028ar\u2029ator", "sep ar ator"),
    ("evil\u202egnp.exe", "evilgnp.exe"),
    ("isolate\u2066x\u2069", "isolatex"),
    ("mark\u200e\u200f\ufeffs", "marks"),
    ("c1\x9b31m code", "c1 code"),
    ("next\x85line", "next line"),
    ("del\x7fete", "delete"),
    ("  padded   name  ", "padded name"),
    ("é Ünï 日本 🍚", "é Ünï 日本 🍚"),
]


@pytest.mark.parametrize(("raw", "printed"), HOSTILE)
def test_control_characters_are_taken_out_of_a_name(raw: str, printed: str) -> None:
    assert concepts_report.clean(raw) == printed


async def test_no_name_prints_a_control_character(real_db: RealDb) -> None:
    seed_household(real_db)
    seed_import_copy(real_db, CONCEPT_ENTRIES)
    for raw, _ in HOSTILE:
        add_food(real_db, raw)
    part = await home()
    # A recipe's name and a reason are text too: they go through the same cleaning.
    part.skipped.append(
        concepts_report.MergeLine(
            "Keep\x1b[2J",
            "Drop\u202e",
            "en:x\n",
            None,
            1.5,
            "keep",
            "in\nrecipe \x1b[31mPilaf",
        )
    )
    part.fallbacks.setdefault("off", []).append(
        concepts_report.FallbackLine(
            "Off\rfood", "en:\x1b[0mx", "off", "123 Name\u202e\n"
        )
    )
    text = concepts_report.format_household(part)
    for line in text.split("\n"):
        bad = [
            ch
            for ch in line
            if unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
        ]
        assert not bad, (bad, line)
    for _, printed in HOSTILE:
        assert f"  {printed} -> none" in text
    assert "Keep (no calories) <- Drop (1.5 kcal), en:x: in recipe Pilaf" in text
    assert "Off food [en:x] -> 123 Name" in text


def cli(url: str | None) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    if url is not None:
        env["DATABASE_URL"] = url
    return subprocess.run(
        [sys.executable, "-m", "foodable_api.cli", "concepts-report"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def assert_refused(
    done: subprocess.CompletedProcess[str], reason: str, url: str
) -> None:
    assert done.returncode == 1
    assert done.stdout == ""
    assert done.stderr == f"concepts-report: {reason}\n"
    assert "Traceback" not in done.stderr
    assert url not in done.stderr


async def test_it_prints_the_report_and_exits_0(seeded: RealDb, tmp_path: Any) -> None:
    done = cli(seeded.owner_url)
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""
    (tmp_path / "report.txt").write_text(done.stdout)
    assert "Names that give one ingredient: " in done.stdout
    assert "Pairs that would merge: 1" in done.stdout
    assert done.stdout.rstrip().splitlines()[-1] == "Foods without numbers: 0"
    assert main(["concepts-report", "--now"]) == 2


@pytest.mark.parametrize(
    ("break_it", "reason"),
    [
        (
            "delete from public.off_concepts",
            "the ingredient list (off_concepts) is empty",
        ),
        (
            "update public.off_sync_state set concepts_assigned_at = null",
            "foods are not matched to their ingredients yet",
        ),
        (
            "delete from public.off_sync_state",
            "foods are not matched to their ingredients yet",
        ),
        (
            "update public.off_sync_state set kept_version = 0",
            "a full import is still rewriting the Open Food Facts copy "
            "(version 0, this release keeps 1)",
        ),
    ],
)
async def test_it_exits_1_with_one_line_when_its_numbers_would_mean_nothing(
    seeded: RealDb, break_it: str, reason: str
) -> None:
    seeded.execute(break_it)
    assert_refused(cli(seeded.owner_url), reason, seeded.owner_url)


async def test_it_exits_1_without_a_database_url() -> None:
    done = cli(None)
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr == "concepts-report: DATABASE_URL is not set\n"


def test_it_exits_1_with_one_line_when_the_database_cannot_be_reached(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    url = "postgresql://someone:hunter2pw@127.0.0.1:1/nowhere"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setattr(concepts_report, "CONNECT_TIMEOUT_S", 1)
    assert main(["concepts-report"]) == 1
    seen = capsys.readouterr()
    assert seen.out == ""
    assert seen.err == "concepts-report: the database cannot be reached\n"
    assert "hunter2pw" not in seen.err
    assert "127.0.0.1" not in seen.err


async def test_a_refused_read_exits_1_with_one_line_and_its_sqlstate(
    seeded: RealDb,
) -> None:
    seeded.execute("drop table public.off_concepts cascade")
    assert_refused(
        cli(seeded.owner_url),
        "the database refused a read (42P01)",
        seeded.owner_url,
    )


@pytest.mark.parametrize(
    "lost",
    [
        psycopg.OperationalError('server closed the connection at "10.9.8.7"'),
        psycopg.errors.AdminShutdown("terminating connection, 10.9.8.7"),
        psycopg_pool.PoolTimeout("couldn't get a connection after 10 sec"),
        psycopg.InterfaceError("the connection is closed"),
        TimeoutError("10.9.8.7"),
    ],
)
def test_a_connection_lost_midway_says_the_database_cannot_be_reached(
    lost: Exception, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def lose(_url: str) -> str:
        # What ``failing_as`` makes of a driver error in a read, and the bare error.
        if isinstance(lost, psycopg.Error):
            raise db_failed("read the ingredients", lost) from lost
        raise lost

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:hunter2pw@10.9.8.7/x")
    monkeypatch.setattr(cli_main, "_concepts_report", lose)
    assert main(["concepts-report"]) == 1
    seen = capsys.readouterr()
    assert seen.out == ""
    assert seen.err == "concepts-report: the database cannot be reached\n"
    # A bare driver error with no wrapper reads the same.
    if isinstance(lost, psycopg.Error):

        async def bare(_url: str) -> str:
            raise lost

        monkeypatch.setattr(cli_main, "_concepts_report", bare)
        assert main(["concepts-report"]) == 1
        assert capsys.readouterr().err == seen.err


@pytest.mark.parametrize("which", ["nothing listens", "no such database"])
def test_the_pools_own_log_lines_stay_out_and_come_back_after(
    which: str,
    pg: Any,
    real_db_name: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    url = (
        "postgresql://postgres@127.0.0.1:1/postgres"
        if which == "nothing listens"
        else pg.url_for("postgres", "nope_qa_missing")
    )
    pool_log = logging.getLogger(cli_main.POOL_LOGGER)
    before = pool_log.level
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setattr(concepts_report, "CONNECT_TIMEOUT_S", 1)
    caplog.set_level(logging.DEBUG)
    assert main(["concepts-report"]) == 1
    seen = capsys.readouterr()
    # Only our line: no host, port or database name from the pool's own log.
    assert seen.err == "concepts-report: the database cannot be reached\n"
    assert [r.getMessage() for r in caplog.records if r.name == "psycopg.pool"] == []
    assert pool_log.level == before
    assert pool_log.isEnabledFor(logging.WARNING)


def test_a_name_of_only_control_characters_prints_as_no_readable_name() -> None:
    assert concepts_report.clean("\x1b[31m\u202e\x07\n") == "(no readable name)"
    assert concepts_report.clean("") == "(no readable name)"
    assert concepts_report.clean("  Rice  ") == "Rice"
    part = concepts_report.Part("h")
    part.none.append(concepts_report.NameLine("\u2066\u2069", ()))
    part.skipped.append(
        concepts_report.MergeLine("\u202e", "\x00", "en:x", None, None, "keep", "why")
    )
    text = concepts_report.format_household(part)
    assert "  (no readable name) -> none" in text
    assert "  (no readable name) (no calories) <- (no readable name)" in text


async def test_foods_with_numbers_of_their_own_have_a_fallback_section_of_their_own(
    seeded: RealDb,
) -> None:
    text = concepts_report.format_household(await home())
    heading = "Fallback: not needed, the food has its own numbers: "
    own = _example_lines(text, heading)
    assert "  Beans [en:bean] -> its own numbers" in own
    assert f"{heading}{len(own)}\n" in text
    none = _example_lines(text, "Fallback: none: ")
    assert not any("Beans" in line for line in none)
    assert any(line.startswith("  Rice ") for line in none)
