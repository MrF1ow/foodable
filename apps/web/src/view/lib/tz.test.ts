import { test, expect, spyOn } from "bun:test";
import {
    validateTz,
    dateInTz,
    formatLocalDateTime,
    zonedDayStartUtc,
    zonedWallClockToUtc,
    shiftLocalDate,
    guessMealType,
    weekdayInTz,
} from "./tz.js";

test("dateInTz maps an instant to the local calendar day", () => {
    // 07:00Z = 23:00 the previous day in LA, same day in UTC/Tokyo.
    const inst = "2024-03-01T07:00:00Z";
    expect(dateInTz(inst, "America/Los_Angeles")).toBe("2024-02-29");
    expect(dateInTz(inst, "UTC")).toBe("2024-03-01");
    expect(dateInTz(inst, "Asia/Tokyo")).toBe("2024-03-01");
});

test("dateInTz reuses the formatter for the same zone", () => {
    const formatter = spyOn(Intl, "DateTimeFormat");
    try {
        expect(dateInTz("2024-03-01T07:00:00Z", "Pacific/Chatham")).toBe(
            "2024-03-01",
        );
        expect(dateInTz("2024-03-01T12:00:00Z", "Pacific/Chatham")).toBe(
            "2024-03-02",
        );
        expect(formatter).toHaveBeenCalledTimes(1);
    } finally {
        formatter.mockRestore();
    }
});

test("formatLocalDateTime renders wall-clock time, normalizing hour 24 to 00", () => {
    expect(
        formatLocalDateTime("2024-03-01T07:00:00Z", "America/Los_Angeles"),
    ).toBe("2024-02-29 23:00:00");
    // Exactly midnight LA (PST UTC-8).
    expect(
        formatLocalDateTime("2024-03-01T08:00:00Z", "America/Los_Angeles"),
    ).toBe("2024-03-01 00:00:00");
});

test("repeated formatting keeps zones and formatter options separate", () => {
    const instant = new Date("2024-03-01T07:00:00Z");
    const zone = "America/Los_Angeles";
    for (let i = 0; i < 2; i++) {
        expect(dateInTz(instant, zone)).toBe("2024-02-29");
        expect(weekdayInTz(instant, zone)).toBe("Thursday");
        expect(formatLocalDateTime(instant, zone)).toBe("2024-02-29 23:00:00");
        expect(weekdayInTz(instant, "UTC")).toBe("Friday");
    }
});

test("formatting still rejects empty and unknown time zones", () => {
    const instant = "2024-03-01T07:00:00Z";
    for (const zone of ["", "Mars/Phobos"]) {
        expect(validateTz(zone)).toBe(false);
        expect(() => dateInTz(instant, zone)).toThrow(RangeError);
        expect(() => weekdayInTz(instant, zone)).toThrow(RangeError);
        expect(() => formatLocalDateTime(instant, zone)).toThrow(RangeError);
    }
});
test("zonedDayStartUtc handles DST transitions and fractional offsets", () => {
    expect(
        zonedDayStartUtc("2024-03-01", "America/Los_Angeles").toISOString(),
    ).toBe("2024-03-01T08:00:00.000Z");
    // 2024-03-10 is the spring-forward day; midnight is still PST (UTC-8).
    expect(
        zonedDayStartUtc("2024-03-10", "America/Los_Angeles").toISOString(),
    ).toBe("2024-03-10T08:00:00.000Z");
    // The next day is PDT (UTC-7).
    expect(
        zonedDayStartUtc("2024-03-11", "America/Los_Angeles").toISOString(),
    ).toBe("2024-03-11T07:00:00.000Z");
    expect(zonedDayStartUtc("2024-03-01", "Asia/Kolkata").toISOString()).toBe(
        "2024-02-29T18:30:00.000Z",
    );
    expect(zonedDayStartUtc("2024-03-01", "Asia/Kathmandu").toISOString()).toBe(
        "2024-02-29T18:15:00.000Z",
    );
});

test("zonedDayStartUtc handles zones whose DST transition is at local midnight", () => {
    // Regression: a single offset probe (taken at midnight UTC) samples the
    // offset AFTER the transition while local midnight is still before it, so
    // the day window started up to an hour early and late-night meals were
    // counted in the wrong day.
    expect(
        zonedDayStartUtc("2025-10-05", "Australia/Lord_Howe").toISOString(),
    ).toBe("2025-10-04T13:30:00.000Z"); // 30-minute DST shift
    expect(zonedDayStartUtc("2025-04-12", "Asia/Gaza").toISOString()).toBe(
        "2025-04-11T22:00:00.000Z",
    );
    expect(zonedDayStartUtc("2020-12-20", "Pacific/Fiji").toISOString()).toBe(
        "2020-12-19T12:00:00.000Z",
    );
});

test("zonedWallClockToUtc flags nonexistent local times and jumps forward", () => {
    // These zones spring forward AT midnight, so 00:00 local never occurs;
    // the resolved instant is 01:00 local, matching what clocks actually do.
    const cairo = zonedWallClockToUtc(2023, 4, 28, 0, 0, 0, "Africa/Cairo");
    expect(cairo.gap).toBe(true);
    expect(cairo.instant.toISOString()).toBe("2023-04-27T22:00:00.000Z");

    const tehran = zonedWallClockToUtc(2022, 3, 22, 0, 0, 0, "Asia/Tehran");
    expect(tehran.gap).toBe(true);
    expect(tehran.instant.toISOString()).toBe("2022-03-21T20:30:00.000Z");

    // Naively iterating the offset probe instead of keeping both candidates
    // regresses this one to 2024-03-10T04:00Z (= 23:00 the previous day).
    const havana = zonedWallClockToUtc(2024, 3, 10, 0, 0, 0, "America/Havana");
    expect(havana.gap).toBe(true);
    expect(havana.instant.toISOString()).toBe("2024-03-10T05:00:00.000Z");

    // An ordinary existing wall time is neither a gap nor ambiguous.
    const plain = zonedWallClockToUtc(
        2024,
        3,
        1,
        9,
        30,
        0,
        "America/Los_Angeles",
    );
    expect(plain.gap).toBe(false);
    expect(plain.ambiguous).toBe(false);
    expect(plain.instant.toISOString()).toBe("2024-03-01T17:30:00.000Z");
});
test("shiftLocalDate does calendar arithmetic across month boundaries", () => {
    expect(shiftLocalDate("2024-02-28", 1)).toBe("2024-02-29"); // leap year
    expect(shiftLocalDate("2024-03-01", -1)).toBe("2024-02-29");
});
test("validateTz accepts IANA names and rejects junk", () => {
    expect(validateTz("America/Los_Angeles")).toBe(true);
    expect(validateTz("UTC")).toBe(true);
    expect(validateTz("Etc/GMT+5")).toBe(true);
    expect(validateTz("Mars/Phobos")).toBe(false);
    expect(validateTz("")).toBe(false);
});

test("guessMealType names the slot by the local hour, not the UTC one", () => {
    const at = (iso: string) => new Date(iso);
    expect(guessMealType("UTC", at("2026-11-12T08:00:00Z"))).toBe("breakfast");
    expect(guessMealType("UTC", at("2026-11-12T12:30:00Z"))).toBe("lunch");
    expect(guessMealType("UTC", at("2026-11-12T16:00:00Z"))).toBe("snack");
    expect(guessMealType("UTC", at("2026-11-12T19:00:00Z"))).toBe("dinner");
    // 02:00 UTC is 21:00 the day before in New York.
    expect(guessMealType("America/New_York", at("2026-11-12T02:00:00Z"))).toBe(
        "dinner",
    );
    // 18:00 UTC is 07:00 the next morning in Auckland.
    expect(guessMealType("Pacific/Auckland", at("2026-11-12T18:00:00Z"))).toBe(
        "breakfast",
    );
});
