import { afterEach, describe, expect, test } from "bun:test";
import { now, nowMs, PARITY_NOW_ENV } from "./clock.js";

const saved = process.env[PARITY_NOW_ENV];
afterEach(() => {
    if (saved === undefined) delete process.env[PARITY_NOW_ENV];
    else process.env[PARITY_NOW_ENV] = saved;
});

describe("the clock seam", () => {
    test("with no parity env set it is the wall clock", () => {
        delete process.env[PARITY_NOW_ENV];
        const before = Date.now();
        const read = now().getTime();
        const readMs = nowMs();
        const after = Date.now();
        expect(read).toBeGreaterThanOrEqual(before);
        expect(read).toBeLessThanOrEqual(after);
        expect(readMs).toBeGreaterThanOrEqual(before);
        expect(readMs).toBeLessThanOrEqual(after);
    });

    test("it hands out a new Date each read, so a caller may mutate it", () => {
        delete process.env[PARITY_NOW_ENV];
        expect(now()).not.toBe(now());
        process.env[PARITY_NOW_ENV] = "2026-11-30T09:00:00.000Z";
        const a = now();
        a.setUTCFullYear(1999);
        expect(now().toISOString()).toBe("2026-11-30T09:00:00.000Z");
    });

    test("a parity instant freezes every read, however long the run goes on", () => {
        process.env[PARITY_NOW_ENV] = "2026-11-30T09:00:00.000Z";
        const first = now();
        // Busy-wait a few real milliseconds: a frozen clock must not move.
        const until = performance.now() + 5;
        while (performance.now() < until);
        expect(first.toISOString()).toBe("2026-11-30T09:00:00.000Z");
        expect(now().toISOString()).toBe("2026-11-30T09:00:00.000Z");
        expect(nowMs()).toBe(Date.parse("2026-11-30T09:00:00.000Z"));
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
