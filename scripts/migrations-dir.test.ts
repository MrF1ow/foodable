import { describe, expect, test } from "bun:test";
import { migrationsDir } from "./migrations-dir.ts";

describe("migrationsDir", () => {
    test("defaults to the checkout's own db/migrations", () => {
        expect(migrationsDir([], "/repo/")).toBe("/repo/db/migrations");
        expect(migrationsDir(["--data", "x.sql"], "/repo/")).toBe(
            "/repo/db/migrations",
        );
    });

    test("--migrations-dir names another directory, resolved to absolute", () => {
        expect(
            migrationsDir(
                ["--migrations-dir", "/head/db/migrations"],
                "/repo/",
            ),
        ).toBe("/head/db/migrations");
        expect(migrationsDir(["--migrations-dir", "rel/m"], "/repo/")).toBe(
            `${process.cwd()}/rel/m`,
        );
    });

    test("a flag with no value fails instead of falling back", () => {
        expect(() => migrationsDir(["--migrations-dir"], "/repo/")).toThrow(
            "--migrations-dir needs a value",
        );
        expect(() =>
            migrationsDir(["--migrations-dir", "--keep"], "/repo/"),
        ).toThrow("--migrations-dir needs a value");
    });
});
