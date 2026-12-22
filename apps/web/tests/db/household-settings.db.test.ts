// Settings › Household's own sub-pages through the web in front of the real
// api, on a test database: the retired preferences page, the time zone and
// location forms, a person's allergens and dislikes by role, the owner-only
// invites, the recipe link readers and their refusals, the dismissed-notices
// redirect, and the Add a member sheet against bodies the form never sends.
import { beforeEach, describe, expect, test } from "bun:test";
import { describeDb, realApiAvailable } from "../support/db.js";
import { seedHousehold, seedMember } from "../support/fixtures.js";
import { useRealApi } from "../support/web-db.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../src/index.js");

const FORM = "application/x-www-form-urlencoded";
const OUTSIDER = "99999999-9999-4999-8999-999999999999";

describeDb(realApiAvailable, "Settings › Household sub-pages", (getCtx) => {
    const web = useRealApi(getCtx);
    let ALICE: string;
    let ADMIN: string;
    let BOB: string;
    let householdId: string;

    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        ({ userId: ALICE, householdId } = await seedHousehold(sql));
        ADMIN = await seedMember(sql, householdId, {
            role: "admin",
            displayName: "Admin",
        });
        BOB = await seedMember(sql, householdId, { displayName: "Bob" });
    });

    async function post(path: string, as: string, body = "") {
        return app.request(`http://x${path}`, {
            method: "POST",
            headers: { cookie: await web.cookieOf(as), "content-type": FORM },
            body,
        });
    }
    async function get(path: string, as: string) {
        return app.request(`http://x${path}`, {
            headers: { cookie: await web.cookieOf(as) },
        });
    }
    async function settings(): Promise<any> {
        return web.as(ALICE, "GET", "/api/v1/household/settings");
    }
    async function memberCount(): Promise<number> {
        const [row] = await getCtx().sql`
            select count(*)::int as n from public.household_members
            where household_id = ${householdId}
        `;
        return Number(row.n);
    }
    async function refusal(host: string, status = 403, agoSeconds = 0) {
        await getCtx().sql`
            insert into public.fetch_host_refusals
                (household_id, host, status, refused_at, expires_at)
            values (${householdId}, ${host}, ${status},
                now() - make_interval(secs => ${agoSeconds}),
                now() + interval '1 day')
        `;
    }
    async function refusedHosts(): Promise<string[]> {
        const rows: { host: string }[] = await getCtx().sql`
            select host from public.fetch_host_refusals
            where household_id = ${householdId} order by host
        `;
        return rows.map((r) => r.host);
    }

    describe("the retired preferences page", () => {
        test("GET /settings/household-settings lands on the Household page", async () => {
            const r = await get("/settings/household-settings", ALICE);
            expect(r.status).toBe(301);
            expect(r.headers.get("location")).toBe("/settings/household");
        });

        test("POST /settings/household-settings is gone and writes nothing", async () => {
            const before = await settings();
            const r = await post(
                "/settings/household-settings",
                ALICE,
                "timezone=&restock_enabled=true&restock_weekday=3&restock_time=18:00",
            );
            expect(r.status).toBe(404);
            expect(await settings()).toEqual(before);
        });
    });

    describe("time zone", () => {
        test("an owner saves an alias such as US/Pacific, an admin an IANA name, a member gets 403", async () => {
            const alias = await post(
                "/settings/household/timezone",
                ALICE,
                "timezone=US%2FPacific",
            );
            expect(alias.status).toBe(303);
            expect((await settings()).timezone).toBe("US/Pacific");
            const admin = await post(
                "/settings/household/timezone",
                ADMIN,
                "timezone=Europe%2FKyiv",
            );
            expect(admin.status).toBe(303);
            expect((await settings()).timezone).toBe("Europe/Kyiv");
            const member = await post(
                "/settings/household/timezone",
                BOB,
                "timezone=UTC",
            );
            expect(member.status).toBe(403);
            expect((await settings()).timezone).toBe("Europe/Kyiv");
        });

        test("an empty value clears it; an unknown zone re-renders the Time zone page with the reason", async () => {
            await post(
                "/settings/household/timezone",
                ALICE,
                "timezone=America%2FDenver",
            );
            const cleared = await post(
                "/settings/household/timezone",
                ALICE,
                "timezone=",
            );
            expect(cleared.status).toBe(303);
            expect((await settings()).timezone).toBeNull();
            await post(
                "/settings/household/timezone",
                ALICE,
                "timezone=America%2FDenver",
            );
            const bad = await post(
                "/settings/household/timezone",
                ALICE,
                "timezone=Not%2FAZone",
            );
            expect(bad.status).toBe(400);
            const html = await bad.text();
            expect(html).toContain("Enter a valid IANA timezone.");
            expect(html).toContain("fd-settings-tz-form");
            expect((await settings()).timezone).toBe("America/Denver");
        });

        test("the page lists zones with the household's checked, search narrows, and it is for managers only", async () => {
            await post(
                "/settings/household/timezone",
                ALICE,
                "timezone=America%2FDenver",
            );
            const owner = await get("/settings/household/timezone", ALICE);
            expect(owner.status).toBe(200);
            const html = await owner.text();
            expect(html).toContain('data-fd-settings-page="household"');
            expect(html).toContain(
                'aria-label="Back" href="/settings/household"',
            );
            expect(html).toContain('action="/settings/household/timezone"');
            expect(html).toMatch(/Use the owner(&#39;|'|&apos;)s time zone/);
            expect(html).toMatch(
                /name="timezone" value="America\/Denver"[^>]*checked/,
            );
            expect(html).not.toContain('name="group"');
            // macOS's ICU still spells Kyiv as Kiev, so the renamed zone is only
            // searched for off darwin.
            const [query, zone] =
                process.platform === "darwin"
                    ? ["paris", "Europe/Paris"]
                    : ["kyiv", "Europe/Kyiv"];
            const found = await (
                await get(`/settings/household/timezone?q=${query}`, ADMIN)
            ).text();
            expect(found).toContain(`value="${zone}"`);
            expect(found).not.toContain('value="America/Denver"');
            expect(found).not.toContain("Use the owner");
            const member = await get("/settings/household/timezone", BOB);
            expect(member.status).toBe(403);
        });
    });

    describe("location", () => {
        test("303 for an owner and an admin, 403 for a member", async () => {
            for (const who of [ALICE, ADMIN]) {
                const r = await post(
                    "/settings/household/location",
                    who,
                    "location=Denver%2C+CO",
                );
                expect(r.status).toBe(303);
                expect(r.headers.get("location")).toBe("/settings/household");
            }
            expect((await settings()).location).toBe("Denver, CO");
            const refused = await post(
                "/settings/household/location",
                BOB,
                "location=Nope",
            );
            expect(refused.status).toBe(403);
            expect((await settings()).location).toBe("Denver, CO");
        });

        test("the recipe expiry route is gone: nothing answers it and nothing is saved", async () => {
            const before = await settings();
            for (const who of [ALICE, ADMIN, BOB]) {
                const r = await post(
                    "/settings/household/recipe-settings",
                    who,
                    "unverified_recipe_expiry_days=45",
                );
                expect(r.status).toBe(404);
            }
            expect(await settings()).toEqual(before);
        });
    });

    describe("a person's allergens, dislikes and rules", () => {
        test("a member adds only their own; an admin and the owner add anyone's", async () => {
            const { sql } = getCtx();
            const refused = [
                ["allergens", "allergen=peanut"],
                ["dislikes", "display_name=Olives"],
                ["rules", "body=No%20pork"],
            ] as const;
            for (const [kind, body] of refused) {
                const r = await post(
                    `/settings/household/members/${ALICE}/${kind}`,
                    BOB,
                    body,
                );
                expect([kind, r.status]).toEqual([kind, 400]);
                expect(await r.text()).toContain(
                    "You can only edit your own rules.",
                );
            }
            const allergensOf = async (user: string) =>
                (
                    await sql`
                        select allergen from public.member_allergens
                        where user_id = ${user}
                    `
                ).map((r: { allergen: string }) => r.allergen);
            expect(await allergensOf(ALICE)).toEqual([]);

            const own = await post(
                `/settings/household/members/${BOB}/allergens`,
                BOB,
                "allergen=peanut",
            );
            expect(own.status).toBe(303);
            expect(await allergensOf(BOB)).toHaveLength(1);

            for (const who of [ADMIN, ALICE]) {
                const r = await post(
                    `/settings/household/members/${BOB}/dislikes`,
                    who,
                    `display_name=Olives${who === ADMIN ? "A" : "O"}`,
                );
                expect(r.status).toBe(303);
            }
            const dislikes = await sql`
                select display_name from public.member_dislikes
                where user_id = ${BOB} order by display_name
            `;
            expect(
                dislikes.map((r: { display_name: string }) => r.display_name),
            ).toEqual(["OlivesA", "OlivesO"]);
        });
    });

    describe("invites", () => {
        test("the invites page and its forms are the owner's: 403 for a member and an admin", async () => {
            expect(
                (await get("/settings/household/invites", ALICE)).status,
            ).toBe(200);
            for (const who of [BOB, ADMIN]) {
                expect(
                    (await get("/settings/household/invites", who)).status,
                ).toBe(403);
                expect(
                    (await post("/settings/household/invites", who)).status,
                ).toBe(403);
                expect(
                    (
                        await post(
                            "/settings/household/invites/revoke",
                            who,
                            "id=00000000-0000-4000-8000-000000000000",
                        )
                    ).status,
                ).toBe(403);
            }
            const [row] = await getCtx().sql`
                select count(*)::int as n from public.household_invites
            `;
            expect(Number(row.n)).toBe(0);
        });

        test("signed out, an invites form answers like the other owner-only forms", async () => {
            const signedOut = (path: string) =>
                app.request(`http://x${path}`, {
                    method: "POST",
                    headers: { "content-type": FORM },
                    body: "",
                });
            const invites = await signedOut("/settings/household/invites");
            const makeOwner = await signedOut(
                `/settings/household/members/${BOB}/make-owner`,
            );
            expect(invites.status).toBe(makeOwner.status);
            expect(invites.headers.get("location")).toBe(
                makeOwner.headers.get("location"),
            );
        });
    });

    describe("recipe link readers", () => {
        test("the owner turns a reader on with confirm: 303 to the readers page; an admin and a member get 403", async () => {
            const owner = await post(
                "/settings/household/social-readers",
                ALICE,
                "reader=facebook&enabled=1&confirm=1",
            );
            expect(owner.status).toBe(303);
            expect(owner.headers.get("location")).toBe(
                "/settings/household/readers",
            );
            for (const who of [BOB, ADMIN]) {
                const r = await post(
                    "/settings/household/social-readers",
                    who,
                    "reader=tiktok&enabled=1&confirm=1",
                );
                expect(r.status).toBe(403);
            }
            const readers = (await settings()).preferences.social_readers;
            expect(readers.facebook).toBe(true);
            expect(readers.tiktok).toBe(false);
        });

        test("without confirm the owner is refused, with that reader's terms open in place", async () => {
            const r = await post(
                "/settings/household/social-readers",
                ALICE,
                "reader=tiktok&enabled=1",
            );
            expect(r.status).toBe(400);
            const html = await r.text();
            expect(html).toContain("fd-readers");
            expect(html).toContain('data-fd-reader-terms="tiktok"');
            expect(html).toContain("Confirm you understand the terms");
            expect((await settings()).preferences.social_readers.tiktok).toBe(
                false,
            );
        });

        test("clear with no host empties every refusal and goes back to the readers page", async () => {
            for (const host of ["a.example", "b.example", "c.example"]) {
                await refusal(host);
            }
            const r = await post(
                "/settings/household/fetch-refusals/clear",
                ALICE,
            );
            expect(r.status).toBe(303);
            expect(r.headers.get("location")).toBe(
                "/settings/household/readers",
            );
            expect(await refusedHosts()).toEqual([]);
        });

        test("clear with a host clears only that host", async () => {
            await refusal("a.example", 403);
            await refusal("b.example", 429);
            const r = await post(
                "/settings/household/fetch-refusals/clear",
                ADMIN,
                "host=a.example",
            );
            expect(r.status).toBe(303);
            expect(r.headers.get("location")).toBe(
                "/settings/household/readers",
            );
            expect(await refusedHosts()).toEqual(["b.example"]);
        });

        test("a member gets 403 and nothing is cleared", async () => {
            await refusal("a.example");
            const r = await post(
                "/settings/household/fetch-refusals/clear",
                BOB,
            );
            expect(r.status).toBe(403);
            expect(await refusedHosts()).toEqual(["a.example"]);
        });

        test("clear-all reaches past one page of refusals", async () => {
            for (let i = 0; i < 205; i++) {
                await refusal(`h${String(i).padStart(3, "0")}.example`, 403, i);
            }
            const r = await post(
                "/settings/household/fetch-refusals/clear",
                ALICE,
            );
            expect(r.status).toBe(303);
            expect(await refusedHosts()).toEqual([]);
        });

        test("the page shows the blocked count with a Clear button, or None without one", async () => {
            await refusal("a.example");
            await refusal("b.example");
            const some = await (
                await get("/settings/household/readers", ALICE)
            ).text();
            expect(some).toContain('fd-item-row__value">2<');
            expect(some).toContain(
                'action="/settings/household/fetch-refusals/clear"',
            );
            await post("/settings/household/fetch-refusals/clear", ALICE);
            const none = await (
                await get("/settings/household/readers", ALICE)
            ).text();
            expect(none).toContain(">None<");
            expect(none).not.toContain(
                'action="/settings/household/fetch-refusals/clear"',
            );
        });

        test("only the owner gets the switches and the terms; the terms open in place", async () => {
            const owner = await (
                await get("/settings/household/readers", ALICE)
            ).text();
            expect(owner).toContain('role="switch"');
            expect(owner).toMatch(
                /<form[^>]*method="get"[^>]*action="\/settings\/household\/readers"[^>]*><input type="hidden" name="turn_on" value="tiktok">/,
            );
            expect(owner).not.toContain("household-social-reader");
            expect(owner).not.toContain("goes against that platform");
            const asking = await (
                await get("/settings/household/readers?turn_on=tiktok", ALICE)
            ).text();
            expect(asking).toContain('data-fd-reader-terms="tiktok"');
            expect(asking).toContain("goes against that platform");
            expect(
                await (
                    await get("/settings/household/readers?turn_on=x", ALICE)
                ).text(),
            ).not.toContain("data-fd-reader-terms");
            const admin = await (
                await get("/settings/household/readers?turn_on=tiktok", ADMIN)
            ).text();
            expect(admin).not.toContain('role="switch"');
            expect(admin).not.toContain("data-fd-reader-terms");
            expect(admin).not.toContain("social-readers");
        });
    });

    describe("legacy addresses", () => {
        test("old paths move with 301 (GET, HEAD) or 308 (POST), and new ones fall through", async () => {
            const moved = await app.request("http://x/fridge?x=1");
            expect(moved.status).toBe(301);
            expect(moved.headers.get("location")).toBe("/kitchen/fridge?x=1");
            const named = await app.request("http://x/household/name", {
                method: "POST",
            });
            expect(named.status).toBe(308);
            expect(named.headers.get("location")).toBe(
                "/settings/household/name",
            );
            const head = await app.request("http://x/grocery", {
                method: "HEAD",
            });
            expect(head.status).toBe(301);
            expect(head.headers.get("location")).toBe("/kitchen/groceries");
            const fridge = await get("/kitchen/fridge", ALICE);
            expect(fridge.status).toBe(200);
        });

        test("the dismissed-notices list is gone: its address goes to Household and nothing serves it", async () => {
            const moved = await get("/settings/household/dismissed?x=1", ALICE);
            expect(moved.status).toBe(301);
            expect(moved.headers.get("location")).toBe(
                "/settings/household?x=1",
            );
            const posted = await post("/settings/household/dismissed", ALICE);
            expect(posted.status).toBe(308);
            expect(posted.headers.get("location")).toBe("/settings/household");
        });
    });

    describe("the Household page", () => {
        test("a person outside the household is refused on the Household page, which shows why", async () => {
            const r = await post(
                `/settings/household/members/${OUTSIDER}/remove`,
                ALICE,
                "confirm=yes",
            );
            expect(r.status).toBe(400);
            const html = await r.text();
            expect(html).toContain("That person is not in this household.");
            expect(html).toContain("fd-settings-hh-card");
        });

        test("a person's page links to their Today; another household's person is refused", async () => {
            const r = await get(`/settings/household/members/${BOB}`, ALICE);
            expect(r.status).toBe(200);
            expect(await r.text()).toContain(`href="/?member=${BOB}"`);
            const other = await seedHousehold(getCtx().sql);
            const outsider = await get(
                `/settings/household/members/${other.userId}`,
                ALICE,
            );
            expect(outsider.status).toBe(403);
        });

        test("a rename leaves the rest of the settings, with no success toast", async () => {
            await post(
                "/settings/household/restock",
                ALICE,
                "restock_enabled=on&restock_weekday=3&restock_time=18%3A15",
            );
            const r = await post(
                "/settings/household/name",
                ALICE,
                "name=New%20name",
            );
            expect(r.status).toBe(303);
            expect(r.headers.get("set-cookie") ?? "").not.toContain("toast");
            const now = await settings();
            expect(now.name).toBe("New name");
            expect([
                now.restock_enabled,
                now.restock_weekday,
                now.restock_time,
            ]).toEqual([true, 3, "18:15"]);
        });

        describe("Add a member with a body the form never sends", () => {
            const addSheet = (html: string) =>
                html.match(
                    /<dialog[^>]*id="fd-household-add-member"[^]*?<\/dialog>/,
                )![0];
            const bodies: [string, Record<string, string>, string][] = [
                [
                    "JSON, empty object",
                    { "content-type": "application/json" },
                    "{}",
                ],
                [
                    "JSON with a role",
                    { "content-type": "application/json" },
                    '{"role":"admin"}',
                ],
                [
                    "text/plain",
                    { "content-type": "text/plain" },
                    "display_name=Zed&role=admin",
                ],
                ["no Content-Type", {}, "display_name=Zed"],
                [
                    "malformed multipart",
                    { "content-type": "multipart/form-data; boundary=x" },
                    "zzz",
                ],
            ];

            test("the owner or an admin posting one gets 400 with the sheet open and an error", async () => {
                for (const as of [ALICE, ADMIN]) {
                    for (const [label, headers, body] of bodies) {
                        const res = await app.request(
                            "http://x/settings/household",
                            {
                                method: "POST",
                                headers: {
                                    cookie: await web.cookieOf(as),
                                    ...headers,
                                },
                                body,
                            },
                        );
                        expect([label, res.status]).toEqual([label, 400]);
                        const sheet = addSheet(await res.text());
                        expect(sheet).toContain("data-sheet-open-on-load");
                        expect(sheet).toContain("Enter a name.");
                    }
                }
                expect(await memberCount()).toBe(3);
            });

            test("a file posted as role is an invalid role, not no role", async () => {
                const form = new FormData();
                form.set("display_name", "Zed");
                form.set("login", "zed@example.com");
                form.set("password", "correct-horse-battery");
                form.set("role", new File(["admin"], "role.txt"));
                const res = await app.request("http://x/settings/household", {
                    method: "POST",
                    headers: { cookie: await web.cookieOf(ALICE) },
                    body: form,
                });
                expect(res.status).toBe(400);
                expect(addSheet(await res.text())).toContain(
                    "Choose admin or member.",
                );
                expect(await memberCount()).toBe(3);
            });
        });
    });
});
