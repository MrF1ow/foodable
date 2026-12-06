import { test, expect } from "bun:test";
import {
    isRestockTime,
    isRestockWeekday,
    parseHouseholdConfigPatch,
    parseHouseholdSettingsForm,
    RESTOCK_ENABLED_ERROR,
    RESTOCK_WEEKDAY_ERROR,
} from "./household.js";
test("plurals_same_food parses as boolean", () => {
    expect(parseHouseholdConfigPatch({ plurals_same_food: true })).toEqual({
        ok: true,
        value: { pluralsSameFood: true },
    });
    expect(parseHouseholdConfigPatch({ plurals_same_food: "yes" })).toEqual({
        ok: false,
        error: expect.stringContaining("singular and plural"),
    });
});
test("isRestockWeekday accepts 0–6 and rejects junk", () => {
    expect(isRestockWeekday(0)).toBe(true);
    expect(isRestockWeekday(6)).toBe(true);
    expect(isRestockWeekday(7)).toBe(false);
    expect(isRestockWeekday(-1)).toBe(false);
    expect(isRestockWeekday(1.5)).toBe(false);
    expect(isRestockWeekday(NaN)).toBe(false);
    expect(isRestockWeekday("3")).toBe(false);
});

test("isRestockTime accepts HH:MM and rejects junk", () => {
    expect(isRestockTime("00:00")).toBe(true);
    expect(isRestockTime("07:00")).toBe(true);
    expect(isRestockTime("23:59")).toBe(true);
    expect(isRestockTime("7:00")).toBe(false);
    expect(isRestockTime("24:00")).toBe(false);
    expect(isRestockTime("12:60")).toBe(false);
    expect(isRestockTime("07:00:00")).toBe(false);
    expect(isRestockTime("")).toBe(false);
});

test("parseHouseholdConfigPatch validates timezone weekday and time", () => {
    expect(parseHouseholdConfigPatch({ timezone: "Mars/Phobos" })).toEqual({
        ok: false,
        error: "Enter a valid IANA timezone.",
    });
    expect(parseHouseholdConfigPatch({ restock_weekday: 7 })).toEqual({
        ok: false,
        error: "Pick a day from Sunday to Saturday.",
    });
    expect(parseHouseholdConfigPatch({ restock_time: "24:00" })).toEqual({
        ok: false,
        error: "Enter a time as HH:MM, 24-hour.",
    });
});

test("parseRestockPatchFields rejects non-boolean enabled and non-numeric weekday", () => {
    expect(parseHouseholdConfigPatch({ restock_enabled: "yes" })).toEqual({
        ok: false,
        error: RESTOCK_ENABLED_ERROR,
    });
    expect(parseHouseholdConfigPatch({ restock_enabled: 1 })).toEqual({
        ok: false,
        error: RESTOCK_ENABLED_ERROR,
    });
    for (const weekday of ["", null, true, "3"] as const) {
        expect(parseHouseholdConfigPatch({ restock_weekday: weekday })).toEqual(
            { ok: false, error: RESTOCK_WEEKDAY_ERROR },
        );
    }
    expect(parseHouseholdConfigPatch({ restock_weekday: 1.5 })).toEqual({
        ok: false,
        error: RESTOCK_WEEKDAY_ERROR,
    });
});
test("parseHouseholdSettingsForm coerces on/off, the weekday, HH:MM and empties, and carries no recipe expiry field", () => {
    expect(
        parseHouseholdSettingsForm({
            restock_enabled: "on",
            restock_weekday: "2",
            restock_time: "08:30",
            timezone: "US/Pacific",
            unverified_recipe_expiry_days: "45",
        }),
    ).toEqual({
        restock_enabled: true,
        restock_weekday: 2,
        restock_time: "08:30",
        timezone: "US/Pacific",
    });
    expect(parseHouseholdSettingsForm({ restock_enabled: "off" })).toEqual({
        restock_enabled: false,
    });
    // Empty fields become null; a field the form did not carry is left out.
    expect(parseHouseholdSettingsForm({ timezone: " " })).toEqual({
        timezone: null,
    });
    expect(parseHouseholdSettingsForm({})).toEqual({});
    // Anything that does not coerce passes through so the patch parser names it.
    expect(
        parseHouseholdSettingsForm({
            restock_enabled: "maybe",
            restock_weekday: "monday",
        }),
    ).toEqual({ restock_enabled: "maybe", restock_weekday: "monday" });
});
