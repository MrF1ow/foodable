"""``/api/v1/views``: each view is its parts, read with one ``viewer()``."""

import json
import os
import uuid
from pathlib import Path
from typing import Any

import pytest

from foodable_api.core import product_score as ps
from foodable_api.core.auth import viewer as viewer_module
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.clock import PARITY_NOW_ENV
from foodable_api.domains.foods import service as foods
from foodable_api.domains.nutrition import service as nutrition
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    served,
)
from tests.domains.foods.conftest import set_strict_macros
from tests.domains.kitchen.conftest import EGGS, ROLL

# Each view and the routes that serve its page one resource at a time.
PARTS: dict[str, dict[str, str]] = {
    "/api/v1/views/settings": {"profile": "/api/v1/profile/profiles/me"},
    "/api/v1/views/settings/goals": {
        "profile": "/api/v1/profile/profiles/me",
        "goals": "/api/v1/goals/daily-goals/me",
        "days": "/api/v1/goals/daily-goals/me/days",
    },
    "/api/v1/views/settings/ai-connections": {
        "profile": "/api/v1/profile/profiles/me",
        "connections": "/api/v1/household/ai-connections",
        "permissions": "/api/v1/household/agent-permissions",
        "actions": "/api/v1/agent/actions",
        "members": "/api/v1/household/members",
    },
    "/api/v1/views/settings/household": {
        "profile": "/api/v1/profile/profiles/me",
        "settings": "/api/v1/household/settings",
        "members": "/api/v1/household/members",
    },
    "/api/v1/views/settings/household/invites": {
        "profile": "/api/v1/profile/profiles/me",
        "settings": "/api/v1/household/settings",
        "invites": "/api/v1/household/invites",
    },
}


async def get_all(real: RealDb, user_id: str | None, *paths: str) -> list[Any]:
    """Each path's answer, in order, as ``user_id`` (signed out for None)."""
    async with served(auth_app(real), real) as client:
        if user_id is not None:
            client.cookies.set("nm_session", await create_session(user_id, None, None))
        return [await client.get(path) for path in paths]


@pytest.mark.parametrize("view", sorted(PARTS))
async def test_a_view_is_the_viewer_and_each_part_as_its_own_route_answers(
    seeded: RealDb, view: str
) -> None:
    # A store and a place, so the household view's counts count something.
    seeded.execute(
        "insert into public.grocery_stores (household_id, name) values (%s, 'Corner')",
        (HOUSEHOLD_ID,),
    )
    parts = PARTS[view]
    answers = await get_all(seeded, OWNER_ID, view, "/api/v1/me", *parts.values())
    assert [a.status_code for a in answers] == [200] * len(answers)
    got, me, *one_by_one = (a.json() for a in answers)
    assert got["viewer"] == me
    for (key, _), answer in zip(parts.items(), one_by_one, strict=True):
        assert got["page"][key] == answer, key
    if view.endswith("/household"):
        stores, places = await get_all(
            seeded,
            OWNER_ID,
            "/api/v1/kitchen/stores",
            "/api/v1/kitchen/fridge-locations",
        )
        assert got["page"]["store_count"] == len(stores.json()["stores"]) == 1
        assert got["page"]["place_count"] == len(places.json()["locations"])


@pytest.mark.parametrize("view", sorted(PARTS))
async def test_a_view_resolves_the_viewer_once(
    seeded: RealDb, view: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str | None] = []
    read_session = viewer_module.read_session

    async def counted(token: str | None) -> Any:
        reads.append(token)
        return await read_session(token)

    monkeypatch.setattr(viewer_module, "read_session", counted)
    [answer] = await get_all(seeded, OWNER_ID, view)
    assert answer.status_code == 200
    assert len(reads) == 1


@pytest.mark.parametrize("view", sorted(PARTS))
async def test_without_a_household_a_view_is_the_viewer_alone(
    seeded: RealDb, view: str
) -> None:
    got, me = await get_all(seeded, LONER_ID, view, "/api/v1/me")
    assert got.status_code == 200
    assert got.json() == {"viewer": me.json(), "page": None}
    assert me.json()["household"] is None


@pytest.mark.parametrize("view", sorted(PARTS))
async def test_signed_out_a_view_is_401(seeded: RealDb, view: str) -> None:
    [answer] = await get_all(seeded, None, view)
    assert (answer.status_code, answer.json()["code"]) == (401, "unauthenticated")


async def test_the_invites_view_lists_invites_only_for_who_may_manage_members(
    seeded: RealDb,
) -> None:
    member_view, member_list = await get_all(
        seeded, MEMBER_ID, "/api/v1/views/settings/household/invites",
        "/api/v1/household/invites",
    )  # fmt: skip
    # The page is the Not allowed gate, as the list itself answers.
    assert member_list.status_code == 403
    assert member_view.status_code == 200
    assert member_view.json()["page"]["invites"] is None
    [owner_view] = await get_all(
        seeded, OWNER_ID, "/api/v1/views/settings/household/invites"
    )
    assert owner_view.json()["page"]["invites"] == {"invites": []}


async def test_the_shell_survives_a_failed_bell_and_picture_read(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # TS's chrome caught both: no dot and initials, never a broken page.
    from foodable_api.domains.household import repository as household_repo
    from foodable_api.domains.views import service as views_service

    async def failing(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("read failed")

    monkeypatch.setattr(views_service, "notifications_unread", failing)
    monkeypatch.setattr(household_repo, "avatar_versions", failing)
    [answer] = await get_all(seeded, OWNER_ID, "/api/v1/views/app-pages/shell")
    assert answer.status_code == 200
    page = answer.json()["page"]
    assert page["notifications_unread"] is False
    assert page["avatar_versions"] == {}
    assert "unread read failed" in caplog.text


async def test_the_inbox_asked_with_its_shell_reads_the_rows_the_shell_s_sync_left(
    seeded: RealDb,
) -> None:
    """The inbox page's one call: the shell (whose read brings the stored
    notifications up to date) and then the rows as that left them. Read alone, the
    view is the rows as stored."""
    seeded.execute(
        "insert into public.weight_log (user_id, weight_g, logged_at) "
        "values (%s, 70000, now() - interval '10 days')",
        (MEMBER_ID,),
    )
    as_stored, with_shell, shell = await get_all(
        seeded,
        MEMBER_ID,
        "/api/v1/views/notifications",
        "/api/v1/views/notifications?shell=true",
        "/api/v1/views/app-pages/shell",
    )
    assert [r["kind"] for r in as_stored.json()["page"]["rows"]] == []
    assert as_stored.json()["page"]["shell"] is None
    page = with_shell.json()["page"]
    assert [r["kind"] for r in page["rows"]] == ["weigh_in_due"]
    assert page["shell"] == shell.json()["page"]


# ---- The log search view
#
# ``/api/v1/views/log-pages/search``: the rows the log sheet's search merges, and
# ``/api/v1/foods/barcode-resolutions``, the log sheet's barcode.


NOW = "2026-12-02T15:00:00.000Z"


@pytest.fixture
def at_now(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, NOW)


def _meal(real: RealDb, meal_id: str, description: str, at: str) -> None:
    real.execute(
        "insert into public.meals (id, user_id, description, meal_type, calories, "
        "logged_at) values (%s, %s, %s, 'lunch', 100, %s)",
        (meal_id, OWNER_ID, description, at),
    )


async def test_the_copy_search_answers_products_and_none_while_not_ready(
    seeded: RealDb,
) -> None:
    path = "/api/v1/views/log-pages/search/off?q=cola"
    (ready,) = await get_all(seeded, OWNER_ID, path)
    assert ready.status_code == 200, ready.text
    assert [h["barcode"] for h in ready.json()["hits"]] == ["5449000000996"]
    seeded.execute("update public.off_sync_state set ready = false where id = 1")
    (loading,) = await get_all(seeded, OWNER_ID, path)
    assert loading.status_code == 200, loading.text
    assert loading.json() == {"hits": [], "barcode_food_ids": {}}


SOUP = "00000000-0000-4000-8000-0e0000000001"
BREAD = "00000000-0000-4000-8000-0e0000000002"
OLD = "00000000-0000-4000-8000-0e0000000003"


async def test_words_find_the_matching_meals_newest_first(
    seeded: RealDb, at_now: None
) -> None:
    _meal(seeded, SOUP, "Tomato soup", "2026-12-01T12:00:00Z")
    _meal(seeded, BREAD, "Bread", "2026-12-01T13:00:00Z")
    (res,) = await get_all(seeded, OWNER_ID, "/api/v1/views/log-pages/search?q=soup")
    assert res.status_code == 200, res.text
    page = res.json()["page"]
    assert page["recent"] is False
    assert [m["id"] for m in page["history"]] == [SOUP]
    assert page["rate_limit"] == page["rate_remaining"] + 1


EGG_TOAST = "00000000-0000-4000-8000-0e0000000004"
EGG_SALAD = "00000000-0000-4000-8000-0e0000000005"
TOAST_JAM = "00000000-0000-4000-8000-0e0000000006"


async def test_several_words_find_only_the_meals_holding_all_of_them(
    seeded: RealDb, at_now: None
) -> None:
    """D3bb0311 searched the words as one term (``searchMeals(userId,
    [trimmed])``), so "egg toast" finds the egg toast and not every meal with an egg
    or a toast in it."""
    _meal(seeded, EGG_TOAST, "Egg toast", "2026-12-01T08:00:00Z")
    _meal(seeded, EGG_SALAD, "Egg salad", "2026-12-01T12:00:00Z")
    _meal(seeded, TOAST_JAM, "Toast with jam", "2026-12-01T16:00:00Z")
    (res,) = await get_all(
        seeded, OWNER_ID, "/api/v1/views/log-pages/search?q=egg%20toast"
    )
    assert res.status_code == 200, res.text
    assert [m["id"] for m in res.json()["page"]["history"]] == [EGG_TOAST]


async def test_no_words_read_the_recent_window(seeded: RealDb, at_now: None) -> None:
    _meal(seeded, SOUP, "Tomato soup", "2026-12-01T12:00:00Z")
    _meal(seeded, OLD, "Long ago", "2026-01-01T12:00:00Z")
    (res,) = await get_all(seeded, OWNER_ID, "/api/v1/views/log-pages/search")
    page = res.json()["page"]
    assert page["recent"] is True
    assert [m["id"] for m in page["history"]] == [SOUP]


async def test_someone_with_no_household_gets_no_page(seeded: RealDb) -> None:
    (res,) = await get_all(seeded, LONER_ID, "/api/v1/views/log-pages/search?q=soup")
    assert res.status_code == 200
    assert res.json()["page"] is None


async def test_the_web_search_bucket_refuses_past_its_limit(seeded: RealDb) -> None:
    seeded.execute(
        "insert into public.rate_limit_buckets (key, window_start, count) "
        "values (%s, date_trunc('second', now()) - interval '2 seconds', 1000)",
        (f"web-search:{OWNER_ID}",),
    )
    (res,) = await get_all(seeded, OWNER_ID, "/api/v1/views/log-pages/search?q=soup")
    assert res.status_code == 429
    assert res.json()["detail"].startswith("Rate limit exceeded (")
    assert 1 <= int(res.headers["retry-after"]) <= 60


async def test_a_known_barcode_resolves_to_its_food(seeded: RealDb) -> None:
    food = "00000000-0000-4000-8000-0f0000000009"
    seeded.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name) "
        "values (%s, %s, 'food', 'Oat milk', 'oat milk')",
        (food, HOUSEHOLD_ID),
    )
    seeded.execute(
        "insert into public.food_barcodes (household_id, barcode, food_id) "
        "values (%s, '40000000', %s)",
        (HOUSEHOLD_ID, food),
    )
    async with _client(seeded) as client:
        res = await client.post(
            "/api/v1/foods/barcode-resolutions", json={"barcode": "40000000"}
        )
    assert res.status_code == 200, res.text
    assert res.json() == {"food_id": food}


async def test_a_code_that_is_no_barcode_is_refused_in_the_sheet_s_words(
    seeded: RealDb,
) -> None:
    async with _client(seeded) as client:
        res = await client.post(
            "/api/v1/foods/barcode-resolutions", json={"barcode": "abc"}
        )
    assert res.status_code == 422
    assert res.json()["detail"] == "Enter a valid barcode."


def _client(real: RealDb):
    from contextlib import asynccontextmanager

    from foodable_api.core.auth.site_sessions import create_session
    from tests.core.conftest import auth_app, served

    @asynccontextmanager
    async def opened():
        async with served(auth_app(real), real) as client:
            client.cookies.set("nm_session", await create_session(OWNER_ID, None, None))
            yield client

    return opened()


# ---- Today's, Trends' and the recent log's windows
#
# Each window is d3bb0311's: ``loadToday`` read the Sunday week, the streak's last
# 400 local days and a peer's day in the peer's zone; ``loadTrendsPageData`` the
# last 365 local days; ``recentLogs`` the 90 days before the person's local today.
# NOW is a Wednesday afternoon in UTC.

TODAY = "/api/v1/views/log-pages/today"
TRENDS = "/api/v1/views/trends"
RECENT = "/api/v1/views/log-pages/search"


def _zone(real: RealDb, user_id: str, tz: str) -> None:
    real.execute(
        "insert into public.profiles (user_id, timezone) values (%s, %s) "
        "on conflict (user_id) do update set timezone = excluded.timezone",
        (user_id, tz),
    )


def _log(real: RealDb, n: int, at: str, user_id: str = OWNER_ID) -> str:
    meal_id = f"00000000-0000-4000-8000-0e10000000{n:02d}"
    real.execute(
        "insert into public.meals (id, user_id, description, meal_type, calories, "
        "logged_at) values (%s, %s, %s, 'lunch', 100, %s)",
        (meal_id, user_id, f"Meal {n}", at),
    )
    return meal_id


def _water(real: RealDb, at: str, user_id: str = OWNER_ID) -> None:
    real.execute(
        "insert into public.water_log (user_id, amount_ml, logged_at) "
        "values (%s, 250, %s)",
        (user_id, at),
    )


async def _page(real: RealDb, path: str, user_id: str = OWNER_ID) -> dict[str, Any]:
    (res,) = await get_all(real, user_id, path)
    assert res.status_code == 200, res.text
    return res.json()["page"]


async def test_the_streak_reads_the_last_400_local_days(
    seeded: RealDb, at_now: None
) -> None:
    _log(seeded, 1, "2026-08-24T12:00:00Z")  # 100 days back
    _log(seeded, 2, "2025-10-28T12:00:00Z")  # 400 days back: the window's first day
    _water(seeded, "2025-10-27T12:00:00Z")  # 401 days back: outside it
    page = await _page(seeded, TODAY)
    assert page["logged_dates"] == ["2025-10-28", "2026-08-24"]


async def test_today_s_week_runs_sunday_to_saturday(
    seeded: RealDb, at_now: None
) -> None:
    sunday = _log(seeded, 1, "2026-11-22T12:00:00Z")
    saturday = _log(seeded, 2, "2026-11-28T12:00:00Z")
    _log(seeded, 3, "2026-11-21T12:00:00Z")  # the Saturday before
    _log(seeded, 4, "2026-11-29T12:00:00Z")  # the next Sunday
    page = await _page(seeded, f"{TODAY}?date=2026-11-25")
    assert sorted(m["id"] for m in page["week_meals"]) == [sunday, saturday]


async def test_the_week_strip_reads_every_day_s_water_of_the_week(
    seeded: RealDb, at_now: None
) -> None:
    _water(seeded, "2026-11-22T12:00:00Z")
    _water(seeded, "2026-11-25T12:00:00Z")
    _water(seeded, "2026-11-28T23:00:00Z")
    _water(seeded, "2026-11-29T00:30:00Z")  # the next week
    page = await _page(seeded, f"{TODAY}?date=2026-11-25")
    assert sorted(w["logged_at"][:10] for w in page["week_water"]) == [
        "2026-11-22",
        "2026-11-25",
        "2026-11-28",
    ]


async def test_a_peer_s_day_is_read_in_the_peer_s_zone(
    seeded: RealDb, at_now: None
) -> None:
    # 22:00 on Tuesday in New York, already Wednesday in the viewer's UTC.
    _zone(seeded, MEMBER_ID, "America/New_York")
    late = _log(seeded, 1, "2026-12-02T03:00:00Z", MEMBER_ID)
    tuesday = await _page(seeded, f"{TODAY}?member={MEMBER_ID}&date=2026-12-01")
    assert [m["id"] for m in tuesday["meals"]] == [late]
    assert tuesday["logged_dates"] == ["2026-12-01"]
    wednesday = await _page(seeded, f"{TODAY}?member={MEMBER_ID}&date=2026-12-02")
    assert wednesday["meals"] == []


async def test_trends_read_the_last_365_local_days(
    seeded: RealDb, at_now: None
) -> None:
    first = _log(seeded, 1, "2025-12-03T12:00:00Z")  # 364 days back
    _log(seeded, 2, "2025-12-02T12:00:00Z")  # 365 days back
    page = await _page(seeded, TRENDS)
    assert (page["start"], page["today"]) == ("2025-12-03", "2026-12-02")
    assert [m["id"] for m in page["meals"]] == [first]


@pytest.mark.parametrize("path", [TODAY, TRENDS], ids=["today", "trends"])
async def test_a_page_about_another_member_never_carries_their_show_ai(
    seeded: RealDb, at_now: None, path: str
) -> None:
    _show_ai(seeded, OWNER_ID, True)
    _show_ai(seeded, MEMBER_ID, True)
    # A member looks at the owner, whose switch is on: the page carries the member's
    # own switch for the viewer and none of the owner's for the subject.
    page = await _page(seeded, f"{path}?member={OWNER_ID}", MEMBER_ID)
    assert page["subject_profile"]["user_id"] == OWNER_ID
    assert page["viewer_profile"]["show_ai"] is True
    assert page["subject_profile"]["show_ai"] is False
    # The owner looks at the member whose switch is on: the same.
    page = await _page(seeded, f"{path}?member={MEMBER_ID}")
    assert page["subject_profile"]["user_id"] == MEMBER_ID
    assert page["subject_profile"]["show_ai"] is False
    # A person looking at their own page, with or without naming themselves, reads
    # their own choice both ways.
    for own in (path, f"{path}?member={OWNER_ID}"):
        _show_ai(seeded, OWNER_ID, True)
        page = await _page(seeded, own)
        assert page["subject_profile"]["show_ai"] is True
        _show_ai(seeded, OWNER_ID, False)
        page = await _page(seeded, own)
        assert page["subject_profile"]["show_ai"] is False


async def test_the_recent_log_reads_the_90_days_before_today(
    seeded: RealDb, at_now: None
) -> None:
    first = _log(seeded, 1, "2026-09-03T12:00:00Z")  # 90 days back
    _log(seeded, 2, "2026-09-02T12:00:00Z")  # 91 days back
    page = await _page(seeded, RECENT)
    assert [m["id"] for m in page["history"]] == [first]


async def test_the_recent_log_ends_on_the_person_s_local_today(
    seeded: RealDb, at_now: None
) -> None:
    # 05:00 on Thursday in Kiritimati (UTC+14): a meal at 01:00 there is today's,
    # though it is still Wednesday in UTC.
    _zone(seeded, OWNER_ID, "Pacific/Kiritimati")
    early = _log(seeded, 1, "2026-12-02T11:00:00Z")
    page = await _page(seeded, RECENT)
    assert [m["id"] for m in page["history"]] == [early]


async def test_the_recipe_pages_carry_no_week_and_the_week_page_is_gone(
    seeded: RealDb, at_now: None
) -> None:
    """The week plan is retired: the recipe list has no ``week``, a recipe's page no
    ``upcoming``, and ``/recipe-pages/week`` no longer answers."""
    listing, one, week = await get_all(
        seeded,
        OWNER_ID,
        "/api/v1/views/recipe-pages/list",
        f"/api/v1/views/recipe-pages/recipes/{SOUP}",
        "/api/v1/views/recipe-pages/week",
    )
    assert (listing.status_code, one.status_code, week.status_code) == (200, 200, 404)
    assert "week" not in listing.json()["page"]
    assert "upcoming" not in one.json()["page"]


# ---- The score on each row a badge is drawn from
#
# The score on each food and product row a page draws a badge from, and on the
# Open Food Facts hits of the log search: the api works it out per request for the
# viewer's settings, so a page never has to.

YOGURT = "00000000-0000-4000-8000-1a0000000001"  # a, 1, b, no additives
MIX = "00000000-0000-4000-8000-1a0000000002"  # c, 3, nothing else known
BARE = "00000000-0000-4000-8000-1a0000000003"  # no quality data at all
SALT = "00000000-0000-4000-8000-1a0000000004"  # a supply with quality data
MILK = "00000000-0000-4000-8000-1a0000000005"  # plain food, usual product BRAND
BRAND = "00000000-0000-4000-8000-1a0000000006"  # its product: c, 3
OATS = "00000000-0000-4000-8000-1a0000000007"  # plain food, no usual, own a, 1, b
RICE = "00000000-0000-4000-8000-1a0000000008"  # plain food a, 1, b; usual archived
OLD_RICE = "00000000-0000-4000-8000-1a0000000009"  # archived product: c, 3
TEA = "00000000-0000-4000-8000-1a000000000a"  # plain food, usual filed elsewhere
STRAY = "00000000-0000-4000-8000-1a000000000b"  # its usual: a product of OATS
RECIPE = "00000000-0000-4000-8000-1a1000000001"

# What each food scores for each preset: ``(score, label)``.
BALANCED = {
    YOGURT: (96, "good"),
    MIX: (43, "middling"),
    BARE: (None, "not_enough_data"),
    SALT: (None, "not_enough_data"),
    MILK: (43, "middling"),  # its usual product's, not its own
    BRAND: (43, "middling"),
    OATS: (96, "good"),  # a plain food with no usual shows its own
    RICE: (96, "good"),  # the usual is archived: its own
    TEA: (96, "good"),  # the usual is not filed under it: its own
    STRAY: (43, "middling"),
}
PLANET = {
    YOGURT: (85, "good"),
    MIX: (None, "not_enough_data"),  # the environment part is the half of the weight
    MILK: (None, "not_enough_data"),
}


type QualityTuple = tuple[str | None, int | None, str | None, list[str] | None]


def _food(
    real: RealDb,
    food_id: str,
    name: str,
    *,
    kind: str = "food",
    quality: QualityTuple | None = None,
    generic: str | None = None,
    archived: bool = False,
) -> None:
    nutriscore, nova, eco, additives = quality or (None, None, None, None)
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "generic_food_id, nutriscore_grade, nova_group, ecoscore_grade, "
        "additives_tags, off_quality_fetched_at, archived_at) "
        "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
        "case when %s then now() end, case when %s then now() end)",
        (
            food_id,
            HOUSEHOLD_ID,
            kind,
            name,
            name.lower(),
            generic,
            nutriscore,
            nova,
            eco,
            additives,
            quality is not None,  # quality exists once it has been fetched
            archived,
        ),
    )


def _usual(real: RealDb, plain: str, product: str) -> None:
    real.execute(
        "update public.foods set usual_product_id = %s where id = %s", (product, plain)
    )


@pytest.fixture
def catalog(seeded: RealDb) -> RealDb:
    """One food of each kind a badge is drawn from."""
    full: QualityTuple = ("a", 1, "b", [])
    part: QualityTuple = ("c", 3, None, None)
    _food(seeded, YOGURT, "Yogurt", quality=full)
    _food(seeded, MIX, "Trail mix", quality=part)
    _food(seeded, BARE, "Bare")
    _food(seeded, SALT, "Salt", kind="supply", quality=full)
    _food(seeded, MILK, "Milk")
    _food(seeded, BRAND, "Brand milk", quality=part, generic=MILK)
    _usual(seeded, MILK, BRAND)
    _food(seeded, OATS, "Oats", quality=full)
    _food(seeded, RICE, "Rice", quality=full)
    _food(seeded, OLD_RICE, "Old rice", quality=part, generic=RICE, archived=True)
    _usual(seeded, RICE, OLD_RICE)
    _food(seeded, STRAY, "Stray", quality=part, generic=OATS)
    _food(seeded, TEA, "Tea", quality=full)
    _usual(seeded, TEA, STRAY)
    return seeded


def _badges(page: dict[str, Any]) -> dict[str, tuple[int | None, str]]:
    return {
        row["id"]: (row["score"], row["score_label"])
        for row in [*page["foods"]["foods"], *page["foods"]["extra"]]
    }


def _recipe(real: RealDb) -> None:
    real.execute(
        "insert into public.recipes (id, household_id, creator_id, name, "
        "yield_portions) values (%s, %s, %s, 'Porridge', 2)",
        (RECIPE, HOUSEHOLD_ID, OWNER_ID),
    )


# Every page a badge is drawn from: the Kitchen's fridge, groceries and usuals,
# Settings' saved foods, the recipe list and a recipe, and the log search.
PAGES = {
    "fridge": "/api/v1/views/kitchen-pages/fridge",
    "groceries": "/api/v1/views/kitchen-pages/groceries",
    "usuals": "/api/v1/views/kitchen-pages/usuals",
    "saved": "/api/v1/views/settings/saved",
    "recipes": "/api/v1/views/recipe-pages/list",
    "recipe": f"/api/v1/views/recipe-pages/recipes/{RECIPE}",
    "log search": "/api/v1/views/log-pages/search?q=yogurt",
}


@pytest.mark.parametrize("name", sorted(PAGES))
async def test_each_page_scores_its_foods_for_the_viewer(
    catalog: RealDb, name: str
) -> None:
    _recipe(catalog)
    page = await _page(catalog, PAGES[name])
    got = _badges(page)
    assert {food: got[food] for food in BALANCED} == BALANCED


@pytest.mark.parametrize("name", sorted(PAGES))
async def test_a_page_scores_only_the_rows_it_already_returned(
    catalog: RealDb, name: str
) -> None:
    """The score is two fields on the rows a page already carried: the same foods in
    the same order, the same aliases and barcodes, every other field of each row
    as the catalog route answers it for the same viewer."""
    _recipe(catalog)
    page = await _page(catalog, PAGES[name])
    (catalog_answer,) = await get_all(catalog, OWNER_ID, "/api/v1/foods/food-rows")
    assert catalog_answer.status_code == 200, catalog_answer.text
    catalog_rows = catalog_answer.json()

    def without_score(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {k: v for k, v in row.items() if k not in ("score", "score_label")}
            for row in rows
        ]

    assert without_score(page["foods"]["foods"]) == without_score(catalog_rows["foods"])
    assert page["foods"]["aliases"] == catalog_rows["aliases"]
    assert page["foods"]["barcoded_food_ids"] == catalog_rows["barcoded_food_ids"]
    assert set(page["foods"]["foods"][0]) == {*catalog_rows["foods"][0]}
    # ... and the rows carry their scores, not a default.
    assert _badges(page)[YOGURT] == BALANCED[YOGURT]
    assert _badges(page)[MILK] == BALANCED[MILK]


async def test_a_food_with_no_quality_data_has_no_score(catalog: RealDb) -> None:
    got = _badges(await _page(catalog, PAGES["fridge"]))
    assert got[BARE] == (None, "not_enough_data")


async def test_a_supply_has_no_score_whatever_its_data(catalog: RealDb) -> None:
    got = _badges(await _page(catalog, PAGES["fridge"]))
    assert got[SALT] == (None, "not_enough_data")


async def test_a_plain_food_reads_its_usual_product_and_not_its_own(
    catalog: RealDb,
) -> None:
    # Milk has no data of its own: it is the brand's c, 3 that it is scored by.
    got = _badges(await _page(catalog, PAGES["fridge"]))
    assert got[MILK] == got[BRAND] == (43, "middling")
    # A usual with no data leaves the plain food with none, whatever the plain
    # food's own data: the product is what the household buys.
    catalog.execute(
        "update public.foods set nutriscore_grade = null, nova_group = null, "
        "ecoscore_grade = null, additives_tags = null where id = %s",
        (BRAND,),
    )
    got = _badges(await _page(catalog, PAGES["fridge"]))
    assert got[MILK] == got[BRAND] == (None, "not_enough_data")


async def test_a_plain_food_with_no_usual_shows_its_own_score(
    catalog: RealDb,
) -> None:
    got = _badges(await _page(catalog, PAGES["usuals"]))
    assert got[OATS] == (96, "good")


async def test_the_archived_foods_a_page_still_names_are_scored_too(
    catalog: RealDb,
) -> None:
    """An archived food in ``extra`` (a recipe still names it) is a row a badge is
    drawn from, so it is scored like the live ones, and a plain food whose usual
    product is archived keeps its own score."""
    _recipe(catalog)
    catalog.execute(
        "insert into public.recipe_ingredients (household_id, recipe_id, kind, "
        "display_name, amount, unit, food_id) "
        "values (%s, %s, 'food', 'Old rice', 1, 'each', %s)",
        (HOUSEHOLD_ID, RECIPE, OLD_RICE),
    )
    page = await _page(catalog, PAGES["recipes"])
    extra = {row["id"]: row for row in page["foods"]["extra"]}
    assert extra[OLD_RICE]["score"] == 43
    assert _badges(page)[RICE] == (96, "good")


# ---- the viewer's settings


@pytest.mark.parametrize("name", sorted(PAGES))
async def test_a_person_s_own_preset_changes_the_score(
    catalog: RealDb, name: str
) -> None:
    _recipe(catalog)
    catalog.execute(
        "insert into public.member_score_settings (user_id, household_id, preset) "
        "values (%s, %s, 'planet')",
        (MEMBER_ID, HOUSEHOLD_ID),
    )
    # Planet: the same foods, scored with the environment at half the weight.
    mine = _badges(await _page(catalog, PAGES[name], MEMBER_ID))
    assert {food: mine[food] for food in PLANET} == PLANET
    # The owner has no row: Balanced, as before.
    owner = _badges(await _page(catalog, PAGES[name], OWNER_ID))
    assert owner[YOGURT] == (96, "good")
    assert owner[MIX] == (43, "middling")


async def test_a_custom_weighting_changes_the_score(catalog: RealDb) -> None:
    weights = {"nutrition": 0, "processing": 100, "additives": 0, "environment": 0}
    catalog.execute(
        "insert into public.member_score_settings (user_id, household_id, preset, "
        "weights) values (%s, %s, 'custom', %s::jsonb)",
        (ADMIN_ID, HOUSEHOLD_ID, json.dumps(weights)),
    )
    got = _badges(await _page(catalog, PAGES["groceries"], ADMIN_ID))
    # Only the processing part counts: NOVA 1 is the top, NOVA 3 is low.
    assert got[YOGURT][0] == 100
    low = got[MIX][0]
    assert low is not None
    assert low < 43


async def test_the_household_default_scores_a_person_with_no_choice_of_their_own(
    catalog: RealDb,
) -> None:
    catalog.execute(
        "update public.households set household_preferences = %s::jsonb where id = %s",
        (
            json.dumps({"score.default": {"preset": "planet", "weights": None}}),
            HOUSEHOLD_ID,
        ),
    )
    got = _badges(await _page(catalog, PAGES["usuals"]))
    assert {food: got[food] for food in PLANET} == PLANET
    # A person who chose "household" is on it, too; one who chose Balanced is not.
    catalog.execute(
        "insert into public.member_score_settings (user_id, household_id, preset) "
        "values (%s, %s, 'balanced')",
        (MEMBER_ID, HOUSEHOLD_ID),
    )
    own = _badges(await _page(catalog, PAGES["usuals"], MEMBER_ID))
    assert own[MIX] == (43, "middling")


async def test_the_score_is_worked_out_with_one_read_of_the_settings(
    catalog: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The settings are read once for the page, not once for each row."""
    from foodable_api.domains.foods import repository

    reads: list[str] = []
    read = repository.member_score_settings

    async def counted(*args: Any, **kwargs: Any) -> Any:
        reads.append("read")
        return await read(*args, **kwargs)

    monkeypatch.setattr(repository, "member_score_settings", counted)
    page = await _page(catalog, PAGES["fridge"])
    assert len(reads) == 1
    # The one read scored every row of the page, not only the first.
    got = _badges(page)
    assert {food: got[food] for food in BALANCED} == BALANCED


# ---- a food's product page


async def test_a_product_page_reads_the_settings_once(
    catalog: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page scores its rows and builds its score section from one read of the
    viewer's settings: one read of the household's default, as before rows were scored.
    (Each member's own row is read once more, to rate the product for them.)"""
    from foodable_api.domains.foods import repository

    reads: list[str] = []
    read = repository.household_score_default

    async def counted(*args: Any, **kwargs: Any) -> Any:
        reads.append("read")
        return await read(*args, **kwargs)

    monkeypatch.setattr(repository, "household_score_default", counted)
    (res,) = await get_all(
        catalog, OWNER_ID, f"/api/v1/foods/foods/{BRAND}/product-page"
    )
    assert res.status_code == 200, res.text
    assert len(reads) == 1
    page = res.json()
    assert page["food"]["score"] == 43
    assert page["score"] is not None


async def test_a_product_page_scores_the_food_and_its_plain_food(
    catalog: RealDb,
) -> None:
    page = await _page(catalog, f"/api/v1/views/kitchen-pages/products/{BRAND}")
    item = page["product"]
    assert (item["food"]["score"], item["food"]["score_label"]) == (43, "middling")
    # The plain food it is filed under reads this product, its usual.
    assert (item["plain"]["score"], item["plain"]["score_label"]) == (43, "middling")


async def test_a_plain_food_page_with_no_usual_shows_its_own_score(
    catalog: RealDb,
) -> None:
    page = await _page(catalog, f"/api/v1/views/kitchen-pages/products/{OATS}")
    assert page["product"]["food"]["score"] == 96
    assert page["product"]["plain"] is None


async def _catalog_route_badges(
    real: RealDb, user_id: str
) -> dict[str, tuple[int | None, str]]:
    (res,) = await get_all(real, user_id, "/api/v1/foods/food-rows")
    assert res.status_code == 200, res.text
    return {r["id"]: (r["score"], r["score_label"]) for r in res.json()["foods"]}


@pytest.mark.parametrize("user_id", [OWNER_ID, MEMBER_ID])
async def test_the_food_rows_route_scores_each_row_as_the_pages_do(
    catalog: RealDb, user_id: str
) -> None:
    """``/foods/food-rows`` (the past-meal rows the web draws a badge from) answers
    the badge a page answers for the same viewer, for each preset."""
    catalog.execute(
        "insert into public.member_score_settings (user_id, household_id, preset) "
        "values (%s, %s, 'planet')",
        (MEMBER_ID, HOUSEHOLD_ID),
    )
    rows = await _catalog_route_badges(catalog, user_id)
    assert rows == {
        k: v
        for k, v in _badges(await _page(catalog, PAGES["fridge"], user_id)).items()
        if k in rows
    }
    expected = PLANET if user_id == MEMBER_ID else BALANCED
    assert {food: rows[food] for food in expected} == expected


@pytest.mark.parametrize("user_id", [OWNER_ID, MEMBER_ID])
@pytest.mark.parametrize("food", [f for f in BALANCED if f != OLD_RICE])
async def test_a_product_page_scores_its_food_as_the_catalog_does(
    catalog: RealDb, food: str, user_id: str
) -> None:
    """Whatever the page is for: a plain food with a live usual (Milk), one whose
    usual is archived or filed elsewhere (Rice, Tea), a product (Brand milk) and
    its plain food all carry the badge the catalog gives the same food."""
    catalog.execute(
        "insert into public.member_score_settings (user_id, household_id, preset) "
        "values (%s, %s, 'planet')",
        (MEMBER_ID, HOUSEHOLD_ID),
    )
    expected = await _catalog_route_badges(catalog, user_id)
    page = await _page(catalog, f"/api/v1/views/kitchen-pages/products/{food}", user_id)
    shown = page["product"]["food"]
    assert (shown["score"], shown["score_label"]) == expected[food]
    plain = page["product"]["plain"]
    if plain is not None:
        assert (plain["score"], plain["score_label"]) == expected[plain["id"]]


async def test_the_product_page_route_itself_is_scored_for_the_viewer(
    catalog: RealDb,
) -> None:
    (res,) = await get_all(
        catalog, OWNER_ID, f"/api/v1/foods/foods/{MILK}/product-page"
    )
    assert res.status_code == 200, res.text
    food = res.json()["food"]
    assert (food["score"], food["score_label"]) == (43, "middling")


async def test_a_plain_food_page_with_a_live_usual_shows_the_usual_s_score(
    catalog: RealDb,
) -> None:
    page = await _page(catalog, f"/api/v1/views/kitchen-pages/products/{MILK}")
    assert page["product"]["plain"] is None
    assert page["product"]["food"]["score"] == 43
    assert page["product"]["food"]["score_label"] == "middling"


async def test_a_product_with_no_quality_data_has_none_on_its_page(
    catalog: RealDb,
) -> None:
    page = await _page(catalog, f"/api/v1/views/kitchen-pages/products/{BARE}")
    food = page["product"]["food"]
    assert (food["score"], food["score_label"]) == (None, "not_enough_data")


# ---- Open Food Facts hits


COLA = "5449000000996"


async def test_a_hit_from_the_copy_carries_the_score_its_quality_earns(
    seeded: RealDb,
) -> None:
    (answer,) = await get_all(
        seeded, OWNER_ID, "/api/v1/views/log-pages/search/off?q=cola"
    )
    assert answer.status_code == 200, answer.text
    [hit] = answer.json()["hits"]
    assert hit["barcode"] == COLA
    assert isinstance(hit["score"], int)
    assert 0 <= hit["score"] <= 100
    assert hit["score_label"] in {"good", "middling", "poor"}
    # The same quality scored for another weighting gives another number.
    seeded.execute(
        "insert into public.member_score_settings (user_id, household_id, preset) "
        "values (%s, %s, 'planet')",
        (MEMBER_ID, HOUSEHOLD_ID),
    )
    (planet,) = await get_all(
        seeded, MEMBER_ID, "/api/v1/views/log-pages/search/off?q=cola"
    )
    [hit_for_planet] = planet.json()["hits"]
    assert hit_for_planet["score"] != hit["score"]


async def test_no_hits_while_the_copy_is_not_ready_has_no_scores(
    seeded: RealDb,
) -> None:
    seeded.execute("update public.off_sync_state set ready = false where id = 1")
    (answer,) = await get_all(
        seeded, OWNER_ID, "/api/v1/views/log-pages/search/off?q=cola"
    )
    assert answer.json() == {"hits": [], "barcode_food_ids": {}}


# ---- The score golden
#
# The score of every product the app preview draws, and a few more, for each way of
# weighting it: the api's answer, kept in ``tests/fixtures/product_scores.json``.
#
# The web only draws the api's score and works none out itself.
# ``apps/web/tests/parity/preview-scores.test.ts`` checks the scores the app preview
# states by hand against this same file. The file is the api's answer: a change to it
# is read in review, and the test fails when the api answers anything else. To write
# it again after a change meant to move a score:
#
#     WRITE_SCORE_GOLDEN=1 bun run api:test tests/domains/views/test_routes.py -k golden

GOLDEN = Path(__file__).parents[2] / "fixtures" / "product_scores.json"
WRITE = "WRITE_SCORE_GOLDEN"

type QualityData = dict[str, Any]


def _quality(
    nutriscore: str | None,
    nova: int | None,
    eco: str | None,
    additives: list[str] | None,
) -> QualityData:
    return {
        "nutriscore_grade": nutriscore,
        "nova_group": nova,
        "ecoscore_grade": eco,
        "additives_tags": additives,
    }


# The foods the app preview draws a product from, by the preview's own ids, then foods
# that fill in what they leave out: the best and the worst, an additive of each tier, one grade.
FOODS: list[dict[str, Any]] = [
    {
        "id": "f-product-full",
        "name": "Greek yogurt, plain 2%",
        "quality": _quality("a", 1, "b", []),
    },
    {
        "id": "f-product-partial",
        "name": "Trail mix",
        "quality": _quality("c", 3, None, None),
    },
    {"id": "f-product-none", "name": "Spice blend", "quality": None},
    {"id": "f-product-serving", "name": "Half & Half", "quality": None},
    {
        "id": "best",
        "name": "Best of everything",
        "quality": _quality("a", 1, "a-plus", []),
    },
    {
        "id": "worst",
        "name": "Worst of everything",
        "quality": _quality("e", 4, "f", ["en:e250", "en:e621"]),
    },
    {
        "id": "additives-of-each-tier",
        "name": "An additive of each tier",
        "quality": _quality("b", 2, "c", ["en:e150d", "en:e330", "en:e250"]),
    },
    {
        "id": "one-grade",
        "name": "One grade only",
        "quality": _quality("c", None, None, None),
    },
    {
        "id": "one-group",
        "name": "One group only",
        "quality": _quality(None, 4, None, None),
    },
    {
        "id": "one-additive",
        "name": "One additive only",
        "quality": _quality(None, None, None, ["en:e330"]),
    },
    {
        "id": "nothing-known",
        "name": "A row with nothing in it",
        "quality": _quality(None, None, None, None),
    },
]

WEIGHTS: dict[str, dict[str, float]] = {
    **{name: dict(weights) for name, weights in ps.SCORE_PRESETS.items()},
    "custom-processing-only": {
        "nutrition": 0,
        "processing": 100,
        "additives": 0,
        "environment": 0,
    },
    "custom-three-parts": {
        "nutrition": 33,
        "processing": 33,
        "additives": 34,
        "environment": 0,
    },
}


def _uuid(n: int) -> str:
    return f"00000000-0000-4000-8000-1d00000000{n:02d}"


def _seed(real: RealDb) -> None:
    for n, food in enumerate(FOODS):
        quality: QualityData | None = food["quality"]
        q = quality or {}
        real.execute(
            "insert into public.foods (id, household_id, kind, name, normalized_name, "
            "nutriscore_grade, nova_group, ecoscore_grade, additives_tags, "
            "off_quality_fetched_at) values (%s, %s, 'food', %s, %s, %s, %s, %s, %s, "
            "case when %s then now() end)",
            (
                _uuid(n),
                HOUSEHOLD_ID,
                food["name"],
                food["name"].lower(),
                q.get("nutriscore_grade"),
                q.get("nova_group"),
                q.get("ecoscore_grade"),
                q.get("additives_tags"),
                quality is not None,
            ),
        )


def _choose(real: RealDb, name: str, weights: dict[str, float]) -> None:
    custom = name not in ps.SCORE_PRESETS
    real.execute("delete from public.member_score_settings")
    real.execute(
        "insert into public.member_score_settings (user_id, household_id, preset, "
        "weights) values (%s, %s, %s, %s::jsonb)",
        (
            OWNER_ID,
            HOUSEHOLD_ID,
            "custom" if custom else name,
            json.dumps(weights) if custom else None,
        ),
    )


async def _answers(real: RealDb) -> dict[str, dict[str, dict[str, Any]]]:
    """Each food's score and label under each weighting, as the fridge page draws its
    badges, and as the same quality scores when it comes in as a search hit."""
    _seed(real)
    got: dict[str, dict[str, dict[str, Any]]] = {f["id"]: {} for f in FOODS}
    for name, weights in WEIGHTS.items():
        _choose(real, name, weights)
        (answer,) = await get_all(real, OWNER_ID, "/api/v1/views/kitchen-pages/fridge")
        assert answer.status_code == 200, answer.text
        rows = {r["id"]: r for r in answer.json()["page"]["foods"]["foods"]}
        for n, food in enumerate(FOODS):
            row = rows[_uuid(n)]
            badge = {"score": row["score"], "label": row["score_label"]}
            quality: QualityData | None = food["quality"]
            hit = {} if quality is None else {"quality": {**quality, "fetched_at": "x"}}
            score, label = foods.hit_badge(hit, weights)
            assert {"score": score, "label": label} == badge, (food["id"], name)
            got[food["id"]][name] = badge
    return got


async def test_the_score_of_every_preview_product_is_the_golden_s(
    seeded: RealDb,
) -> None:
    got = {
        "weights": WEIGHTS,
        "foods": FOODS,
        "scores": await _answers(seeded),
    }
    if os.environ.get(WRITE) == "1":
        # The file is under ``tests/fixtures/``, which ``bun fmt`` skips, so this
        # layout is the committed one.
        GOLDEN.write_text(json.dumps(got, indent=4, ensure_ascii=False) + "\n")
    assert got == json.loads(GOLDEN.read_text()), (
        f"the api scores differently from {GOLDEN.name}: if that is meant, write it "
        f"again with {WRITE}=1 and read the diff"
    )


# ============================================================================
# The views behind the forms that add a food say whether ``strict-macros`` is on, so
# the page shows the four macro fields as required, and every food row says whether its
# numbers are short.
# ============================================================================

FORMS = {
    "the log": "/api/v1/views/log-pages/today",
    "the log search": "/api/v1/views/log-pages/search",
    "a recipe's ingredient add": f"/api/v1/views/recipe-pages/recipes/{uuid.uuid4()}",
    "the fridge add": "/api/v1/views/kitchen-pages/fridge",
    "the grocery add": "/api/v1/views/kitchen-pages/groceries",
    "the usual add": "/api/v1/views/kitchen-pages/usuals",
}


async def read(real: RealDb, path: str) -> Any:
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", await create_session(OWNER_ID, None, None))
        answered = await client.get(path)
    assert answered.status_code == 200, answered.text
    return answered.json()["page"]


@pytest.mark.parametrize("form", sorted(FORMS))
async def test_a_form_s_view_says_the_macros_are_not_required_with_the_flag_off(
    kitchen: RealDb, form: str
) -> None:
    set_strict_macros(kitchen, False)
    assert (await read(kitchen, FORMS[form]))["macros_required"] is False


@pytest.mark.parametrize("form", sorted(FORMS))
async def test_a_form_s_view_says_the_macros_are_required_with_the_flag_on(
    kitchen: RealDb, form: str
) -> None:
    set_strict_macros(kitchen, True)
    assert (await read(kitchen, FORMS[form]))["macros_required"] is True


async def test_a_food_row_says_whether_its_numbers_are_short(kitchen: RealDb) -> None:
    page = await read(kitchen, FORMS["the fridge add"])
    rows = {row["id"]: row for row in page["foods"]["foods"]}
    assert rows[EGGS]["needs_macros"] is True
    assert rows[ROLL]["needs_macros"] is False


# ---- the agent icon: ``ai_icon`` on the food rows and recipe rows a page returns

MARKED_FOODS = (YOGURT, MILK, BRAND)
TWIN_ONE = "00000000-0000-4000-8000-1a3000000001"
TWIN_TWO = "00000000-0000-4000-8000-1a3000000002"
# The pages whose recipe rows the icon rides on.
RECIPE_PAGES = ("fridge", "saved", "recipes", "recipe", "log search")


def _mark_ai(real: RealDb) -> None:
    real.execute(
        "update public.foods set ai_made = true where id = any(%s::uuid[])",
        (list(MARKED_FOODS),),
    )
    real.execute("update public.recipes set ai_made = true where id = %s", (RECIPE,))


def _show_ai(real: RealDb, user_id: str, on: bool) -> None:
    real.execute(
        "insert into public.profiles (user_id, show_ai) values (%s, %s) "
        "on conflict (user_id) do update set show_ai = excluded.show_ai",
        (user_id, on),
    )


def _icons(page: dict[str, Any]) -> dict[str, bool]:
    return {
        row["id"]: row["ai_icon"]
        for row in [*page["foods"]["foods"], *page["foods"]["extra"]]
    }


@pytest.mark.parametrize("name", sorted(PAGES))
async def test_ai_icon_is_true_only_for_an_ai_made_row_and_a_viewer_whose_show_ai_is_on(
    catalog: RealDb, name: str
) -> None:
    _recipe(catalog)
    _mark_ai(catalog)
    # Off, and no profile row at all: nothing is shown, whatever was made.
    assert not any(_icons(await _page(catalog, PAGES[name])).values())
    _show_ai(catalog, OWNER_ID, False)
    assert not any(_icons(await _page(catalog, PAGES[name])).values())
    # On for the owner: only the marked rows, and only for them.
    _show_ai(catalog, OWNER_ID, True)
    got = _icons(await _page(catalog, PAGES[name]))
    assert {food for food, shown in got.items() if shown} == set(MARKED_FOODS) & set(
        got
    )
    assert got[YOGURT] is True
    assert got[BARE] is False
    # The viewer's switch is their own: a member with no row still sees none.
    member = await _page(catalog, PAGES[name], MEMBER_ID)
    assert not any(_icons(member).values())


@pytest.mark.parametrize("name", RECIPE_PAGES)
async def test_ai_icon_is_on_the_recipe_rows_of_a_viewer_whose_show_ai_is_on(
    catalog: RealDb, name: str
) -> None:
    _recipe(catalog)
    catalog.execute(
        "insert into public.recipes (id, household_id, creator_id, name, "
        "yield_portions) values (%s, %s, %s, 'Plain', 2)",
        ("00000000-0000-4000-8000-1a1000000002", HOUSEHOLD_ID, OWNER_ID),
    )
    _mark_ai(catalog)

    async def icons(user_id: str) -> dict[str, bool]:
        rows = (await _page(catalog, PAGES[name], user_id))["recipes"]["recipes"]
        return {row["name"]: row["ai_icon"] for row in rows}

    assert not any((await icons(OWNER_ID)).values())
    _show_ai(catalog, OWNER_ID, True)
    shown = await icons(OWNER_ID)
    assert shown["Porridge"] is True
    assert shown.get("Plain", False) is False
    assert not any((await icons(MEMBER_ID)).values())


@pytest.mark.parametrize("on", [False, True])
async def test_a_product_page_and_the_duplicates_page_carry_the_icon_the_same_way(
    catalog: RealDb, on: bool
) -> None:
    _mark_ai(catalog)
    _food(catalog, TWIN_ONE, "Twin Muesli")
    _food(catalog, TWIN_TWO, "Large Twin Muesli")
    catalog.execute("update public.foods set ai_made = true where id = %s", (TWIN_ONE,))
    _show_ai(catalog, OWNER_ID, on)
    page = await _page(catalog, f"/api/v1/views/kitchen-pages/products/{BRAND}")
    assert page["product"]["food"]["ai_icon"] is on
    assert page["product"]["plain"]["ai_icon"] is on
    other = await _page(catalog, f"/api/v1/views/kitchen-pages/products/{BARE}")
    assert other["product"]["food"]["ai_icon"] is False
    pairs = (await _page(catalog, "/api/v1/views/settings/possible-duplicates"))[
        "duplicates"
    ]["pairs"]
    shown = {
        row["id"]: row["ai_icon"]
        for pair in pairs
        for row in (pair["subject"], pair["related"])
    }
    assert set(shown) == {TWIN_ONE, TWIN_TWO}
    assert shown == {TWIN_ONE: on, TWIN_TWO: False}


@pytest.mark.parametrize("name", sorted(PAGES))
async def test_a_page_adds_the_icon_only_to_the_rows_it_already_returned(
    catalog: RealDb, name: str
) -> None:
    _recipe(catalog)
    _mark_ai(catalog)
    _show_ai(catalog, OWNER_ID, True)
    page = await _page(catalog, PAGES[name])
    (catalog_answer,) = await get_all(catalog, OWNER_ID, "/api/v1/foods/food-rows")
    rows = catalog_answer.json()
    # The icon is true for exactly the marked rows, not merely the same as the catalog's.
    assert {row["id"] for row in rows["foods"] if row["ai_icon"]} == set(
        MARKED_FOODS
    ) & {row["id"] for row in rows["foods"]}
    assert any(row["ai_icon"] for row in page["foods"]["foods"])
    # Row for row what the catalog route answers for the same viewer, icon included.
    assert page["foods"]["foods"] == rows["foods"]
    assert [row["id"] for row in page["foods"]["foods"]] == [
        row["id"] for row in rows["foods"]
    ]
    assert set(page["foods"]["foods"][0]) == set(rows["foods"][0]) | {"ai_icon"}


async def _statements(real: RealDb, path: str, monkeypatch: pytest.MonkeyPatch) -> int:
    from psycopg import AsyncConnection

    asked: list[object] = []
    execute = AsyncConnection.execute

    async def counted(self: Any, query: Any, params: Any = None, **kw: Any) -> Any:
        # The per-connection role binding repeats with how the page's reads share
        # connections, which is timing: only the reads themselves are counted.
        if "set_config" not in str(query):
            asked.append(query)
        return await execute(self, query, params, **kw)

    with monkeypatch.context() as scope:
        scope.setattr(AsyncConnection, "execute", counted)
        await _page(real, path)
    return len(asked)


@pytest.mark.parametrize("name", sorted(PAGES))
async def test_the_icon_costs_no_statement_per_row(
    catalog: RealDb, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _recipe(catalog)
    _mark_ai(catalog)
    _show_ai(catalog, OWNER_ID, True)
    await _page(catalog, PAGES[name])  # the first read syncs notices: not counted
    few = await _statements(catalog, PAGES[name], monkeypatch)
    for n in range(12):
        _food(catalog, f"00000000-0000-4000-8000-1a2000000{n:03d}", f"Extra {n}")
        catalog.execute(
            "insert into public.recipes (id, household_id, creator_id, name, "
            "yield_portions, ai_made) values (%s, %s, %s, %s, 2, true)",
            (
                f"00000000-0000-4000-8000-1a4000000{n:03d}",
                HOUSEHOLD_ID,
                OWNER_ID,
                f"Extra stew {n}",
            ),
        )
    catalog.execute("update public.foods set ai_made = true")
    # Twelve more marked foods and recipes, shown: the same statements.
    assert await _statements(catalog, PAGES[name], monkeypatch) == few


async def test_the_flag_that_made_a_row_never_leaves_the_api(catalog: RealDb) -> None:
    _recipe(catalog)
    _mark_ai(catalog)
    _show_ai(catalog, OWNER_ID, True)
    paths = [
        *PAGES.values(),
        f"/api/v1/views/kitchen-pages/products/{BRAND}",
        "/api/v1/views/settings/possible-duplicates",
        "/api/v1/foods/food-rows",
        "/api/v1/foods/foods",
        "/api/v1/recipes/recipe-rows",
        "/api/v1/profile/profiles/me",
    ]
    answers = await get_all(catalog, OWNER_ID, *paths)
    for path, answer in zip(paths, answers, strict=True):
        assert answer.status_code == 200, path
        assert "ai_made" not in answer.text, path
    # The icon, which is what is sent instead, is there for the marked rows.
    assert '"ai_icon":true' in answers[
        paths.index("/api/v1/foods/food-rows")
    ].text.replace(" ", "")
    assert "ai_made" not in json.dumps(auth_app(catalog).openapi())


# ---------------------------------------------------------------------------
# Locked rows: A meal row on the log pages says whether it is locked: it has no items and
# ``strict-macros`` is on. No page draws it yet, so the flag off answers with ``false``
# on every row, whatever its items.

LK_WEEK = "2026-12-02"


def _lk_meal(
    real: RealDb, n: int, with_items: bool, user_id: str = OWNER_ID, day: str = LK_WEEK
) -> str:
    meal_id = f"00000000-0000-4000-8000-0e2000000{n:03d}"
    real.execute(
        "insert into public.meals (id, user_id, description, meal_type, calories, "
        "logged_at) values (%s, %s, %s, 'lunch', 100, %s)",
        (meal_id, user_id, f"Meal {n}", f"{day}T12:00:00Z"),
    )
    if with_items:
        real.execute(
            "insert into public.meal_items (meal_id, user_id, household_id, label, "
            "amount, unit) values (%s, %s, %s, 'Eggs', 2, 'each')",
            (meal_id, user_id, HOUSEHOLD_ID),
        )
    return meal_id


async def _lk_rows(
    real: RealDb, path: str, key: str, user_id: str = OWNER_ID
) -> dict[str, Any]:
    """The page's meal rows at ``key``, by id."""
    ((res),) = await get_all(real, user_id, path)
    assert res.status_code == 200, res.text
    return {row["id"]: row for row in res.json()["page"][key]}


# Where a row is read: Today's day and week, Trends' window and the recent log.
LK_READS = [
    (f"{TODAY}?date={LK_WEEK}", "meals"),
    (f"{TODAY}?date={LK_WEEK}", "week_meals"),
    (TRENDS, "meals"),
    (RECENT, "history"),
    (f"{RECENT}?q=Meal", "history"),
]
LK_IDS = ["today", "week", "trends", "recent", "search"]


@pytest.mark.parametrize(("path", "key"), LK_READS, ids=LK_IDS)
async def test_locked_rows_with_the_flag_off_none_is_locked(
    seeded: RealDb, at_now: None, path: str, key: str
) -> None:
    bare = _lk_meal(seeded, 1, with_items=False)
    items = _lk_meal(seeded, 2, with_items=True)
    rows = await _lk_rows(seeded, path, key)
    assert {bare, items} <= set(rows)
    assert [rows[bare]["locked"], rows[items]["locked"]] == [False, False]


@pytest.mark.parametrize(("path", "key"), LK_READS, ids=LK_IDS)
async def test_locked_rows_with_the_flag_on_a_meal_with_no_items_is_locked(
    seeded: RealDb, at_now: None, path: str, key: str
) -> None:
    set_strict_macros(seeded, True)
    bare = _lk_meal(seeded, 1, with_items=False)
    items = _lk_meal(seeded, 2, with_items=True)
    rows = await _lk_rows(seeded, path, key)
    assert {bare, items} <= set(rows)
    assert [rows[bare]["locked"], rows[items]["locked"]] == [True, False]


@pytest.mark.parametrize(("path", "key"), LK_READS, ids=LK_IDS)
async def test_locked_rows_a_meal_with_many_items_is_not_locked(
    seeded: RealDb, at_now: None, path: str, key: str
) -> None:
    set_strict_macros(seeded, True)
    meal_id = _lk_meal(seeded, 1, with_items=True)
    seeded.execute(
        "insert into public.meal_items (meal_id, user_id, household_id, label, "
        "sort_order) values (%s, %s, %s, 'Toast', 1), (%s, %s, %s, 'Jam', 2)",
        (meal_id, OWNER_ID, HOUSEHOLD_ID) * 2,
    )
    rows = await _lk_rows(seeded, path, key)
    assert rows[meal_id]["locked"] is False


async def test_locked_rows_a_peer_s_rows_follow_the_same_rule(
    seeded: RealDb, at_now: None
) -> None:
    set_strict_macros(seeded, True)
    bare = _lk_meal(seeded, 1, with_items=False, user_id=MEMBER_ID)
    items = _lk_meal(seeded, 2, with_items=True, user_id=MEMBER_ID)
    for key in ("meals", "week_meals"):
        rows = await _lk_rows(seeded, f"{TODAY}?member={MEMBER_ID}&date={LK_WEEK}", key)
        assert [rows[bare]["locked"], rows[items]["locked"]] == [True, False]


async def test_locked_rows_a_quick_log_is_not_locked(
    seeded: RealDb, at_now: None
) -> None:
    """A quick log made a food and has one item of it."""
    set_strict_macros(seeded, True)
    quick = _lk_meal(seeded, 1, with_items=True)
    seeded.execute("update public.meal_items set typed_totals = true")
    rows = await _lk_rows(seeded, f"{TODAY}?date={LK_WEEK}", "meals")
    assert rows[quick]["locked"] is False


def _lk_one_item_is_locked(count: int) -> bool:
    return count == 1


async def test_locked_rows_the_view_asks_the_nutrition_rule(
    seeded: RealDb, at_now: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flip ``is_locked_meal`` and every row follows: the view holds no rule of its own."""
    set_strict_macros(seeded, True)
    bare = _lk_meal(seeded, 1, with_items=False)
    items = _lk_meal(seeded, 2, with_items=True)
    monkeypatch.setattr(nutrition, "is_locked_meal", _lk_one_item_is_locked)
    for path, key in LK_READS:
        rows = await _lk_rows(seeded, path, key)
        assert [rows[bare]["locked"], rows[items]["locked"]] == [False, True], path


async def test_locked_rows_a_flag_off_page_counts_no_items(
    seeded: RealDb, at_now: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count of a row's items is a read only a flag that is on needs."""
    counted: list[Any] = []
    real_count = nutrition.item_counts

    async def spy(*args: Any) -> dict[str, int]:
        counted.append(args)
        return await real_count(*args)

    monkeypatch.setattr(nutrition, "item_counts", spy)
    _lk_meal(seeded, 1, with_items=False)
    await _lk_rows(seeded, TRENDS, "meals")
    assert counted == []
    set_strict_macros(seeded, True)
    await _lk_rows(seeded, TRENDS, "meals")
    assert len(counted) == 1


SAVED_OATS = "00000000-0000-4000-8000-0000000c0001"
SAVED_NO_NAME = "00000000-0000-4000-8000-0000000c0002"
SAVED_STALE = "00000000-0000-4000-8000-0000000c0003"
SAVED_PLAIN = "00000000-0000-4000-8000-0000000c0004"


def _saved_foods_with_ingredients(real: RealDb) -> None:
    real.execute(
        "insert into public.off_concepts (id, name_en, folded, folded_slug, parents) "
        "values ('en:oat', 'Oat', 'oat', 'oat', '{}'), "
        "('en:no-english-name', null, 'no english name', 'no english name', '{}')"
    )
    for food_id, name, concept in (
        (SAVED_OATS, "Oats", "en:oat"),
        (SAVED_NO_NAME, "Mystery", "en:no-english-name"),
        (SAVED_STALE, "Gone", "en:gone-from-the-file"),
        (SAVED_PLAIN, "Plain", None),
    ):
        _food(real, food_id, name)
        real.execute(
            "update public.foods set concept = %s, concept_source = %s where id = %s",
            (concept, None if concept is None else "name", food_id),
        )


async def test_each_food_of_the_saved_foods_view_carries_its_ingredient(
    seeded: RealDb,
) -> None:
    _saved_foods_with_ingredients(seeded)

    page = await _page(seeded, PAGES["saved"])

    by_id = {row["id"]: row["concept"] for row in page["foods"]["foods"]}
    assert by_id[SAVED_OATS] == {"id": "en:oat", "name": "Oat"}
    # An entry with no English name, and one a newer taxonomy no longer has, show by
    # their slug.
    assert by_id[SAVED_NO_NAME] == {
        "id": "en:no-english-name",
        "name": "no english name",
    }
    assert by_id[SAVED_STALE] == {
        "id": "en:gone-from-the-file",
        "name": "gone from the file",
    }
    assert by_id[SAVED_PLAIN] is None


async def test_the_names_of_the_ingredients_are_read_in_one_statement(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _saved_foods_with_ingredients(seeded)
    asked: list[int] = []
    original = foods.FoodsStore.concept_names

    async def counting(self: Any, concepts: Any) -> Any:
        asked.append(len(list(concepts)))
        return await original(self, concepts)

    monkeypatch.setattr(foods.FoodsStore, "concept_names", counting)

    page = await _page(seeded, PAGES["saved"])

    assert len(page["foods"]["foods"]) >= 4
    assert asked == [3]


# ---- a quick-logged food in the views: per serving, its mark, its meals

QV_PLAIN = "00000000-0000-4000-8000-0000000d0001"
QV_USUAL = "00000000-0000-4000-8000-0000000d0002"
QV_BURRITO = {
    "meal_type": "lunch",
    "description": "Burrito",
    "calories": 850,
    "protein_g": 30,
    "carbs_g": 90,
    "fat_g": 35,
}


async def _qv_send(
    real: RealDb, method: str, path: str, body: Any = None, user_id: str = OWNER_ID
) -> Any:
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", await create_session(user_id, None, None))
        res = await client.request(method, path, json=body)
    assert res.status_code < 300, res.text
    return res.json() if res.content else None


async def _qv_burrito(real: RealDb, logs: int = 1) -> str:
    """A burrito quick logged ``logs`` times, as the web's quick log posts it: the
    food it made, one live row."""
    for n in range(logs):
        await _qv_send(
            real,
            "POST",
            "/api/v1/nutrition/meals",
            {**QV_BURRITO, "logged_at": f"2026-12-01T1{n}:00:00.000Z"},
        )
    return str(
        real.scalar(
            "select id::text from public.foods where name = 'Burrito' and quick_logged"
        )
    )


def _qv_food_under(real: RealDb, plain: str) -> None:
    """A product filed under the food with all four macros, its usual: 200 kcal per
    100 g."""
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "brand, generic_food_id, calories, protein_g, carbs_g, fat_g, "
        "nutrition_source) values (%s, %s, 'food', 'Deli wrap', 'deli wrap', 'Deli', "
        "%s, 200, 8, 20, 9, 'manual')",
        (QV_USUAL, HOUSEHOLD_ID, plain),
    )
    real.execute(
        "update public.foods set usual_product_id = %s where id = %s",
        (QV_USUAL, plain),
    )


def _qv_ordinary(real: RealDb) -> None:
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "calories, protein_g, carbs_g, fat_g, nutrition_source) values "
        "(%s, %s, 'food', 'Rice', 'rice', 130, 2.7, 28, 0.3, 'manual')",
        (QV_PLAIN, HOUSEHOLD_ID),
    )


def _qv_rows(page: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["name"]: row for row in page["foods"]["foods"]}


@pytest.mark.parametrize("view", ["saved", "log search"])
async def test_a_quick_logged_food_s_row_says_it_is_per_serving_and_marked(
    seeded: RealDb, view: str
) -> None:
    _qv_ordinary(seeded)
    burrito = await _qv_burrito(seeded)
    rows = _qv_rows(await _page(seeded, PAGES[view]))
    row = rows["Burrito"]
    assert row["id"] == burrito
    assert (row["quick_logged"], row["per_serving"]) == (True, True)
    # One serving is 850 kcal: the numbers it reads are the numbers it holds.
    assert row["effective"]["calories"] == 850
    # An ordinary food is neither.
    assert (rows["Rice"]["quick_logged"], rows["Rice"]["per_serving"]) == (False, False)


@pytest.mark.parametrize("view", ["saved", "log search"])
async def test_a_quick_logged_food_under_a_usual_with_numbers_is_marked_but_not_per_serving(
    seeded: RealDb, view: str
) -> None:
    burrito = await _qv_burrito(seeded)
    _qv_food_under(seeded, burrito)
    row = _qv_rows(await _page(seeded, PAGES[view]))["Burrito"]
    # The mark is kept for the Edit food sheet; the food reads the usual's per 100 g.
    assert (row["quick_logged"], row["per_serving"]) == (True, False)
    assert row["effective"]["calories"] == 200
    assert row["effective"]["product"]["id"] == QV_USUAL


async def test_the_rule_returns_when_the_usual_goes(seeded: RealDb) -> None:
    burrito = await _qv_burrito(seeded)
    _qv_food_under(seeded, burrito)
    seeded.execute(
        "update public.foods set archived_at = now() where id = %s", (QV_USUAL,)
    )
    row = _qv_rows(await _page(seeded, PAGES["saved"]))["Burrito"]
    assert (row["quick_logged"], row["per_serving"]) == (True, True)
    assert row["effective"]["calories"] == 850


async def test_the_product_page_of_a_quick_logged_food_reads_its_numbers_and_factors(
    seeded: RealDb,
) -> None:
    _qv_ordinary(seeded)
    burrito = await _qv_burrito(seeded)
    path = "/api/v1/views/kitchen-pages/products/"
    alone = (await _page(seeded, path + burrito))["product"]["food"]
    assert (alone["quick_logged"], alone["per_serving"]) == (True, True)
    assert alone["effective"]["calories"] == 850
    # The quick log stored no weight: the factors say so, and a typed one is carried.
    assert alone["effective"]["grams_per_each"] is None
    seeded.execute(
        "update public.foods set grams_per_each = 340 where id = %s", (burrito,)
    )
    typed = (await _page(seeded, path + burrito))["product"]["food"]
    assert typed["effective"]["grams_per_each"] == 340
    assert (typed["quick_logged"], typed["per_serving"]) == (True, True)
    # Under a usual with numbers the page reads the usual's, as per 100 g.
    _qv_food_under(seeded, burrito)
    under = (await _page(seeded, path + burrito))["product"]["food"]
    assert (under["quick_logged"], under["per_serving"]) == (True, False)
    assert under["effective"]["calories"] == 200
    # An ordinary food carries its numbers and neither flag.
    ordinary = (await _page(seeded, path + QV_PLAIN))["product"]["food"]
    assert ordinary["effective"]["calories"] == 130
    assert (ordinary["quick_logged"], ordinary["per_serving"]) == (False, False)


async def test_a_product_page_s_plain_food_carries_the_same_fields(
    seeded: RealDb,
) -> None:
    burrito = await _qv_burrito(seeded)
    _qv_food_under(seeded, burrito)
    page = await _page(seeded, f"/api/v1/views/kitchen-pages/products/{QV_USUAL}")
    plain = page["product"]["plain"]
    assert plain["id"] == burrito
    assert (plain["quick_logged"], plain["per_serving"]) == (True, False)
    assert plain["effective"]["calories"] == 200
    assert page["product"]["food"]["per_serving"] is False


async def test_a_past_meal_s_row_in_the_log_search_names_the_food_of_its_quick_log(
    seeded: RealDb, at_now: None
) -> None:
    _meal(seeded, SOUP, "Tomato soup", "2026-12-01T09:00:00Z")
    burrito = await _qv_burrito(seeded, logs=3)
    for query in ("", "?q=burrito"):
        page = await _page(seeded, RECENT + query)
        quick = [m for m in page["history"] if m["description"] == "Burrito"]
        assert len(quick) == 3
        assert {m["quick_food_id"] for m in quick} == {burrito}
        # A meal that is no quick log names no food, and is not a food to pick.
        soup = [m for m in page["history"] if m["id"] == SOUP]
        assert all(m["quick_food_id"] is None for m in soup)
        assert all(item["food_id"] == burrito for m in quick for item in m["items"])
    # One of them edited to two foods is a meal of its own, not the food's quick log.
    edited = quick[0]["id"]
    await _qv_send(
        seeded,
        "PATCH",
        f"/api/v1/nutrition/meals/{edited}",
        {
            "items": [
                {"food_id": burrito, "amount": 1, "unit": "each"},
                {"food_id": burrito, "amount": 2, "unit": "each"},
            ]
        },
    )
    page = await _page(seeded, RECENT)
    ids = {m["id"] for m in quick}
    rows = {m["id"]: m for m in page["history"] if m["id"] in ids}
    assert [i["typed_totals"] for i in rows[edited]["items"]].count(True) == 1
    assert {k: m["quick_food_id"] for k, m in rows.items()} == {
        i: None if i == edited else burrito for i in ids
    }
    # The mark going takes it away: the food is then an ordinary one.
    await _qv_send(seeded, "PATCH", f"/api/v1/foods/foods/{burrito}", {"calories": 250})
    page = await _page(seeded, RECENT)
    assert all(m["quick_food_id"] is None for m in page["history"])
