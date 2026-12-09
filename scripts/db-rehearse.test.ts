import { describe, expect, test } from "bun:test";
import {
    APPLIED,
    APPLIED_COMMAND,
    APPLIED_SQL,
    DEFAULTS,
    DUMP,
    DUMP_COMMAND,
    expandHome,
    isInside,
    libpqEnv,
    localVersions,
    looksLikeDump,
    parseAppliedVersions,
    parseArgs,
    planRehearsal,
    sourceName,
    sourceSpawn,
    sshArgs,
} from "./db-rehearse.ts";

describe("parseArgs", () => {
    test("defaults to production's Postgres service", () => {
        expect(parseArgs([])).toEqual({
            ...DEFAULTS,
            list: false,
            fromUrl: null,
        });
    });

    test("reads every flag", () => {
        expect(
            parseArgs([
                "--list",
                "--key",
                "/k",
                "--project",
                "p",
                "--service",
                "s",
                "--environment",
                "e",
            ]),
        ).toEqual({
            project: "p",
            service: "s",
            environment: "e",
            key: "/k",
            list: true,
            fromUrl: null,
        });
    });

    test("rejects unknown flags and missing values", () => {
        expect(() => parseArgs(["--keep"])).toThrow("unknown argument");
        expect(() => parseArgs(["--pending-from", "20261108130000"])).toThrow(
            "unknown argument",
        );
        expect(() => parseArgs(["--key"])).toThrow("needs a value");
        expect(() => parseArgs(["--key", "--list"])).toThrow("needs a value");
    });
});

describe("--from-url", () => {
    const URL = "postgres://reader:pw@db.example:5432/foodable";

    test("reads the source from a URL instead of railway ssh", () => {
        expect(parseArgs(["--from-url", URL, "--list"])).toEqual({
            ...DEFAULTS,
            list: true,
            fromUrl: URL,
        });
        expect(parseArgs([`--from-url=${URL}`]).fromUrl).toBe(URL);
        // `-`: the URL comes on stdin, out of the argument list and the echo.
        expect(parseArgs(["--from-url", "-"]).fromUrl).toBe("-");
    });

    test("is not combined with the railway ssh flags, and never echoes the URL", () => {
        for (const flag of [
            "--key",
            "--project",
            "--service",
            "--environment",
        ]) {
            expect(() => parseArgs(["--from-url", URL, flag, "x"])).toThrow(
                "--from-url",
            );
            expect(() => parseArgs([flag, "x", "--from-url", URL])).toThrow(
                "--from-url",
            );
        }
        expect(() => parseArgs(["--from-url"])).toThrow("needs a value");
        let message = "";
        try {
            parseArgs(["--from-url", URL, "--key", "x"]);
        } catch (err) {
            message = (err as Error).message;
        }
        expect(message).not.toContain("pw");
    });

    test("runs the same read-only commands locally, with nothing else from the environment", () => {
        const base = {
            PATH: "/usr/bin",
            HOME: "/home/me",
            DATABASE_URL: "postgres://elsewhere/db",
            OAUTH_CLIENT_SECRET: "s3cret",
            PGPASSWORD: "other",
            PGHOST: "elsewhere",
        };
        const opts = parseArgs(["--from-url", URL]);
        expect(sourceSpawn(opts, APPLIED, "/h", base, "/pg/bin")).toEqual({
            argv: [
                "/pg/bin/psql",
                "-XAtq",
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                APPLIED_SQL,
            ],
            env: {
                PATH: "/pg/bin:/usr/bin",
                HOME: "/home/me",
                PGHOST: "db.example",
                PGPORT: "5432",
                PGUSER: "reader",
                PGPASSWORD: "pw",
                PGDATABASE: "foodable",
            },
        });
        expect(sourceSpawn(opts, DUMP, "/h", base, "/pg/bin").argv).toEqual([
            "/pg/bin/pg_dump",
            "--data-only",
            "--schema=public",
            "--no-owner",
            "--no-privileges",
        ]);
    });

    test("hands the connection over as libpq variables, so the password is in no argument list", () => {
        const secret = "pa:ss/w@rd";
        const url = `postgresql://reader:${encodeURIComponent(secret)}@db.example/food%20able?sslmode=require&sslrootcert=/etc/ca.pem`;
        const opts = parseArgs(["--from-url", url]);
        for (const command of [APPLIED, DUMP]) {
            const spawn = sourceSpawn(opts, command, "/h", {}, "/pg/bin");
            const argv = spawn.argv.join(" ");
            expect(argv).not.toContain(secret);
            expect(argv).not.toContain(encodeURIComponent(secret));
            expect(argv).not.toContain("db.example");
            expect(spawn.env).toMatchObject({
                PGHOST: "db.example",
                PGUSER: "reader",
                PGPASSWORD: secret,
                PGDATABASE: "food able",
                PGSSLMODE: "require",
                PGSSLROOTCERT: "/etc/ca.pem",
            });
            expect(spawn.env.PGPORT).toBeUndefined();
            expect(spawn.env.DATABASE_URL).toBeUndefined();
        }
    });

    test("libpqEnv reads an IPv6 host, and refuses what it cannot hand over", () => {
        expect(libpqEnv("postgres://u@[::1]:6543/db")).toEqual({
            PGHOST: "::1",
            PGPORT: "6543",
            PGUSER: "u",
            PGDATABASE: "db",
        });
        expect(() => libpqEnv("mysql://u:pw@h/db")).toThrow("postgres");
        // A query parameter it has no variable for is refused, never dropped
        // (and the message names the parameter, not the URL).
        let message = "";
        try {
            libpqEnv("postgres://u:pw@h/db?weird=1");
        } catch (err) {
            message = (err as Error).message;
        }
        expect(message).toContain("weird");
        expect(message).not.toContain("pw");
    });

    test("without it, the commands go through railway ssh as before", () => {
        const opts = parseArgs([]);
        const base = { PATH: "/usr/bin", HOME: "/home/me" };
        expect(sourceSpawn(opts, DUMP, "/h", base, "/pg/bin")).toEqual({
            argv: sshArgs(opts, DUMP_COMMAND, "/h"),
            env: base,
        });
    });
});

describe("sshArgs", () => {
    test("names project, service and environment, and expands ~", () => {
        expect(
            sshArgs(
                { ...DEFAULTS, list: false, fromUrl: null },
                DUMP_COMMAND,
                "/h",
            ),
        ).toEqual([
            "railway",
            "ssh",
            "-p",
            DEFAULTS.project,
            "-s",
            "Postgres",
            "-e",
            "production",
            "-i",
            "/h/.ssh/id_github_personal",
            "--",
            DUMP_COMMAND,
        ]);
    });

    test("expandHome leaves absolute and relative paths alone", () => {
        expect(expandHome("/a/b", "/h")).toBe("/a/b");
        expect(expandHome("a/~b", "/h")).toBe("a/~b");
        expect(expandHome("~", "/h")).toBe("/h");
    });

    test("remote commands only read", () => {
        expect(DUMP_COMMAND).toContain("--data-only --schema=public");
        expect(APPLIED_COMMAND).toMatch(/-c 'select version from /);
    });
});

describe("versions", () => {
    test("localVersions keeps migration files only, sorted", () => {
        expect(
            localVersions([
                "20261108130000_feature_flags.sql",
                "README.md",
                "20261004230000_a.sql",
                "2026_bad.sql",
            ]),
        ).toEqual(["20261004230000", "20261108130000"]);
    });

    test("parseAppliedVersions ignores blank lines and CLI noise", () => {
        expect(
            parseAppliedVersions(
                "\n20261108130000\nwarning: something\n20261108120000\n",
            ),
        ).toEqual(["20261108120000", "20261108130000"]);
    });
});

describe("planRehearsal", () => {
    const local = ["20260101000000", "20260102000000", "20260103000000"];

    test("up to date", () => {
        expect(planRehearsal(local, local)).toEqual({
            kind: "up-to-date",
            applied: 3,
        });
    });

    test("pending suffix starts at the first unapplied version", () => {
        expect(planRehearsal(local, local.slice(0, 1))).toEqual({
            kind: "pending",
            pendingFrom: "20260102000000",
            pending: ["20260102000000", "20260103000000"],
        });
    });

    test("an empty history rehearses everything", () => {
        expect(planRehearsal(local, [])).toMatchObject({
            pendingFrom: "20260101000000",
        });
    });

    test("a checkout behind production fails", () => {
        expect(() =>
            planRehearsal(local, [...local, "20260104000000"]),
        ).toThrow("rebase on origin/main");
    });

    test("a pending version older than an applied one fails", () => {
        expect(() =>
            planRehearsal(local, ["20260101000000", "20260103000000"]),
        ).toThrow("renumber");
    });

    test("names the database it read: production, or with --from-url the source", () => {
        expect(sourceName(parseArgs([]))).toBe("production");
        const fromUrl = parseArgs(["--from-url", "postgres://h/db"]);
        expect(sourceName(fromUrl)).toBe("the source");
        const ahead = [...local, "20260104000000"];
        expect(() => planRehearsal(local, ahead, "the source")).toThrow(
            "the source has applied 20260104000000",
        );
        expect(() => planRehearsal(local, ahead, "the source")).not.toThrow(
            "production",
        );
        expect(() =>
            planRehearsal(
                local,
                ["20260101000000", "20260103000000"],
                "the source",
            ),
        ).toThrow("which the source already has");
    });
});

describe("looksLikeDump", () => {
    const head = "--\n-- PostgreSQL database dump\n--\n\\restrict k\nCOPY x;\n";
    const tail =
        "--\n-- PostgreSQL database dump complete\n--\n\n\\unrestrict k\n";

    test("needs the opening and the closing marker", () => {
        expect(looksLikeDump(head + tail)).toBe(true);
        expect(looksLikeDump(head)).toBe(false);
        expect(looksLikeDump(tail)).toBe(false);
        expect(looksLikeDump("Error: ssh failed")).toBe(false);
    });
});

describe("isInside", () => {
    test("catches the repo and its subdirectories only", () => {
        expect(isInside("/repo", "/repo")).toBe(true);
        expect(isInside("/repo/tmp/x", "/repo/")).toBe(true);
        expect(isInside("/tmp/foodable-rehearse-1", "/repo")).toBe(false);
        expect(isInside("/repo-other", "/repo")).toBe(false);
    });
});

describe("--help", () => {
    test("prints the usage and exits 0, touching nothing", () => {
        for (const flag of ["--help", "-h"]) {
            const proc = Bun.spawnSync(
                [
                    process.execPath,
                    "--no-env-file",
                    "scripts/db-rehearse.ts",
                    flag,
                ],
                {
                    cwd: `${import.meta.dir}/..`,
                    env: { PATH: "/nonexistent" },
                    stdout: "pipe",
                    stderr: "pipe",
                },
            );
            expect([flag, proc.exitCode]).toEqual([flag, 0]);
            expect(proc.stdout.toString()).toContain(
                "usage: bun run db:rehearse",
            );
        }
    });
});
