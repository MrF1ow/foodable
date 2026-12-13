"""``/api/v1/views``: each view is its parts, read with one ``viewer()``."""

from typing import Any

import pytest

from foodable_api.core.auth import viewer as viewer_module
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.clock import PARITY_NOW_ENV
from tests.core.conftest import (
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    served,
)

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


async def test_only_the_viewer_s_own_today_reads_yesterday_s_meals(
    seeded: RealDb, at_now: None
) -> None:
    """Yesterday's meals feed the copy-yesterday hints, which only the viewer's
    own today shows (d3bb0311 read them for ``viewingToday && !readOnly``); another
    day or a peer's day reads none."""
    mine = _log(seeded, 1, "2026-12-01T12:00:00Z")
    _log(seeded, 2, "2026-12-01T12:00:00Z", MEMBER_ID)
    own_today = await _page(seeded, TODAY)
    assert [m["id"] for m in own_today["yesterday_meals"]] == [mine]
    own_other_day = await _page(seeded, f"{TODAY}?date=2026-11-30")
    assert own_other_day["yesterday_meals"] == []
    peer_today = await _page(seeded, f"{TODAY}?member={MEMBER_ID}")
    assert peer_today["yesterday_meals"] == []
    peer_today_as_member = await _page(seeded, f"{TODAY}?member={OWNER_ID}", MEMBER_ID)
    assert peer_today_as_member["yesterday_meals"] == []


async def test_the_recipe_pages_still_carry_the_empty_week_an_older_web_reads(
    seeded: RealDb, at_now: None
) -> None:
    """The api deploys before the web, so the web one release back still reads
    ``week`` on the recipe list and ``upcoming`` on a recipe's page: both stay for
    one release, with no rows, in the shape that web reads."""
    empty: dict[str, Any] = {
        "today": "2026-12-02",
        "timezone": "UTC",
        "plans": [],
        "rules": [],
        "overrides": [],
        "portions": [],
    }
    listing, one = await get_all(
        seeded,
        OWNER_ID,
        "/api/v1/views/recipe-pages/list",
        f"/api/v1/views/recipe-pages/recipes/{SOUP}",
    )
    assert (listing.status_code, one.status_code) == (200, 200)
    assert listing.json()["page"]["week"] == empty
    assert one.json()["page"]["upcoming"] == empty


async def test_the_week_view_an_older_web_reads_for_today_answers_empty(
    seeded: RealDb, at_now: None
) -> None:
    """The web one release back reads ``/recipe-pages/week`` for every member's
    Today (only a 403 is caught), so the route stays for one release: the owner and
    a member both get 200 and an empty week in the shape that web reads."""
    empty: dict[str, Any] = {
        "today": "2026-12-02",
        "timezone": "UTC",
        "plans": [],
        "rules": [],
        "overrides": [],
        "portions": [],
    }
    path = "/api/v1/views/recipe-pages/week"
    (owner,) = await get_all(seeded, OWNER_ID, path)
    (member,) = await get_all(seeded, MEMBER_ID, path)
    assert (owner.status_code, member.status_code) == (200, 200)
    for answer, who in ((owner, OWNER_ID), (member, MEMBER_ID)):
        body = answer.json()
        assert body["viewer"]["user"]["id"] == who
        assert sorted(body["page"]) == ["foods", "fridge", "profile", "recipes", "week"]
        assert body["page"]["week"] == empty
        assert body["page"]["recipes"]["recipes"] == []
    (alone,) = await get_all(seeded, LONER_ID, path)
    assert alone.json()["page"] is None
