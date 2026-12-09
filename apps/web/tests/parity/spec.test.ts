import { describe, expect, test } from "bun:test";
import { addDays, localDate, pick, resolveSpec, seedId } from "./spec.js";

const INSTANT = "2026-11-30T14:00:00.000Z"; // Monday 09:00 in New York

describe("seedId", () => {
    test("is the id pg_temp.u() makes in seed.sql", () => {
        expect(seedId("user", 1)).toBe("00000000-0000-4000-8000-010000000001");
        expect(seedId("household", 1)).toBe(
            "00000000-0000-4000-8000-020000000001",
        );
        expect(seedId("food", 15)).toBe("00000000-0000-4000-8000-06000000000f");
        expect(seedId("import", 1)).toBe(
            "00000000-0000-4000-8000-1c0000000001",
        );
        expect(() => seedId("nope", 1)).toThrow("unknown seed kind");
    });
});

describe("dates", () => {
    test("the household's day, not UTC's", () => {
        // 02:00 UTC on the 1st is still the 30th in New York.
        expect(localDate(new Date("2026-12-01T02:00:00Z"))).toBe("2026-11-30");
        expect(localDate(new Date(INSTANT))).toBe("2026-11-30");
    });
    test("addDays crosses month and year ends", () => {
        expect(addDays("2026-11-30", 1)).toBe("2026-12-01");
        expect(addDays("2026-12-31", 1)).toBe("2027-01-01");
        expect(addDays("2026-03-01", -1)).toBe("2026-02-28");
    });
});

describe("resolveSpec", () => {
    test("resolves the four forms, anywhere in the arguments", () => {
        const saved = { meal: "m-1" };
        expect(
            resolveSpec(
                {
                    id: { $id: ["recipe", 3] },
                    day: { $date: 2 },
                    at: { $iso: -3600 },
                    again: { $ref: "meal" },
                    list: [{ $date: -1 }, "plain", 7, null, true],
                    nested: { deep: { $id: ["user", 2] } },
                },
                INSTANT,
                saved,
            ),
        ).toEqual({
            id: "00000000-0000-4000-8000-090000000003",
            day: "2026-12-02",
            at: "2026-11-30T13:00:00.000Z",
            again: "m-1",
            list: ["2026-11-29", "plain", 7, null, true],
            nested: { deep: "00000000-0000-4000-8000-010000000002" },
        });
    });

    test("a reference to a value no call saved is an error, not undefined", () => {
        expect(() => resolveSpec({ $ref: "nothing" }, INSTANT, {})).toThrow(
            'unsaved "nothing"',
        );
    });

    test("an object that merely has a $ key beside others is plain data", () => {
        expect(resolveSpec({ $date: 1, other: 2 }, INSTANT, {})).toEqual({
            $date: 1,
            other: 2,
        });
    });

    test("the same spec on another Monday gives the same relative values", () => {
        const spec = { day: { $date: 3 }, at: { $iso: 60 } };
        const a = resolveSpec(spec, "2026-11-30T14:00:00.000Z", {}) as {
            day: string;
        };
        const b = resolveSpec(spec, "2026-12-28T14:00:00.000Z", {}) as {
            day: string;
        };
        expect(a.day).toBe("2026-12-03");
        expect(b.day).toBe("2026-12-31");
    });
});

describe("pick", () => {
    test("walks dotted paths and array indexes", () => {
        expect(pick({ a: { b: [{ c: 5 }] } }, "a.b.0.c")).toBe(5);
        expect(pick({ a: null }, "a.b")).toBeUndefined();
        expect(pick(undefined, "a")).toBeUndefined();
    });
});
