import { describe, expect, test } from "bun:test";
import { join } from "node:path";
import {
    API_DIR,
    findUv,
    migrateArgv,
    migrateEnv,
    resolveDirArg,
    runPythonMigrate,
} from "./python-migrate.js";

describe("migrateArgv", () => {
    test("runs the api's module through uv, locked, from apps/api", () => {
        expect(migrateArgv("/usr/bin/uv", ["--list"])).toEqual([
            "/usr/bin/uv",
            "run",
            "--frozen",
            "--directory",
            API_DIR,
            "python",
            "-m",
            "foodable_api.migrate",
            "--list",
        ]);
    });

    test("API_DIR is the api project of this checkout", async () => {
        expect(API_DIR.endsWith(join("apps", "api"))).toBe(true);
        expect(await Bun.file(join(API_DIR, "pyproject.toml")).exists()).toBe(
            true,
        );
    });
});

describe("resolveDirArg", () => {
    // uv runs the module from apps/api, so a relative --dir would mean a folder
    // there, not where the person typed it.
    test("makes --dir absolute against the caller's folder, in both forms", () => {
        expect(resolveDirArg(["--dir", "db/migrations"], "/repo")).toEqual([
            "--dir",
            "/repo/db/migrations",
        ]);
        expect(resolveDirArg(["--dir=../x"], "/repo/sub")).toEqual([
            "--dir=/repo/x",
        ]);
    });

    test("leaves an absolute --dir and every other argument alone", () => {
        expect(resolveDirArg(["--list", "--dir", "/abs/dir"], "/repo")).toEqual(
            ["--list", "--dir", "/abs/dir"],
        );
        expect(resolveDirArg([], "/repo")).toEqual([]);
    });
});

describe("migrateEnv", () => {
    test("points the runner at the given database, whatever the shell has", () => {
        const env = migrateEnv("postgres://u@h/db", {
            DATABASE_URL: "postgres://elsewhere/prod",
            PATH: "/bin",
        });
        expect(env.DATABASE_URL).toBe("postgres://u@h/db");
        expect(env.PATH).toBe("/bin");
    });

    test("never hands the runner the app role's URL", () => {
        const env = migrateEnv("postgres://u@h/db", {
            DATABASE_APP_URL: "postgres://foodable_app@h/db",
        });
        expect("DATABASE_APP_URL" in env).toBe(false);
    });

    test("passes only what uv and Python need, none of the .env secrets", () => {
        const env = migrateEnv("postgres://u@h/db", {
            PATH: "/bin",
            HOME: "/home/x",
            USER: "x",
            LANG: "en_US.UTF-8",
            LC_ALL: "C.UTF-8",
            TMPDIR: "/tmp",
            XDG_CACHE_HOME: "/cache",
            UV_CACHE_DIR: "/uv-cache",
            UV_PYTHON: "3.14",
            SSL_CERT_FILE: "/etc/ssl/cert.pem",
            SESSION_SECRET: "s".repeat(32),
            OAUTH_CLIENT_SECRET: "oauth",
            OFF_USER_AGENT: "Foodable (me@example.com)",
            DATABASE_APP_URL: "postgres://foodable_app@h/db",
            SUPABASE_SERVICE_ROLE_KEY: "key",
            RAILWAY_TOKEN: "token",
        });
        expect(env).toEqual({
            PATH: "/bin",
            HOME: "/home/x",
            USER: "x",
            LANG: "en_US.UTF-8",
            LC_ALL: "C.UTF-8",
            TMPDIR: "/tmp",
            XDG_CACHE_HOME: "/cache",
            UV_CACHE_DIR: "/uv-cache",
            UV_PYTHON: "3.14",
            SSL_CERT_FILE: "/etc/ssl/cert.pem",
            DATABASE_URL: "postgres://u@h/db",
        });
    });

    test("drops libpq's PG* variables, which would change how a throwaway database is reached", () => {
        const env = migrateEnv("postgres://u@h/db", {
            PATH: "/bin",
            PGSSLMODE: "require",
            PGOPTIONS: "-c search_path=x",
            PGPASSWORD: "secret",
            PGHOST: "prod.internal",
            PGSERVICEFILE: "/etc/pg_service.conf",
        });
        expect(Object.keys(env).filter((k) => k.startsWith("PG"))).toEqual([]);
        expect(Object.keys(env).sort()).toEqual(["DATABASE_URL", "PATH"]);
    });

    test("passes libpq's PG* variables through for the operator's own db:migrate", () => {
        const env = migrateEnv(
            "postgres://u@h/db",
            {
                PATH: "/bin",
                PGPASSWORD: "secret",
                PGSSLMODE: "require",
                HOME: "/h",
            },
            { libpqEnv: true },
        );
        expect(env).toEqual({
            PATH: "/bin",
            HOME: "/h",
            PGPASSWORD: "secret",
            PGSSLMODE: "require",
            DATABASE_URL: "postgres://u@h/db",
        });
    });
});

describe("findUv", () => {
    test("is a path to an executable, or null when uv is not installed", () => {
        const found = findUv();
        expect(found === null || found.endsWith("uv")).toBe(true);
    });
});

describe("runPythonMigrate", () => {
    test("needs a database URL", async () => {
        await expect(runPythonMigrate("", ["--list"])).rejects.toThrow(
            /DATABASE_URL/,
        );
    });
});
