"""The profile service: the calendar helpers every nutrition write uses, and the
``profiles`` row read back across the two servers."""

from pathlib import Path

import pytest

from foodable_api.core.actor import UserActor
from foodable_api.domains.profile import service
from foodable_api.domains.water import service as water
from foodable_api.domains.weight import service as weight
from tests.core.conftest import (
    HOUSEHOLD_ID,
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
