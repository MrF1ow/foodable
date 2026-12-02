"""``core/tz`` reads the zones Bun's ``Intl`` reads, from the same tz release, checked
against Bun: every zone's wall clock at several instants, and which names it takes."""

import zoneinfo

import pytest
import tzdata

from foodable_api.core import tz
from tests.support.bun_eval import bun_eval

# 2026-11-30T14:00Z (where 15 zones disagreed when the api read the system's tz
# 2026e), a DST change in New York, mid-2026, the epoch, 1900, 2100, a far year, and
# a year 0 and a year past 9999 (the era year and the 400-year shift).
INSTANTS = [
    1_795_960_800_000,
    1_772_951_400_000,
    1_782_864_000_000,
    0,
    -2_208_988_800_000,
    4_102_444_800_000,
    1_711_846_800_000,
    -62_167_219_200_000,
    253_402_300_800_000,
]

WALL = """
const parts = (ms, zone) => {
    const p = new Intl.DateTimeFormat("en-US", {
        timeZone: zone, year: "numeric", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
    }).formatToParts(new Date(ms));
    const get = (t) => Number(p.find((x) => x.type === t).value);
    return ["year", "month", "day", "hour", "minute", "second"].map(get);
};
return input.zones.map((zone) => input.instants.map((ms) => parts(ms, zone)));
"""


def test_the_api_reads_the_tz_release_bun_s_icu_reads() -> None:
    assert tzdata.IANA_VERSION == tz.TZ_VERSION == "2026a"
    # The system's zone files are never read: only the package.
    assert zoneinfo.TZPATH == ()


def test_every_zone_s_wall_clock_is_bun_s_at_each_instant() -> None:
    zones = sorted(set(tz._zone_names().values()))  # pyright: ignore[reportPrivateUsage]
    got = bun_eval(WALL, {"zones": zones, "instants": INSTANTS})
    mine = [[list(tz.wall_fields(ms, zone)) for ms in INSTANTS] for zone in zones]
    wrong = [
        (zone, INSTANTS[i], m, g)
        for zone, mine_row, got_row in zip(zones, mine, got, strict=True)
        for i, (m, g) in enumerate(zip(mine_row, got_row, strict=True))
        if m != g
    ]
    assert len(zones) > 590
    assert wrong == []


def test_the_names_taken_are_intl_s() -> None:
    names = sorted(zoneinfo.available_timezones())
    odd = ["Factory", "factory", "america/new_york", "AMERICA/NEW_YORK", "UTC", "utc",
           "Etc/GMT+5", "US/Pacific-New", "Canada/East-Saskatchewan", "EST5EDT",
           "+05", "-05:30", "+0530", "+5", "+05:60", "+24:00", "+23:59", "\u221205:00",
           "Mars/Olympus", "", " UTC", "America/New_York ", "Z", "GMT0", "+00",
           "-00:00", "+05:30:00"]  # fmt: skip
    corpus = [*names, *odd]
    got = bun_eval(
        """return input.map((zone) => {
            try { new Intl.DateTimeFormat("en-US", { timeZone: zone }); return true; }
            catch { return false; }
        });""",
        corpus,
    )
    mine = [tz.validate_tz(zone) for zone in corpus]
    assert [(z, m) for z, m, g in zip(corpus, mine, got, strict=True) if m != g] == []
    assert not tz.validate_tz("Factory")


def test_a_nan_time_value_raises_what_intl_raises() -> None:
    with pytest.raises(
        tz.IntlRangeError, match=r"not finite in DateTimeFormat format\(\)"
    ):
        tz.local_date(float("nan"), "UTC")
