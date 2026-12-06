import { describe, expect, test } from "bun:test";
import { isLocalDev } from "./flags.js";

// The dev-only routes (the component gallery) follow APP_ENV (I18): on for a
// local or test run, off in the deploy, whatever platform runs it.
describe("isLocalDev", () => {
    test("is on for a local or test run, and when nothing is set", () => {
        expect(isLocalDev({})).toBe(true);
        expect(isLocalDev({ APP_ENV: "local" })).toBe(true);
        expect(isLocalDev({ APP_ENV: " test " })).toBe(true);
        expect(isLocalDev({ APP_ENV: "" })).toBe(true);
    });

    test("is off in production, by APP_ENV or by NODE_ENV", () => {
        expect(isLocalDev({ APP_ENV: "production" })).toBe(false);
        expect(isLocalDev({ NODE_ENV: "production" })).toBe(false);
        expect(isLocalDev({ APP_ENV: "local", NODE_ENV: "production" })).toBe(
            false,
        );
    });

    test("an APP_ENV it does not know is not a local run", () => {
        expect(isLocalDev({ APP_ENV: "staging" })).toBe(false);
    });
});
