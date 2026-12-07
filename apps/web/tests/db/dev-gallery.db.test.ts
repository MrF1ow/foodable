// The dev component gallery (`GET /dev/gallery-v2`) through the web in front
// of the real api: local development only, signed in.
import { afterEach, beforeEach, expect, test } from "bun:test";
import { describeDb, realApiAvailable } from "../support/db.js";
import { seedHousehold } from "../support/fixtures.js";
import { useRealApi } from "../support/web-db.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../src/index.js");

const galleryUrl = "http://x/dev/gallery-v2";

const savedNodeEnv = process.env.NODE_ENV;
const savedAppEnv = process.env.APP_ENV;
const savedIpSource = process.env.CLIENT_IP_SOURCE;

afterEach(() => {
    if (savedAppEnv === undefined) {
        delete process.env.APP_ENV;
    } else {
        process.env.APP_ENV = savedAppEnv;
    }
    if (savedIpSource === undefined) {
        delete process.env.CLIENT_IP_SOURCE;
    } else {
        process.env.CLIENT_IP_SOURCE = savedIpSource;
    }
    if (savedNodeEnv === undefined) {
        delete process.env.NODE_ENV;
    } else {
        process.env.NODE_ENV = savedNodeEnv;
    }
});

describeDb(realApiAvailable, "GET /dev/gallery-v2", (getCtx) => {
    const web = useRealApi(getCtx);
    let ALICE: string;
    const sessionCookie = (userId: string) => web.cookieOf(userId);

    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        ({ userId: ALICE } = await seedHousehold(sql));
    });

    test("returns 404 when APP_ENV is production", async () => {
        process.env.APP_ENV = "production";
        // Production refuses to answer without it (src/client-ip.ts); set as a
        // deploy sets it, so the 404 is the gallery's and not that refusal's.
        process.env.CLIENT_IP_SOURCE = "socket";
        const res = await app.request(galleryUrl, {
            headers: { cookie: await sessionCookie(ALICE) },
        });
        expect(res.status).toBe(404);
    });

    test("returns 404 when NODE_ENV is production without APP_ENV", async () => {
        process.env.NODE_ENV = "production";
        delete process.env.APP_ENV;
        const res = await app.request(galleryUrl, {
            headers: { cookie: await sessionCookie(ALICE) },
        });
        expect(res.status).toBe(404);
    });

    test("returns 200 with the components when local", async () => {
        delete process.env.APP_ENV;
        delete process.env.NODE_ENV;
        const res = await app.request(galleryUrl, {
            headers: { cookie: await sessionCookie(ALICE) },
        });
        expect(res.status).toBe(200);
        const html = await res.text();
        expect(html).toContain('class="fd-shell"');
        expect(html).toContain("fd-row fd-row--food fd-row--swipe");
        expect(html).toContain('class="fd-chip');
        expect(html).toContain('class="fd-stepper"');
        expect(html).toContain('class="fd-sheet');
        expect(html).toContain('class="fd-dot fd-dot--protein"');
        expect(html).toContain('class="fd-score');
        expect(html).toContain('class="fd-tiles"');
    });
});
