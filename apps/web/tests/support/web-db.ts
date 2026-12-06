// The web in front of the real api, on a describe's test database: what each
// of the web's database tests needs, in one place. Call `useRealApi(getCtx)`
// inside a `describeDb`: it starts the api once for the describe, stops it
// after, forgets the sessions before each test (the test empties the
// database), and gives the test a signed-in browser's cookie for anyone.
import { afterAll, beforeAll, beforeEach } from "bun:test";
import type { DbCtx } from "./db.js";
import { startRealApi, type RealApi } from "./real-api.js";

export type WebDb = {
    readonly api: RealApi;
    /** The `Cookie` a signed-in browser sends for `userId` (one session each). */
    cookieOf(userId: string): Promise<string>;
    /**
     * Call the api as `userId` and return its JSON body; throws with the
     * status and body when the answer is not a 2xx. For seeding through the
     * api the way the household's own writes would.
     */
    as(
        userId: string,
        method: string,
        path: string,
        body?: unknown,
    ): Promise<any>;
    /** Turn a household flag on or off as its owner (Settings › Flags). */
    flag(ownerId: string, name: string, on: boolean): Promise<void>;
    /** A share link minted through the api by `userId`, with its token. */
    shareLink(
        userId: string,
        kind: "recipe" | "grocery_list",
        recipeId: string | null,
    ): Promise<{ token: string; link: { id: string; [k: string]: unknown } }>;
    /** A recipe created through the api by `userId` (a draft unless `saved`). */
    recipe(
        userId: string,
        body: { name: string; yield_portions?: number; [k: string]: unknown },
        opts?: { saved?: boolean },
    ): Promise<{ id: string; [k: string]: unknown }>;
};

export function useRealApi(
    getCtx: () => DbCtx,
    opts: { env?: Record<string, string>; module?: string } = {},
): WebDb {
    let api: RealApi | undefined;
    const cookies = new Map<string, string>();
    beforeAll(async () => {
        api = await startRealApi({
            databaseUrl: getCtx().pg.url,
            // No web test may reach Open Food Facts.
            env: { FOODABLE_FLAGS: "off-lookups:off", ...opts.env },
            ...(opts.module ? { module: opts.module } : {}),
        });
    }, 120_000);
    afterAll(async () => {
        await api?.stop();
    });
    beforeEach(() => {
        cookies.clear();
    });
    return {
        get api(): RealApi {
            if (!api) throw new Error("the api has not started");
            return api;
        },
        async cookieOf(userId: string): Promise<string> {
            let cookie = cookies.get(userId);
            if (!cookie) {
                cookie = await this.api.signIn(userId);
                cookies.set(userId, cookie);
            }
            return cookie;
        },
        async as(userId, method, path, body) {
            const res = await this.api.call(
                await this.cookieOf(userId),
                method,
                path,
                body,
            );
            if (res.status < 200 || res.status >= 300) {
                throw new Error(
                    `${method} ${path} answered ${res.status}: ${JSON.stringify(res.json)}`,
                );
            }
            return res.json;
        },
        async flag(ownerId, name, on) {
            await this.as(ownerId, "PUT", `/api/v1/flags/${name}`, {
                value: on,
            });
        },
        async shareLink(userId, kind, recipeId) {
            const made = await this.as(
                userId,
                "POST",
                "/api/v1/recipes/share-links",
                {
                    kind,
                    recipe_id: recipeId,
                },
            );
            const token = String(made.url).split("/s/")[1]!;
            return { token, link: made.link };
        },
        async recipe(userId, body, opts = {}) {
            const recipe = await this.as(
                userId,
                "POST",
                "/api/v1/recipes/recipes",
                {
                    yield_portions: 1,
                    ...body,
                },
            );
            if (opts.saved) {
                await this.as(
                    userId,
                    "POST",
                    `/api/v1/recipes/recipes/${recipe.id}/save`,
                    {},
                );
            }
            return recipe;
        },
    };
}
