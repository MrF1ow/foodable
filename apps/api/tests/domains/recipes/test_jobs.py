"""The draft sweep: a draft past its 7 days goes, silently; a fresh draft, a saved
recipe and another household's draft stay; the registry runs it daily."""

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from foodable_api.core import clock
from foodable_api.core.actor import UserActor
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.domains.kitchen import service as kitchen_service
from foodable_api.domains.profile import service as profile
from foodable_api.domains.recipes import jobs
from foodable_api.registry import DOMAINS
from tests.core.conftest import (
    HOUSEHOLD_ID,
    MEMBER_ID,
    OTHER_HOUSEHOLD_ID,
    OTHER_OWNER_ID,
    RealDb,
    auth_app,
    served,
)
from tests.domains.kitchen.conftest import EGGS, FRIDGE, MILK
from tests.domains.kitchen.conftest import STORE as KITCHEN_STORE
from tests.domains.nutrition.conftest import (
    no_failed_food_follow,  # noqa: F401  # pyright: ignore[reportUnusedImport]  # autouse: a failed food follow fails the test
)
from tests.domains.recipes.conftest import OWNER_ID, api_step, plan_day
from tests.domains.recipes.test_routes import (
    _eat,  # pyright: ignore[reportPrivateUsage]
    _set_eggs,  # pyright: ignore[reportPrivateUsage]
    _totals,  # pyright: ignore[reportPrivateUsage]
    call,
    omelette,
)
from tests.support.pg import TempPostgres


def _draft(name: str) -> dict[str, object]:
    return {
        "op": "import",
        "name": name,
        "yield": 1,
        "text": f"{name}\n2 eggs",
        "lines": [{"name": "eggs", "amount": 2, "unit": "each", "food": EGGS}],
    }


async def test_only_drafts_past_their_expiry_are_swept(kitchen: RealDb) -> None:
    for name in ("Old draft", "New draft"):
        assert await api_step(_draft(name)) == "ok"
    assert await api_step({"op": "create", "name": "Saved", "yield": 1}) == "ok"
    kitchen.execute(
        "update public.recipes set draft_expires_at = now() - interval '1 minute' "
        "where name = 'Old draft'"
    )
    kitchen.execute(
        "insert into public.recipes (household_id, creator_id, name, yield_portions, "
        "verification, draft_expires_at) values (%s, %s, 'Theirs', 1, 'unverified', "
        "now() - interval '1 day')",
        (OTHER_HOUSEHOLD_ID, OTHER_OWNER_ID),
    )
    assert await jobs.sweep_expired_drafts() == 2
    assert kitchen.rows(
        "select name from public.recipes where household_id = %s order by name",
        (HOUSEHOLD_ID,),
    ) == [("New draft",), ("Saved",)]
    assert kitchen.scalar("select count(*) from public.recipe_imports") == 1
    # A second run finds nothing more.
    assert await jobs.sweep_expired_drafts() == 0


async def test_expired_fetch_memory_is_swept_and_a_410_is_kept(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(jobs, "FETCH_MEMORY_SWEEP_BATCH", 2)
    for i, (h, expires) in enumerate(
        [(HOUSEHOLD_ID, "-1 minute")] * 3
        + [(HOUSEHOLD_ID, "1 day"), (OTHER_HOUSEHOLD_ID, "-1 day")]
    ):
        kitchen.execute(
            "insert into public.fetch_host_refusals (household_id, host, status, "
            "refused_at, expires_at) values (%s, %s, 403, now() - interval '8 days', "
            "now() + %s::interval)",
            (h, f"h{i}.example", expires),
        )
    for i, (status, expires) in enumerate(
        [(404, "-1 minute"), (404, "-2 days"), (404, "1 day"), (410, None)]
    ):
        kitchen.execute(
            "insert into public.dead_links (household_id, url_hash, url, status, "
            "seen_at, expires_at) values (%s, %s, %s, %s, now() - interval '31 days', "
            "now() + %s::interval)",
            (HOUSEHOLD_ID, f"{i:064x}", f"https://gone.example/{i}", status, expires),
        )
    # Four expired refusals (two batches and a short one), two expired 404s.
    assert await jobs.sweep_fetch_memory() == 6
    assert kitchen.rows("select host from public.fetch_host_refusals") == [
        ("h3.example",)
    ]
    assert kitchen.rows(
        "select status, expires_at is null from public.dead_links order by status"
    ) == [(404, False), (410, True)]
    assert await jobs.sweep_fetch_memory() == 0


def test_the_recipes_domain_runs_its_two_sweeps_and_the_resnapshot_daily() -> None:
    (recipes,) = [d for d in DOMAINS if d.name == "recipes"]
    assert recipes.jobs == (
        jobs.DRAFT_SWEEP_JOB,
        jobs.FETCH_MEMORY_SWEEP_JOB,
        jobs.FALLBACK_RESNAPSHOT_JOB,
    )
    assert jobs.DRAFT_SWEEP_JOB.name == "recipe-draft-sweep"
    assert jobs.DRAFT_SWEEP_JOB.every == timedelta(days=1)
    assert jobs.FETCH_MEMORY_SWEEP_JOB.every == timedelta(days=1)
    assert jobs.FETCH_MEMORY_SWEEP_JOB.first_after == timedelta(seconds=60)
    assert jobs.FALLBACK_RESNAPSHOT_JOB.name == "recipe-fallback-resnapshot"
    assert jobs.FALLBACK_RESNAPSHOT_JOB.every == timedelta(days=1)
    assert jobs.FALLBACK_RESNAPSHOT_JOB.first_after == timedelta(minutes=2)


# ---- the meals planned before the backfill that stores fallbacks ------------------


async def _meals_planned_before_the_pick_was_stored(
    kitchen: RealDb, typed: list[str] | None = None
) -> tuple[str, str, str, str]:
    """An omelette of the plain food EGGS (no numbers of its own) and milk, planned
    for three days: a day ahead, hand-edited one ahead, and yesterday. The pick the
    backfill stores (a product with four macros) comes after, by SQL, as the
    migration writes it: nothing re-snapshots the meals. Returns the recipe and the
    three meals. ``typed``, when given, gets one more planned meal whose item's
    totals a person typed."""
    kitchen.execute(
        "update public.foods set nutrition_basis = '100ml', calories = 60, "
        "protein_g = 3, carbs_g = 5, fat_g = 3 where id = %s",
        (MILK,),
    )
    recipe = (await omelette(kitchen))["id"]
    ahead = await _eat(kitchen, OWNER_ID, recipe, plan_day(2))
    edited = await _eat(kitchen, OWNER_ID, recipe, plan_day(3))
    kitchen.execute("update public.meals set calories = 999 where id = %s", (edited,))
    yesterday = await _eat(kitchen, OWNER_ID, recipe, plan_day(-1))
    if typed is not None:
        meal = await _eat(kitchen, OWNER_ID, recipe, plan_day(4))
        kitchen.execute(
            "update public.meal_items set typed_totals = true where meal_id = %s",
            (meal,),
        )
        typed.append(meal)
    product = kitchen.scalar(
        "insert into public.foods (household_id, kind, name, normalized_name, "
        "generic_food_id, calories, protein_g, carbs_g, fat_g, nutrition_basis, "
        "nutrition_source) values (%s, 'food', 'Farm eggs', 'farm eggs', %s, 140, "
        "12, 1, 10, '100g', 'manual') returning id::text",
        (HOUSEHOLD_ID, EGGS),
    )
    kitchen.execute(
        "update public.foods set fallback_product_id = %s where id = %s",
        (product, EGGS),
    )
    return recipe, ahead, edited, yesterday


def _written(kitchen: RealDb) -> list[tuple[str, str]]:
    """The version of every meal and item row: a row written again has a new one."""
    return [
        (str(i), str(x))
        for i, x in kitchen.rows(
            "select id::text, xmin::text from public.meals "
            "union all select id::text, xmin::text from public.meal_items order by 1"
        )
    ]


async def test_a_meal_planned_before_the_backfill_reads_the_pick_once_the_job_has_run(
    kitchen: RealDb,
) -> None:
    (
        recipe,
        ahead,
        _edited,
        _yesterday,
    ) = await _meals_planned_before_the_pick_was_stored(kitchen)
    before = _totals(kitchen, ahead)
    assert await jobs.resnapshot_stored_fallbacks() == 1
    now = await _eat(kitchen, OWNER_ID, recipe, plan_day(5))
    assert _totals(kitchen, ahead) == _totals(kitchen, now)
    assert _totals(kitchen, ahead) != before


async def test_the_job_leaves_a_hand_edited_meal_and_yesterdays_meal_as_they_are(
    kitchen: RealDb,
) -> None:
    _recipe, ahead, edited, yesterday = await _meals_planned_before_the_pick_was_stored(
        kitchen
    )
    old_edited, old_yesterday = _totals(kitchen, edited), _totals(kitchen, yesterday)
    old_ahead = _totals(kitchen, ahead)
    await jobs.resnapshot_stored_fallbacks()
    new_ahead = _totals(kitchen, ahead)
    # A day in the past is history, and a hand-edited total moves by the recipe item's
    # change alone, as the other planned meal's did.
    assert _totals(kitchen, yesterday) == old_yesterday
    assert old_edited[0] == 999
    moved = new_ahead[0] - old_ahead[0]
    assert moved > 0
    assert _totals(kitchen, edited)[0] == 999 + moved


async def test_a_second_run_of_the_job_writes_no_row_and_logs_nothing(
    kitchen: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    await _meals_planned_before_the_pick_was_stored(kitchen)
    first = _written(kitchen)
    with caplog.at_level(logging.WARNING, logger="foodable.recipes"):
        await jobs.resnapshot_stored_fallbacks()
    assert _written(kitchen) != first
    # the first run after the backfill writes, and says so once, counts only
    said = [r.getMessage() for r in caplog.records if r.name == "foodable.recipes"]
    assert said == ["[fallback-resnapshot] changed 2 meal items in 1 recipes"]
    settled = _written(kitchen)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="foodable.recipes"):
        assert await jobs.resnapshot_stored_fallbacks() == 1
    assert _written(kitchen) == settled
    assert [r for r in caplog.records if r.name == "foodable.recipes"] == []


async def test_the_warning_line_names_no_recipe_and_no_food(
    kitchen: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    """The warning line carries numbers only: no recipe name, food name or id."""
    recipe, *_ = await _meals_planned_before_the_pick_was_stored(kitchen)
    with caplog.at_level(logging.WARNING, logger="foodable.recipes"):
        await jobs.resnapshot_stored_fallbacks()
    text = " ".join(r.getMessage() for r in caplog.records)
    assert text
    for name in ("Omelette", "Eggs", "Milk", "Farm eggs", recipe, EGGS, MILK):
        assert name not in text


async def test_the_job_turns_a_planned_meal_of_30_into_230(kitchen: RealDb) -> None:
    """One portion of the omelette is 2 eggs of 50 g and 50 ml of milk: the milk makes
    30, and the eggs make 200 once their plain food holds a product of 200 per 100 g.
    The meal planned before the pick was stored reads 30 until the job has run."""
    recipe, ahead, _edited, yesterday = await _meals_planned_before_the_pick_was_stored(
        kitchen
    )
    kitchen.execute(
        "update public.foods set calories = 200 where generic_food_id = %s", (EGGS,)
    )
    kitchen.execute("update public.meals set calories = 30 where id = %s", (ahead,))
    assert _totals(kitchen, ahead)[0] == 30
    await jobs.resnapshot_stored_fallbacks()
    assert _totals(kitchen, ahead)[0] == 230
    assert _totals(kitchen, yesterday)[0] == 30
    # a log made now reads the same
    fresh = await _eat(kitchen, OWNER_ID, recipe, plan_day(6))
    assert _totals(kitchen, fresh)[0] == 230


def _zones(
    kitchen: RealDb,
    *,
    household: str | None = None,
    owner: str | None = None,
    member: str | None = None,
) -> None:
    """Set the zone each of these has: the household's stored one, the owner's and
    the member's own. ``None`` leaves it unset."""
    kitchen.execute(
        "update public.households set household_preferences = "
        "coalesce(household_preferences, '{}'::jsonb) - 'timezone' || %s::jsonb "
        "where id = %s",
        (
            json.dumps({} if household is None else {"timezone": household}),
            HOUSEHOLD_ID,
        ),
    )
    for person, zone in ((OWNER_ID, owner), (MEMBER_ID, member)):
        kitchen.execute(
            "insert into public.profiles (user_id, timezone) values (%s, %s) "
            "on conflict (user_id) do update set timezone = excluded.timezone",
            (person, zone),
        )


def _midnight(zone: str) -> float:
    """The instant the day it is now in ``zone`` began there (milliseconds)."""
    return profile.zoned_day_start_utc(profile.date_in_tz(clock.now(), zone), zone)


async def _meals_at(kitchen: RealDb, person: str, instants: list[float]) -> list[str]:
    """The omelette of ``_meals_planned_before_the_pick_was_stored``'s kind, with one
    meal of ``person`` at each instant (milliseconds); the pick the backfill stores
    comes after, so every meal is stale."""
    kitchen.execute(
        "update public.foods set nutrition_basis = '100ml', calories = 60, "
        "protein_g = 3, carbs_g = 5, fat_g = 3 where id = %s",
        (MILK,),
    )
    recipe = (await omelette(kitchen))["id"]
    meals: list[str] = []
    for n, at in enumerate(instants):
        meal = await _eat(kitchen, person, recipe, plan_day(2 + n))
        kitchen.execute(
            "update public.meals set logged_at = %s::timestamptz where id = %s",
            (profile.js_iso(at), meal),
        )
        meals.append(meal)
    product = kitchen.scalar(
        "insert into public.foods (household_id, kind, name, normalized_name, "
        "generic_food_id, calories, protein_g, carbs_g, fat_g, nutrition_basis, "
        "nutrition_source) values (%s, 'food', 'Farm eggs', 'farm eggs', %s, 140, "
        "12, 1, 10, '100g', 'manual') returning id::text",
        (HOUSEHOLD_ID, EGGS),
    )
    kitchen.execute(
        "update public.foods set fallback_product_id = %s where id = %s",
        (product, EGGS),
    )
    return meals


def _a_zone_on_another_date_than_utc() -> str:
    for zone in ("Pacific/Kiritimati", "Pacific/Pago_Pago"):
        if profile.date_in_tz(clock.now(), zone) != profile.date_in_tz(
            clock.now(), "UTC"
        ):
            return zone
    raise AssertionError("no zone is on another date")  # pragma: no cover


MINUTE = 60_000


@pytest.mark.parametrize("zone", ["the owner's own zone", "the household's zone"])
async def test_the_job_never_touches_a_meal_before_the_owners_today(
    kitchen: RealDb, zone: str
) -> None:
    """The owner's today is the day in the zone of the person the meal belongs to:
    their own, and the household's when they set none. A meal a minute before that
    day began there stays, and one a minute after it follows the recipe."""
    named = _a_zone_on_another_date_than_utc()
    if zone == "the owner's own zone":
        _zones(kitchen, owner=named)
    else:
        _zones(kitchen, household=named)
    midnight = _midnight(named)
    before, after = await _meals_at(
        kitchen, OWNER_ID, [midnight - MINUTE, midnight + MINUTE]
    )
    old = {m: _totals(kitchen, m) for m in (before, after)}
    await jobs.resnapshot_stored_fallbacks()
    assert _totals(kitchen, before) == old[before]
    assert _totals(kitchen, after) != old[after]


# (the household's stored zone, the owner's, the zone the member's days are counted
# in, the UTC hour to pin the clock at so that zone is on another date than UTC)
_MEMBER_WITH_NO_ZONE = [
    pytest.param("America/Los_Angeles", None, "America/Los_Angeles", 3, id="west"),
    pytest.param("Pacific/Auckland", None, "Pacific/Auckland", 20, id="east"),
    pytest.param(
        "Pacific/Auckland", "America/Los_Angeles", "Pacific/Auckland", 20, id="stored"
    ),
    pytest.param(
        "Not/AZone", "America/Los_Angeles", "America/Los_Angeles", 3, id="invalid"
    ),
    pytest.param(None, "America/Los_Angeles", "America/Los_Angeles", 3, id="owner"),
]


@pytest.mark.parametrize(
    ("stored", "owner", "counted_in", "hour"), _MEMBER_WITH_NO_ZONE
)
async def test_a_member_with_no_zone_has_their_days_counted_by_the_households_clock(
    kitchen: RealDb, stored: str | None, owner: str | None, counted_in: str, hour: int
) -> None:
    """A member who set no zone takes the household's clock: its stored zone, else
    its owner's. At an instant when UTC is already on the other date, their meal a
    minute before that day began stays as it was and the one a minute after follows
    the recipe."""
    now = clock.now()
    clock.pin_for_tests(datetime(now.year, now.month, now.day, hour, 30, tzinfo=UTC))
    try:
        assert profile.date_in_tz(clock.now(), counted_in) != profile.date_in_tz(
            clock.now(), "UTC"
        )
        _zones(kitchen, household=stored, owner=owner)
        midnight = _midnight(counted_in)
        before, after = await _meals_at(
            kitchen, MEMBER_ID, [midnight - MINUTE, midnight + MINUTE]
        )
        old = {m: _totals(kitchen, m) for m in (before, after)}
        await jobs.resnapshot_stored_fallbacks()
    finally:
        clock.pin_for_tests(None)
    assert _totals(kitchen, before) == old[before]
    assert _totals(kitchen, after) != old[after]


async def test_a_recipe_edit_counts_a_members_days_by_the_households_clock_too(
    kitchen: RealDb,
) -> None:
    """The same rule for an edit of the recipe, which re-snapshots with no job."""
    now = clock.now()
    clock.pin_for_tests(datetime(now.year, now.month, now.day, 3, 30, tzinfo=UTC))
    try:
        _zones(kitchen, household="America/Los_Angeles")
        midnight = _midnight("America/Los_Angeles")
        before, after = await _meals_at(
            kitchen, MEMBER_ID, [midnight - MINUTE, midnight + MINUTE]
        )
        recipe = str(
            kitchen.scalar(
                "select id::text from public.recipes where household_id = %s",
                (HOUSEHOLD_ID,),
            )
        )
        old = {m: _totals(kitchen, m) for m in (before, after)}
        await _set_eggs(kitchen, recipe, 6)
    finally:
        clock.pin_for_tests(None)
    assert _totals(kitchen, before) == old[before]
    assert _totals(kitchen, after) != old[after]


async def test_the_job_leaves_a_typed_totals_item_and_a_hand_edited_meal_as_they_are(
    kitchen: RealDb,
) -> None:
    planned_typed: list[str] = []
    (
        _recipe,
        ahead,
        edited,
        _yesterday,
    ) = await _meals_planned_before_the_pick_was_stored(kitchen, planned_typed)
    (typed,) = planned_typed
    old = {m: _totals(kitchen, m) for m in (ahead, edited, typed)}
    items = kitchen.rows(
        "select id::text, calories::float8 from public.meal_items where meal_id = %s",
        (typed,),
    )
    await jobs.resnapshot_stored_fallbacks()
    # the item whose totals were typed keeps its numbers, and so does its meal
    assert _totals(kitchen, typed) == old[typed]
    assert (
        kitchen.rows(
            "select id::text, calories::float8 from public.meal_items "
            "where meal_id = %s",
            (typed,),
        )
        == items
    )
    # the control: the plain planned meal moved, and the hand edit by that much only
    moved = _totals(kitchen, ahead)[0] - old[ahead][0]
    assert moved > 0
    assert old[edited][0] == 999
    assert _totals(kitchen, edited)[0] == 999 + moved


async def test_the_job_finds_each_household_s_foods_and_skips_one_with_nothing_stored(
    kitchen: RealDb,
) -> None:
    assert await jobs.resnapshot_stored_fallbacks() == 0
    kitchen.execute(
        "update public.foods set fallback_off_code = '4006381333931', "
        "fallback_off = '{}'::jsonb where id = %s",
        (EGGS,),
    )
    assert await jobs.resnapshot_stored_fallbacks() == 1


# ---- the job beside a person's edits ----------------------------------------------


async def test_the_job_runs_beside_edits_of_the_food_the_meal_and_a_put_away(
    kitchen: RealDb, pg: TempPostgres
) -> None:
    """Many rounds of the job at the same time as a person's edit of the food, an edit
    of the planned meal and a put-away: no deadlock in the Postgres log, no request
    refused, and what each person set is what stands."""
    log = pg.data.parent / "postgres.log"
    deadlocks_before = log.read_text().count("deadlock detected")
    (
        recipe,
        ahead,
        _edited,
        _yesterday,
    ) = await _meals_planned_before_the_pick_was_stored(kitchen)
    product = str(
        kitchen.scalar(
            "select id::text from public.foods where generic_food_id = %s", (EGGS,)
        )
    )
    owner = UserActor(OWNER_ID, HOUSEHOLD_ID)
    token = await create_session(OWNER_ID, None, None)
    rounds = 60
    refused: list[tuple[str, int]] = []

    def line() -> str:
        made = str(uuid.uuid4())
        kitchen.execute(
            "insert into public.grocery_lines (id, household_id, store_id, "
            "section_id, kind, display_name, amount, unit, food_id, source) "
            "select %s, %s, %s, id, 'food', 'Eggs', 1, 'each', %s, 'manual' "
            "from public.grocery_sections where store_id = %s and is_other",
            (made, HOUSEHOLD_ID, KITCHEN_STORE, EGGS, KITCHEN_STORE),
        )
        return made

    async with served(auth_app(kitchen), kitchen) as client:
        client.cookies.set("nm_session", token)

        async def edit_the_food(n: int) -> None:
            got = await client.request(
                "PATCH",
                f"/api/v1/foods/foods/{MILK}",
                json={"calories": 60 + 10 * (n % 2)},
            )
            if got.status_code != 200:
                refused.append(("the food", got.status_code))

        async def edit_the_meal(n: int) -> None:
            got = await client.request(
                "PATCH", f"/api/v1/nutrition/meals/{ahead}", json={"notes": f"n{n}"}
            )
            if got.status_code != 200:
                refused.append(("the meal", got.status_code))

        async def put_away(lines: list[str]) -> None:
            await kitchen_service.put_away_lines(
                owner,
                HOUSEHOLD_ID,
                lines,
                location_id=FRIDGE,
                choices={lines[0]: kitchen_service.LineChoice(product_food_id=product)},
                restocked_on=None,
            )

        for n in range(rounds):
            await asyncio.gather(
                jobs.resnapshot_stored_fallbacks(),
                edit_the_food(n),
                edit_the_meal(n),
                put_away([line()]),
            )

    assert refused == []
    assert log.read_text().count("deadlock detected") == deadlocks_before
    # nobody's edit was lost: the last food edit and the last meal edit stand, and
    # every put-away stocked the fridge
    assert kitchen.scalar(
        "select calories::float8 from public.foods where id = %s", (MILK,)
    ) == 60 + 10 * ((rounds - 1) % 2)
    assert (
        kitchen.scalar("select notes from public.meals where id = %s", (ahead,))
        == f"n{rounds - 1}"
    )
    assert (
        kitchen.scalar(
            "select count(*) from public.fridge_items where food_id = %s", (product,)
        )
        >= 1
    )
    assert kitchen.scalar("select count(*) from public.stock_movements") == rounds
    # and the meal still reads what its recipe makes: one more run changes nothing
    settled = _written(kitchen)
    await jobs.resnapshot_stored_fallbacks()
    assert recipe
    assert _written(kitchen) == settled


# ---- the food items planned before the backfill that stores fallbacks -------------


async def test_the_job_gives_a_planned_food_item_the_pick_the_backfill_stored(
    kitchen: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    """The plain food EGGS (no numbers of its own) logged for yesterday and, in other
    amounts, for the days after (once beside milk, which has numbers); the pick the
    backfill stores (a product, 140 per 100 g) comes after, by SQL, as the migration
    writes it: no event follows. The job gives each planned eggs item the pick, leaves
    yesterday's and the milk's, and a second run writes nothing. The amounts differ so
    the job changes whole and fractional figures in one batch."""
    kitchen.execute(
        "update public.foods set nutrition_basis = '100ml', calories = 60, "
        "protein_g = 3, carbs_g = 5, fat_g = 3, fiber_g = 2 where id = %s",
        (MILK,),
    )
    made: list[str] = []
    for day, items in (
        (plan_day(-1), [(EGGS, 100, "g")]),
        (plan_day(1), [(EGGS, 100, "g"), (MILK, 100, "ml")]),
        (plan_day(2), [(EGGS, 25, "g")]),
        (plan_day(3), [(EGGS, 60, "g"), (MILK, 120, "ml")]),
    ):
        logged = await call(
            kitchen,
            OWNER_ID,
            "POST",
            "/api/v1/nutrition/meals",
            {
                "meal_type": "dinner",
                "logged_at": day,
                "items": [
                    {"food_id": food, "amount": amount, "unit": unit}
                    for food, amount, unit in items
                ],
            },
        )
        assert logged.status_code == 201, logged.text
        body = logged.json()
        made.append(body["id"] if "id" in body else body["meal_ids"][0])
    product = kitchen.scalar(
        "insert into public.foods (household_id, kind, name, normalized_name, "
        "generic_food_id, calories, protein_g, carbs_g, fat_g, nutrition_basis, "
        "nutrition_source) values (%s, 'food', 'Farm eggs', 'farm eggs', %s, 140, "
        "12, 1, 10, '100g', 'manual') returning id::text",
        (HOUSEHOLD_ID, EGGS),
    )
    kitchen.execute(
        "update public.foods set fallback_product_id = %s where id = %s",
        (product, EGGS),
    )
    assert [_totals(kitchen, m)[0] for m in made] == [None, 60, None, 72]

    with caplog.at_level(logging.WARNING, logger="foodable.recipes"):
        assert await jobs.resnapshot_stored_fallbacks() == 1  # one food

    # 100 g, 25 g and 60 g of the pick, and the milk beside two of them (60 and 72 kcal,
    # fibre 2 and 2.4 g: the totals the job leaves alone load as an int and a float).
    assert [_totals(kitchen, m)[0] for m in made] == [None, 200, 35, 156]
    said = [r.getMessage() for r in caplog.records if r.name == "foodable.recipes"]
    assert said == ["[fallback-resnapshot] changed 3 food items"]
    settled = _written(kitchen)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="foodable.recipes"):
        await jobs.resnapshot_stored_fallbacks()
    assert _written(kitchen) == settled
    assert [r for r in caplog.records if r.name == "foodable.recipes"] == []
