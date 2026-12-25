"""The profile service: the calendar helpers every nutrition write uses, and the
``profiles`` row read back across the two servers."""

from pathlib import Path

import pytest

from foodable_api.core.actor import Actor, HouseholdActor, SystemActor, UserActor
from foodable_api.core.db import run
from foodable_api.core.errors import ApiError, Code
from foodable_api.domains.profile import service
from foodable_api.domains.water import service as water
from foodable_api.domains.weight import service as weight
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    seed_household,
)
from tests.support.ts_server import run_ts, user_actor

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
PATH = "/api/v1/profile/profiles/me"


@pytest.fixture
def seeded(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    return real_db


# ---- the calendar, against domain/tz.ts


def test_days_and_windows_read_as_the_typescript_server_reads_them(
    tmp_path: Path,
) -> None:
    cases = [
        ["2026-03-08", "America/New_York"],
        ["2026-11-01", "America/New_York"],
        ["2026-03-29", "Europe/Berlin"],
        ["2026-11-30", "Pacific/Kiritimati"],
        ["2026-11-30", "UTC"],
    ]
    got = run_ts(
        "postgres://unused",
        "postgres://unused",
        tmp_path,
        """
const tz = await import(src + "/domain/tz.ts");
return input.cases.map(([date, zone]) => [
    tz.zonedDayStartUtc(date, zone).toISOString(),
    tz.zonedNextDayStartUtc(date, zone).toISOString(),
]);
""",
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        cases=cases,
    )
    mine = [
        [
            service.js_iso(service.zoned_day_start_utc(date, zone)),
            service.js_iso(service.zoned_next_day_start_utc(date, zone)),
        ]
        for date, zone in cases
    ]
    assert mine == got


def test_a_zone_is_found_in_any_letter_case_and_a_made_up_one_is_not() -> None:
    assert service.validate_tz("europe/berlin")
    assert service.validate_tz("Europe/Berlin")
    assert not service.validate_tz("Mars/Olympus_Mons")


# Offset zones Intl accepts (``±HH``, ``±HHMM``, ``±HH:MM``, up to 23:59), and
# spellings it refuses; asked of TypeScript, never assumed.
OFFSET_ZONES = ["+05:00", "-0330", "+05", "-00:00", "+23:59", "-23:59", "+14:00"]
NOT_ZONES = ["+5", "+5:00", "+24:00", "+05:60", "+05:00:00", "05:00", "UTC+5", "Z"]


def test_offset_zones_are_accepted_and_read_as_the_typescript_server_reads_them(
    tmp_path: Path,
) -> None:
    at = "2026-11-30T23:59:30.500Z"
    got = run_ts(
        "postgres://unused",
        "postgres://unused",
        tmp_path,
        """
const tz = await import(src + "/domain/tz.ts");
const at = new Date(input.at);
return {
    valid: input.all.map((zone) => tz.validateTz(zone)),
    read: input.zones.map((zone) => [
        tz.dateInTz(at, zone),
        tz.formatLocalDateTime(at, zone),
        tz.weekdayInTz(at, zone),
        tz.zonedDayStartUtc("2026-11-30", zone).toISOString(),
        tz.zonedNextDayStartUtc("2026-11-30", zone).toISOString(),
        tz.zonedWallClockToUtc(2026, 11, 30, 8, 15, 0, zone).instant.toISOString(),
    ]),
};
""",
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        at=at,
        all=OFFSET_ZONES + NOT_ZONES,
        zones=OFFSET_ZONES,
    )
    instant = service.parse_instant(at.replace("Z", "+00:00"))
    assert [service.validate_tz(z) for z in OFFSET_ZONES + NOT_ZONES] == got["valid"]
    assert got["valid"] == [True] * len(OFFSET_ZONES) + [False] * len(NOT_ZONES)
    mine = [
        [
            service.date_in_tz(instant, zone),
            service.format_local_date_time(instant, zone),
            service.weekday_in_tz(instant, zone),
            service.js_iso(service.zoned_day_start_utc("2026-11-30", zone)),
            service.js_iso(service.zoned_next_day_start_utc("2026-11-30", zone)),
            service.js_iso(
                service.zoned_wall_clock_to_utc(2026, 11, 30, 8, 15, 0, zone).instant
            ),
        ]
        for zone in OFFSET_ZONES
    ]
    assert mine == got["read"]


# ---- across the two servers


async def test_settings_the_api_saves_read_back_through_the_typescript_adapter(
    seeded: RealDb, tmp_path: Path
) -> None:
    await service.update_settings(
        OWNER,
        OWNER_ID,
        {
            "timezone": "America/Chicago",
            "preferred_weight_unit": "lb",
            "alcohol_tracking_enabled": True,
            "preferred_drink_unit": "uk",
            "hidden_nutrients": ["caffeine"],
        },
    )
    got = run_ts(
        seeded.owner_url,
        seeded.app_url,
        tmp_path,
        """
const p = await import(src + "/db/profiles.ts");
return {
    timezone: await p.getUserTimezone(input.userId),
    unit: await p.getPreferredWeightUnit(input.userId),
    widgets: await p.getWidgetsEnabled(input.userId),
    alcohol: await p.getAlcoholTrackingEnabled(input.userId),
    drink: await p.getPreferredDrinkUnit(input.userId),
    hidden: await p.getHiddenNutrients(input.userId),
};
""",
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        userId=OWNER_ID,
    )
    assert got == {
        "timezone": "America/Chicago",
        "unit": "lb",
        "widgets": True,
        "alcohol": True,
        "drink": "uk",
        "hidden": ["caffeine"],
    }


async def test_settings_the_typescript_server_saves_read_back_through_the_api(
    seeded: RealDb, tmp_path: Path
) -> None:
    run_ts(
        seeded.owner_url,
        seeded.app_url,
        tmp_path,
        """
const p = await import(src + "/db/profiles.ts");
await p.upsertProfile(input.userId, {
    timezone: "Asia/Tokyo", preferred_weight_unit: "kg", widgets_enabled: false, theme: "dark",
});
""",
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        userId=OWNER_ID,
    )
    read = service.profile_out(OWNER_ID, await service.get_profile(OWNER, OWNER_ID))
    assert read == {
        "user_id": OWNER_ID,
        "timezone": "Asia/Tokyo",
        "preferred_weight_unit": "kg",
        "widgets_enabled": False,
        "alcohol_tracking_enabled": False,
        "preferred_drink_unit": None,
        "hidden_nutrients": [],
        "theme": "dark",
        "show_ai": False,
    }
    assert await service.user_timezone(OWNER, OWNER_ID) == "Asia/Tokyo"


async def test_an_offset_zone_the_typescript_server_saved_reads_back_through_the_api(
    seeded: RealDb, tmp_path: Path
) -> None:
    """``set_timezone {timezone: "-0330"}`` on the Bun app stores the text as given;
    every api reader of the zone answers instead of raising."""
    told = run_ts(
        seeded.owner_url,
        seeded.app_url,
        tmp_path,
        """
const tz = await import(src + "/domain/tz.ts");
const p = await import(src + "/db/profiles.ts");
if (!tz.validateTz(input.zone)) throw new Error("Intl refused " + input.zone);
await p.upsertProfile(input.userId, { timezone: input.zone });
return { stored: await p.getUserTimezone(input.userId), today: tz.todayInTz(input.zone) };
""",
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        userId=OWNER_ID,
        zone="-0330",
    )
    assert told["stored"] == "-0330"
    profile = await service.get_profile(OWNER, OWNER_ID)
    assert service.timezone_of(profile) == "-0330"
    assert "(-0330). UTC now:" in service.current_time_text(profile)
    assert "-0330" in service.profile_text(profile)
    assert service.today_in_tz("-0330") == told["today"]
    assert await water.water_text(OWNER, OWNER_ID, None, None, None) == (
        "No water logged today."
    )
    assert "No weight" in await weight.weight_text(OWNER, OWNER_ID, None, None, None)


# ---- a meal may be logged on any day up to a year ahead (pre-logging)

_NOW_MS = int(service.to_ms(service.parse_instant("2026-12-12T15:00:00Z")))
_NEW_YORK = "America/New_York"


def _written(raw: str, *, allow_future: bool = False, tz: str = _NEW_YORK) -> str:
    return service.js_iso(
        service.resolve_write_logged_at(
            raw, tz, _NOW_MS, allow_future=allow_future
        ).instant
    )


def _refusal(raw: str, *, allow_future: bool = False, tz: str = _NEW_YORK) -> str:
    with pytest.raises(service.LoggedAtError) as caught:
        service.resolve_write_logged_at(raw, tz, _NOW_MS, allow_future=allow_future)
    return str(caught.value.detail)


def test_a_meal_write_takes_any_past_day_and_any_day_up_to_a_year_ahead() -> None:
    """With allow_future, a bare date is noon local on any past day and on
    any future day through the person's today plus 365."""
    assert _written("2020-02-29", allow_future=True) == "2020-02-29T17:00:00.000Z"
    assert _written("2026-12-15", allow_future=True) == "2026-12-15T17:00:00.000Z"
    assert _written("2027-12-12", allow_future=True) == "2027-12-12T17:00:00.000Z"
    # A clock time on a future day keeps its local wall time.
    assert _written("2027-06-01T08:30", allow_future=True) == "2027-06-01T12:30:00.000Z"


def test_water_and_weight_writes_still_refuse_tomorrow() -> None:
    """Without allow_future (water, weight) tomorrow is refused as before."""
    assert _refusal("2026-12-13").startswith("logged_at is in the future (2026-12-13)")
    assert _refusal("2026-12-13T09:00").startswith("logged_at is in the future")
    assert _written("2026-12-12") == "2026-12-12T17:00:00.000Z"


def test_a_day_more_than_a_year_ahead_is_refused_naming_logged_at() -> None:
    """Today + 365 is the last day; the day after names the field."""
    assert _refusal("2027-12-13", allow_future=True).startswith(
        "logged_at is more than a year ahead (2027-12-13)"
    )
    assert _refusal("2027-12-13T00:30", allow_future=True).startswith(
        "logged_at is more than a year ahead"
    )
    # The limit is the person's today, not UTC's: 02:00Z on Dec 13 is still Dec 12
    # in New York, so the last allowed day is one day behind a UTC reader's.
    assert _written("2027-12-12T23:59", allow_future=True) == "2027-12-13T04:59:00.000Z"


@pytest.mark.parametrize(
    ("raw", "allowed", "refused"),
    [
        ("", None, "logged_at is invalid"),
        ("2026-1-5", None, "logged_at is invalid"),
        ("2026-02-30", None, "logged_at is invalid"),
        ("0002-11-04", None, "logged_at is invalid"),
        ("1970-01-01", "1970-01-01T17:00:00.000Z", None),
        ("9999-12-31", None, "logged_at is more than a year ahead (9999-12-31)"),
        ("2026-12-31T23:59:60Z", None, "logged_at is invalid"),
        ("2026-03-08T02:30:00-08:00", "2026-03-08T10:30:00.000Z", None),
    ],
)
def test_every_awkward_date_is_placed_or_refused_the_same_way_for_meals(
    raw: str, allowed: str | None, refused: str | None
) -> None:
    """The printed awkward dates, read through the one resolver."""
    if allowed is not None:
        assert _written(raw, allow_future=True) == allowed
    else:
        assert refused is not None
        assert _refusal(raw, allow_future=True).startswith(refused)


def test_a_clock_time_a_daylight_saving_change_skips_moves_forward() -> None:
    """02:30 does not exist on 2027-03-14 in New York, so it lands
    on 03:30 (EDT, 07:30Z); the ambiguous 01:30 on 2027-11-07 takes the first."""
    assert _written("2027-03-14T02:30", allow_future=True) == "2027-03-14T07:30:00.000Z"
    assert _written("2027-11-07T01:30", allow_future=True) == "2027-11-07T05:30:00.000Z"


# ---- Show AI is written only by its own person

AWKWARD_IDS = [
    "",
    "0",
    "-1",
    "not-a-uuid",
    "00000000-0000-0000-0000-000000000000",
    "3F2504E0-4F89-11D3-9A0C-0305E82C3301",
    "id with space",
    "../x",
    "a" * 200,
]


def _actors() -> list[tuple[str, Actor, str, bool]]:
    """(who, the actor, whose profile, written)."""
    return [
        ("the person for themselves", OWNER, OWNER_ID, True),
        ("a person with no household for themselves", UserActor(LONER_ID, None), LONER_ID, True),
        ("the owner for a member", OWNER, MEMBER_ID, False),
        ("an admin for the owner", UserActor(ADMIN_ID, HOUSEHOLD_ID), OWNER_ID, False),
        ("an admin for a member", UserActor(ADMIN_ID, HOUSEHOLD_ID), MEMBER_ID, False),
        ("a member for the owner", UserActor(MEMBER_ID, HOUSEHOLD_ID), OWNER_ID, False),
        ("the household's token for a member", HouseholdActor(HOUSEHOLD_ID), MEMBER_ID, False),
        ("the household's token for the owner", HouseholdActor(HOUSEHOLD_ID), OWNER_ID, False),
        ("background work for the owner", SystemActor(), OWNER_ID, False),
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("actor", "whose", "written"),
    [pytest.param(a, w, ok, id=who) for who, a, w, ok in _actors()],
)
async def test_show_ai_is_written_only_by_the_signed_in_person_for_their_own_profile(
    seeded: RealDb, actor: Actor, whose: str, written: bool
) -> None:
    if written:
        saved = await service.update_settings(actor, whose, {"show_ai": True})
        assert saved["show_ai"] is True
        assert seeded.scalar(
            "select show_ai from public.profiles where user_id = %s", (whose,)
        )
        return
    with pytest.raises(ApiError) as refused:
        await service.update_settings(actor, whose, {"show_ai": True})
    assert refused.value.code == Code.forbidden
    assert seeded.scalar("select count(*) from public.profiles") == 0


@pytest.mark.parametrize("whose", AWKWARD_IDS)
async def test_show_ai_for_an_id_that_is_not_the_signed_in_person_is_refused_whatever_it_looks_like(
    seeded: RealDb, whose: str
) -> None:
    with pytest.raises(ApiError) as refused:
        await service.update_settings(OWNER, whose, {"show_ai": True})
    assert refused.value.code == Code.forbidden
    assert seeded.scalar("select count(*) from public.profiles") == 0


async def test_the_household_s_token_still_writes_the_other_settings_of_a_member(
    seeded: RealDb,
) -> None:
    saved = await service.update_profile(
        HouseholdActor(HOUSEHOLD_ID), MEMBER_ID, {"timezone": "Europe/Berlin"}
    )
    assert saved["timezone"] == "Europe/Berlin"
    assert saved["show_ai"] is False


@pytest.mark.parametrize("whose", AWKWARD_IDS)
async def test_a_viewer_whose_id_names_no_profile_shows_no_ai(
    seeded: RealDb, whose: str
) -> None:
    async with run(OWNER) as tx:
        assert await service.shows_ai(tx, whose) is False


async def test_the_household_s_token_and_a_person_with_no_row_show_no_ai_and_a_person_who_asked_does(
    seeded: RealDb,
) -> None:
    seeded.execute(
        "insert into public.profiles (user_id, show_ai) values (%s, true)",
        (OWNER_ID,),
    )
    async with run(OWNER) as tx:
        assert await service.shows_ai(tx, OWNER_ID) is True
        assert await service.shows_ai(tx, OWNER_ID.upper()) is True
        assert await service.shows_ai(tx, MEMBER_ID) is False
        assert await service.shows_ai(tx, None) is False
