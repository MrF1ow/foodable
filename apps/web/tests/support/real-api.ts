// The real api on a test database, for the web's integration tests and scripts.
//
// `startRealApi` runs `python -m foodable_api.serve` (through uv, from
// apps/api) on a free port against the given Postgres, waits for `/healthz`,
// and points the web at it (`API_URL`, no fake). `signIn` gives a person a
// session the way a sign-in does (a `site_sessions` row) and returns the
// browser's `Cookie`. The process is stopped by PID, never by name.
import { createHash, randomBytes } from "node:crypto";
import { join } from "node:path";
import { SQL } from "bun";
import { setApiFetchForTests } from "../../src/web/api.js";
import { installFakeApi } from "../../src/test-support/fake-api.js";

const API_DIR = join(import.meta.dir, "..", "..", "..", "api");

export type RealApi = {
    url: string;
    /**
     * A live session for `userId`: the `Cookie` header a signed-in browser sends.
     * Given the `token` of an earlier session, it is made live again (after a
     * sign-out revoked it).
     */
    signIn(userId: string, token?: string): Promise<string>;
    /**
     * One call to the api as the person `cookie` signs in (a seed step, or
     * the agent's side of a test): the status and the parsed JSON body.
     */
    call(
        cookie: string,
        method: string,
        path: string,
        body?: unknown,
    ): Promise<{ status: number; json: any }>;
    /** The api's recent stdout and stderr (its log lines), oldest first. */
    output(): string;
    stop(): Promise<void>;
};

async function freePort(): Promise<number> {
    const server = Bun.serve({ port: 0, fetch: () => new Response() });
    const port = server.port;
    server.stop(true);
    if (port == null) throw new Error("no free port");
    return port;
}

export type StartRealApiOptions = {
    /** The owner connection (`DATABASE_URL`). */
    databaseUrl: string;
    /** The app role's connection (`DATABASE_APP_URL`); the owner's when omitted. */
    databaseAppUrl?: string;
    env?: Record<string, string>;
    /** Leave `API_URL` and the fake alone (a script that runs the web itself). */
    keepWebApi?: boolean;
    /**
     * The python module to run instead of `foodable_api.serve`, such as
     * `tests.support.serve_stub_fetch` (the api with a stub link fetcher).
     */
    module?: string;
};

/** Starts the api and points the web's client at it. */
export async function startRealApi(
    opts: StartRealApiOptions,
): Promise<RealApi> {
    const port = await freePort();
    const env: Record<string, string> = {
        PATH: process.env.PATH ?? "",
        HOME: process.env.HOME ?? "",
        DATABASE_URL: opts.databaseUrl,
        ...(opts.databaseAppUrl
            ? { DATABASE_APP_URL: opts.databaseAppUrl }
            : {}),
        PORT: String(port),
        APP_ENV: "test",
        SESSION_SECRET: "test-session-secret-0123456789abcdef",
        OAUTH_CLIENT_ID: "test-client",
        OAUTH_CLIENT_SECRET: "test-client-secret-thirty-two-chars-min",
        OFF_USER_AGENT: "Foodable tests (tests@example.invalid)",
        ...(process.env.UV_CACHE_DIR
            ? { UV_CACHE_DIR: process.env.UV_CACHE_DIR }
            : {}),
        ...opts.env,
    };
    const child = Bun.spawn(
        [
            "uv",
            "run",
            "--frozen",
            "--project",
            API_DIR,
            "python",
            "-m",
            opts.module ?? "foodable_api.serve",
        ],
        { cwd: API_DIR, env, stdout: "pipe", stderr: "pipe" },
    );
    const url = `http://127.0.0.1:${port}`;
    const output: string[] = [];
    // Both streams are read, so a chatty api never fills a pipe and stalls.
    for (const stream of [child.stdout, child.stderr]) {
        void (async () => {
            for await (const chunk of stream) {
                output.push(new TextDecoder().decode(chunk));
                if (output.length > 200) output.shift();
            }
        })();
    }
    const deadline = Date.now() + 60_000;
    for (;;) {
        if (child.exitCode !== null) {
            throw new Error(
                `the api exited (${child.exitCode}):\n${output.join("").slice(-4000)}`,
            );
        }
        try {
            const res = await fetch(`${url}/healthz`);
            if (res.ok) break;
        } catch {
            // not up yet
        }
        if (Date.now() > deadline) {
            child.kill();
            throw new Error(
                `the api did not answer /healthz:\n${output.join("").slice(-4000)}`,
            );
        }
        await Bun.sleep(150);
    }
    const previousUrl = process.env.API_URL;
    if (!opts.keepWebApi) {
        process.env.API_URL = url;
        setApiFetchForTests(null);
    }
    const sql = new SQL(opts.databaseUrl, { prepare: false, max: 1 });
    return {
        url,
        async signIn(userId: string, token?: string): Promise<string> {
            token ??= randomBytes(32).toString("base64url");
            const id = createHash("sha256").update(token).digest("hex");
            await sql`
                insert into public.site_sessions (id, user_id, last_seen_at, expires_at)
                values (${id}, ${userId}, now(), now() + interval '30 days')
                on conflict (id) do update set revoked_at = null,
                    last_seen_at = excluded.last_seen_at,
                    expires_at = excluded.expires_at
            `;
            return `nm_session=${token}`;
        },
        async call(cookie, method, path, body) {
            const res = await fetch(`${url}${path}`, {
                method,
                headers: {
                    cookie,
                    ...(body === undefined
                        ? {}
                        : { "content-type": "application/json" }),
                },
                body: body === undefined ? undefined : JSON.stringify(body),
            });
            const text = await res.text();
            let json: unknown = null;
            try {
                json = text ? JSON.parse(text) : null;
            } catch {
                json = text;
            }
            return { status: res.status, json };
        },
        output(): string {
            return output.join("");
        },
        async stop(): Promise<void> {
            await sql.close();
            child.kill();
            await child.exited;
            if (!opts.keepWebApi) {
                if (previousUrl === undefined) delete process.env.API_URL;
                else process.env.API_URL = previousUrl;
                installFakeApi();
            }
        },
    };
}
