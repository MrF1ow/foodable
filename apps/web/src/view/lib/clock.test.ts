import { afterEach, describe, expect, test } from "bun:test";
import { now, PARITY_NOW_ENV } from "./clock.js";

const saved = process.env[PARITY_NOW_ENV];
afterEach(() => {
    if (saved === undefined) delete process.env[PARITY_NOW_ENV];
    else process.env[PARITY_NOW_ENV] = saved;
});

describe("the clock seam", () => {
    test("it hands out a new Date each read, so a caller may mutate it", () => {
        delete process.env[PARITY_NOW_ENV];
        expect(now()).not.toBe(now());
        process.env[PARITY_NOW_ENV] = "2026-11-30T09:00:00.000Z";
        const a = now();
        a.setUTCFullYear(1999);
        expect(now().toISOString()).toBe("2026-11-30T09:00:00.000Z");
    });
    test("the instant is read at each call, so a run can move it", () => {
        process.env[PARITY_NOW_ENV] = "2026-11-30T09:00:00.000Z";
        expect(now().toISOString()).toBe("2026-11-30T09:00:00.000Z");
        process.env[PARITY_NOW_ENV] = "2026-12-07T09:00:00.000Z";
        expect(now().toISOString()).toBe("2026-12-07T09:00:00.000Z");
    });

    test("a value that is not an instant fails loudly instead of freezing at NaN", () => {
        process.env[PARITY_NOW_ENV] = "next monday";
        expect(() => now()).toThrow(PARITY_NOW_ENV);
    });

    test("an empty value is the same as unset", () => {
        process.env[PARITY_NOW_ENV] = "";
        expect(Math.abs(now().getTime() - Date.now())).toBeLessThan(1000);
    });
});
