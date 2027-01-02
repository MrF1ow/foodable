// The inbox (`/notifications`) and Settings › Notifications through the web in
// front of the real api, on a test database. The rows are the api's: a page
// load syncs them from the household's real conditions (Greek yogurt expiring
// tomorrow, a weigh-in ten days old, a peanut allergy against the list), and
// event rows are written as the api writes them.
import { beforeEach, describe, expect, test } from "bun:test";
import { describeDb, realApiAvailable } from "../support/db.js";
import {
    seedFood,
    seedFridgeItem,
    seedFridgeLocation,
    seedGroceryLine,
    seedGrocerySection,
    seedGroceryStore,
    seedHousehold,
    seedMember,
    seedUser,
} from "../support/fixtures.js";
import { shiftDate, utcToday } from "../support/days.js";
import { useRealApi } from "../support/web-db.js";
import { inboxOf } from "../../src/web/routes/notifications.js";
import { NOTIFICATIONS_VIEW } from "../../src/web/views-api.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../src/index.js");

type Who = "owner" | "admin" | "member";

type StoredRow = {
    id: string;
    readAt: string | null;
    snoozedUntil: string | null;
    dismissedAt: string | null;
};

describeDb(realApiAvailable, "the notifications inbox", (getCtx) => {
    const web = useRealApi(getCtx);
    let householdId: string;
    const people = {} as Record<Who, string>;
    let yogurtId: string;

    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        ({ householdId, userId: people.owner } = await seedHousehold(sql));
        await sql`update public.household_members set display_name = ${"Owen"} where user_id = ${people.owner}`;
        people.admin = await seedMember(sql, householdId, {
            role: "admin",
            displayName: "Ada",
        });
        people.member = await seedMember(sql, householdId, {
            displayName: "Mia",
        });
        // Greek yogurt expiring tomorrow: a household row for everyone.
        const foodId = await seedFood(sql, householdId, {
            name: "Greek yogurt",
        });
        yogurtId = await seedFridgeItem(
            sql,
            householdId,
            await seedFridgeLocation(sql, householdId),
            foodId,
            { displayName: "Greek yogurt", amount: 1, unit: "each" },
        );
        await sql`
            update public.fridge_items set expires_on = ${shiftDate(utcToday(), 1)}
            where id = ${yogurtId}::uuid
        `;
    });

    /** `who` last weighed in ten days ago: a personal Weigh-in due row. */
    async function weighInDue(who: Who): Promise<void> {
        await getCtx().sql`
            insert into public.weight_log (user_id, weight_g, logged_at)
            values (${people[who]}::uuid, ${70_000}, now() - interval '10 days')
        `;
    }

    /** A page load as `who`: the api brings the stored rows up to date. */
    async function sync(who: Who = "member"): Promise<void> {
        await web.as(people[who], "GET", "/api/v1/views/app-pages/shell");
    }

    async function stored(who: Who, kind: string): Promise<StoredRow> {
        const [row] = await getCtx().sql`
            select id::text as id, read_at, snoozed_until, dismissed_at
            from public.notifications
            where recipient_user_id = ${people[who]} and kind = ${kind}
              and resolved_at is null
        `;
        if (!row) throw new Error(`${who} has no ${kind} row`);
        const iso = (v: unknown) =>
            v == null ? null : new Date(v as string).toISOString();
        return {
            id: row.id,
            readAt: iso(row.read_at),
            snoozedUntil: iso(row.snoozed_until),
            dismissedAt: iso(row.dismissed_at),
        };
    }

    async function setRow(
        id: string,
        fields: { readAt?: Date | null; snoozedUntil?: Date | null },
    ): Promise<void> {
        const { sql } = getCtx();
        if ("readAt" in fields) {
            await sql`update public.notifications set read_at = ${fields.readAt?.toISOString() ?? null} where id = ${id}::uuid`;
        }
        if ("snoozedUntil" in fields) {
            await sql`update public.notifications set snoozed_until = ${fields.snoozedUntil?.toISOString() ?? null} where id = ${id}::uuid`;
        }
    }

    /** `who`'s inbox as the page sorts it (a read: marks nothing). */
    async function inbox(who: Who, bucket?: "personal" | "household") {
        const view = await web.as(people[who], "GET", NOTIFICATIONS_VIEW);
        return inboxOf(view.page, { now: new Date(), timezone: "UTC", bucket });
    }

    async function unread(who: Who): Promise<boolean> {
        const view = await web.as(
            people[who],
            "GET",
            "/api/v1/views/app-pages/shell",
        );
        return view.page.notifications_unread as boolean;
    }

    /** A load the way a browser makes it from a page of the app. */
    async function get(
        path: string,
        who: Who = "member",
        headers: Record<string, string> = {},
        method = "GET",
    ) {
        return app.request(`http://x${path}`, {
            method,
            headers: {
                cookie: await web.cookieOf(people[who]),
                "sec-fetch-site": "same-origin",
                ...headers,
            },
        });
    }

    async function post(
        path: string,
        fields: Record<string, string>,
        who: Who = "member",
    ) {
        return app.request(`http://x${path}`, {
            method: "POST",
            headers: {
                cookie: await web.cookieOf(people[who]),
                "content-type": "application/x-www-form-urlencoded",
            },
            body: new URLSearchParams(fields).toString(),
        });
    }

    /** An event row as the api writes one, with its kind turned on for `who`. */
    async function eventRow(
        who: Who,
        event: {
            kind: string;
            subjectKind: string;
            actorUserId: string;
            payload: Record<string, unknown>;
        },
    ): Promise<void> {
        const { sql } = getCtx();
        await sql`
            insert into public.notification_prefs (household_id, user_id, kind, enabled)
            values (${householdId}, ${people[who]}, ${event.kind}, ${true})
        `;
        await sql`
            insert into public.notifications (
                household_id, recipient_user_id, kind, bucket, source, notice_key,
                subject_kind, subject_id, actor_user_id, payload
            )
            values (
                ${householdId}, ${people[who]}, ${event.kind}, ${"household"},
                ${"event"}, ${`event:${crypto.randomUUID()}`}, ${event.subjectKind},
                ${crypto.randomUUID()}, ${event.actorUserId},
                ${JSON.stringify(event.payload)}::jsonb
            )
        `;
    }

    // The peanut butter on the list, with the member allergic.
    async function allergenConflict(): Promise<void> {
        const { sql } = getCtx();
        await sql`
            insert into public.member_allergens (household_id, user_id, allergen)
            values (${householdId}, ${people.member}, ${"peanut"})
        `;
        const foodId = await seedFood(sql, householdId, {
            name: "Peanut butter",
        });
        await sql`
            update public.foods set allergens = ${sql.array(["peanut"], "text")}
            where id = ${foodId}::uuid
        `;
        const storeId = await seedGroceryStore(sql, householdId);
        await seedGroceryLine(sql, {
            householdId,
            storeId,
            sectionId: await seedGrocerySection(sql, householdId, storeId),
            foodId,
            displayName: "Peanut butter",
            amount: 1,
            unit: "each",
        });
    }

    const near = (iso: string | null, at: Date) =>
        iso !== null && Math.abs(Date.parse(iso) - at.getTime()) < 60_000;

    describe("GET /notifications", () => {
        test("answers 200 for a member and lists what the inbox holds", async () => {
            const res = await get("/notifications");
            expect(res.status).toBe(200);
            const html = await res.text();
            expect(html).toContain("Greek yogurt");
            expect(html).toContain("Fridge · Household");
        });

        test("an event row says who did it, by the member's name", async () => {
            await eventRow("member", {
                kind: "recipe_changes",
                subjectKind: "recipe",
                actorUserId: people.admin,
                payload: { recipeName: "Beef chili" },
            });
            const html = await (await get("/notifications")).text();
            expect(html).toContain("Ada removed Beef chili");
            expect(html).toContain("Recipes · Household");
        });

        test("an event whose actor is no longer a member reads Someone", async () => {
            const gone = await seedUser(getCtx().sql);
            await eventRow("member", {
                kind: "new_usuals",
                subjectKind: "food",
                actorUserId: gone,
                payload: { foodName: "Eggs", productName: null },
            });
            const res = await get("/notifications");
            expect(res.status).toBe(200);
            expect(await res.text()).toContain(
                "Someone added Eggs to the usuals",
            );
        });

        test("opening it marks the shown rows read, and the dot is already off", async () => {
            const before = new Date();
            const res = await get("/notifications");
            expect(res.status).toBe(200);
            expect(
                near((await stored("member", "food_expiring")).readAt, before),
            ).toBe(true);
            const html = await res.text();
            // The bell is there (desktop top bar and phone cluster) with no dot.
            expect(html).toContain('class="fd-bell"');
            expect(html).not.toContain("fd-bell--unread");
            expect(await unread("member")).toBe(false);
        });

        for (const header of ["Purpose", "Sec-Purpose", "X-Sec-Purpose"]) {
            test(`a speculative load (${header}: prefetch) renders the inbox but marks nothing read`, async () => {
                const res = await get("/notifications", "member", {
                    [header]: "prefetch",
                });
                expect(res.status).toBe(200);
                expect(await res.text()).toContain("Greek yogurt");
                expect(
                    (await stored("member", "food_expiring")).readAt,
                ).toBeNull();
                // The real visit afterwards still clears it.
                await get("/notifications");
                expect(
                    (await stored("member", "food_expiring")).readAt,
                ).not.toBeNull();
            });
        }

        test("a typed or bookmarked visit (Sec-Fetch-Site: none) marks the rows read", async () => {
            const res = await get("/notifications", "member", {
                "sec-fetch-site": "none",
            });
            expect(res.status).toBe(200);
            expect(
                (await stored("member", "food_expiring")).readAt,
            ).not.toBeNull();
            expect(await unread("member")).toBe(false);
        });

        for (const site of ["cross-site", "same-site", ""]) {
            test(`a load another site started (Sec-Fetch-Site: ${site || "absent"}) renders the inbox but marks nothing read`, async () => {
                const headers: Record<string, string> = site
                    ? { "sec-fetch-site": site }
                    : {};
                const res = await app.request("http://x/notifications", {
                    headers: {
                        cookie: await web.cookieOf(people.member),
                        ...headers,
                    },
                });
                expect(res.status).toBe(200);
                const html = await res.text();
                expect(html).toContain("Greek yogurt");
                expect(html).toContain("fd-bell--unread");
                expect(
                    (await stored("member", "food_expiring")).readAt,
                ).toBeNull();
                expect(await unread("member")).toBe(true);
                // The member's own visit afterwards still clears it.
                await get("/notifications");
                expect(
                    (await stored("member", "food_expiring")).readAt,
                ).not.toBeNull();
            });
        }

        test("a HEAD request marks nothing read", async () => {
            const res = await get("/notifications", "member", {}, "HEAD");
            expect(res.status).toBe(200);
            expect((await stored("member", "food_expiring")).readAt).toBeNull();
        });

        test("a snooze that has ended lights the dot again, and opening the inbox clears it", async () => {
            await sync();
            const row = await stored("member", "food_expiring");
            const hour = 3_600_000;
            // Read four hours ago, snoozed until two hours ago: back, and new.
            await setRow(row.id, {
                readAt: new Date(Date.now() - 4 * hour),
                snoozedUntil: new Date(Date.now() - 2 * hour),
            });
            expect(await unread("member")).toBe(true);
            const res = await get("/notifications");
            expect(res.status).toBe(200);
            expect(await res.text()).not.toContain("fd-bell--unread");
            expect(await unread("member")).toBe(false);
        });

        test("a row that is still snoozed shows no dot", async () => {
            await sync();
            const row = await stored("member", "food_expiring");
            await setRow(row.id, {
                readAt: new Date(Date.now() - 3_600_000),
                snoozedUntil: new Date(Date.now() + 86_400_000),
            });
            expect(await unread("member")).toBe(false);
        });

        test("a row read after its snooze ended is not new", async () => {
            await sync();
            const row = await stored("member", "food_expiring");
            await setRow(row.id, {
                snoozedUntil: new Date(Date.now() - 2 * 3_600_000),
                readAt: new Date(Date.now() - 3_600_000),
            });
            expect(await unread("member")).toBe(false);
        });

        test("a snooze that ended with a prefetch leaves the dot on", async () => {
            await sync();
            const row = await stored("member", "food_expiring");
            const readAt = new Date(Date.now() - 4 * 3_600_000);
            await setRow(row.id, {
                readAt,
                snoozedUntil: new Date(Date.now() - 2 * 3_600_000),
            });
            await get("/notifications", "member", {
                "sec-purpose": "prefetch",
            });
            expect((await stored("member", "food_expiring")).readAt).toBe(
                readAt.toISOString(),
            );
            expect(await unread("member")).toBe(true);
        });

        test("a row that is snoozed is not marked read", async () => {
            await sync();
            const row = await stored("member", "food_expiring");
            await setRow(row.id, {
                snoozedUntil: new Date(Date.now() + 86_400_000),
            });
            await get("/notifications");
            expect((await stored("member", "food_expiring")).readAt).toBeNull();
        });

        test("another member's rows are not shown", async () => {
            await weighInDue("admin");
            await sync("admin");
            expect(await stored("admin", "weigh_in_due")).toBeDefined();
            const html = await (await get("/notifications")).text();
            expect(html).not.toContain("Weigh-in due");
        });

        test("the bucket query filters the list", async () => {
            await weighInDue("member");
            const mine = await (
                await get("/notifications?bucket=personal")
            ).text();
            expect(mine).toContain("Weigh-in due");
            expect(mine).not.toContain("Greek yogurt");
            const house = await (
                await get("/notifications?bucket=household")
            ).text();
            expect(house).toContain("Greek yogurt");
            expect(house).not.toContain("Weigh-in due");
        });

        test("the household filter marks only household rows read, and the dot stays for the rest", async () => {
            await weighInDue("member");
            const res = await get("/notifications?bucket=household");
            expect(res.status).toBe(200);
            expect(
                (await stored("member", "food_expiring")).readAt,
            ).not.toBeNull();
            expect((await stored("member", "weigh_in_due")).readAt).toBeNull();
            expect(await res.text()).toContain("fd-bell--unread");
        });

        test("a mark-read the api refuses still shows the inbox", async () => {
            const { sql } = getCtx();
            await sync();
            // Every write of read_at fails, as a row gone since the list would.
            await sql.unsafe(`
                create function public.test_refuse_read() returns trigger
                language plpgsql as $$
                begin
                    if new.read_at is distinct from old.read_at then
                        raise exception 'refused for the test';
                    end if;
                    return new;
                end $$;
                create trigger test_refuse_read before update on public.notifications
                for each row execute function public.test_refuse_read();
            `);
            try {
                const res = await get("/notifications");
                expect(res.status).toBe(200);
                expect(await res.text()).toContain("Greek yogurt");
            } finally {
                await sql.unsafe(`
                    drop trigger test_refuse_read on public.notifications;
                    drop function public.test_refuse_read();
                `);
            }
            expect((await stored("member", "food_expiring")).readAt).toBeNull();
        });

        test("an empty inbox says so", async () => {
            await getCtx()
                .sql`delete from public.fridge_items where id = ${yogurtId}::uuid`;
            const html = await (await get("/notifications")).text();
            expect(html).toContain("Nothing to look at");
        });
    });

    describe("POST /notifications/:id/dismiss", () => {
        test("a member dismisses their own row for themselves: 303 back to the inbox", async () => {
            await sync();
            const mine = await stored("member", "food_expiring");
            const res = await post(`/notifications/${mine.id}/dismiss`, {
                scope: "me",
            });
            expect(res.status).toBe(303);
            expect(res.headers.get("location")).toBe("/notifications");
            expect((await inbox("member")).today).toHaveLength(0);
            // Only for them.
            expect((await inbox("admin")).today).toHaveLength(1);
        });

        test("a member cannot dismiss for everyone", async () => {
            await sync();
            const mine = await stored("member", "food_expiring");
            const res = await post(`/notifications/${mine.id}/dismiss`, {
                scope: "everyone",
            });
            expect(res.status).toBe(403);
            // Rendered in place, with the reason.
            expect(await res.text()).toContain('role="alert"');
            expect((await inbox("member")).today).toHaveLength(1);
            const [{ n }] = await getCtx().sql`
                select count(*)::int as n from public.notice_dismissals
            `;
            expect(n).toBe(0);
        });

        test("another member's personal row refuses dismiss and snooze", async () => {
            await weighInDue("admin");
            await sync("admin");
            const theirs = await stored("admin", "weigh_in_due");
            const dismissed = await post(
                `/notifications/${theirs.id}/dismiss`,
                {
                    scope: "me",
                },
            );
            const snoozed = await post(`/notifications/${theirs.id}/snooze`, {
                until: "tomorrow",
            });
            expect(dismissed.status).toBe(403);
            expect(snoozed.status).toBe(403);
            const theirInbox = await inbox("admin", "personal");
            expect(theirInbox.today).toHaveLength(1);
            expect(theirInbox.snoozed).toHaveLength(0);
        });

        test("not even an admin dismisses a personal row of someone else", async () => {
            await weighInDue("member");
            await sync();
            const theirs = await stored("member", "weigh_in_due");
            const res = await post(
                `/notifications/${theirs.id}/dismiss`,
                { scope: "everyone" },
                "admin",
            );
            expect(res.status).toBe(403);
        });

        test("an admin's Dismiss for everyone clears it for another member", async () => {
            await sync();
            expect((await inbox("member")).today).toHaveLength(1);
            const adminRow = await stored("admin", "food_expiring");
            const res = await post(
                `/notifications/${adminRow.id}/dismiss`,
                { scope: "everyone" },
                "admin",
            );
            expect(res.status).toBe(303);
            expect((await inbox("member")).today).toHaveLength(0);
            expect((await inbox("admin")).today).toHaveLength(0);
        });

        test("an unknown row is a 404, a bad scope a 400", async () => {
            await sync();
            const mine = await stored("member", "food_expiring");
            const missing = await post(
                `/notifications/${crypto.randomUUID()}/dismiss`,
                { scope: "me" },
            );
            const bad = await post(`/notifications/${mine.id}/dismiss`, {
                scope: "all",
            });
            expect(missing.status).toBe(404);
            expect(bad.status).toBe(400);
        });

        test("an Allergens row cannot be dismissed", async () => {
            await allergenConflict();
            await sync();
            const allergen = await stored("member", "allergens");
            const res = await post(`/notifications/${allergen.id}/dismiss`, {
                scope: "me",
            });
            expect(res.status).toBe(422);
            expect(
                (await stored("member", "allergens")).dismissedAt,
            ).toBeNull();
        });

        test("the filter the person was on is kept", async () => {
            await sync();
            const mine = await stored("member", "food_expiring");
            const res = await post(`/notifications/${mine.id}/dismiss`, {
                scope: "me",
                bucket: "household",
            });
            expect(res.headers.get("location")).toBe(
                "/notifications?bucket=household",
            );
        });
    });

    describe("POST /notifications/:id/snooze", () => {
        test("until tomorrow moves the row to Snoozed, back at 9:00", async () => {
            await sync();
            const mine = await stored("member", "food_expiring");
            const res = await post(`/notifications/${mine.id}/snooze`, {
                until: "tomorrow",
            });
            expect(res.status).toBe(303);
            const box = await inbox("member");
            expect(box.today).toHaveLength(0);
            expect(box.snoozed.map((r) => r.id)).toEqual([mine.id]);
            // The household has no time zone: 9:00 UTC tomorrow.
            expect(new Date(box.snoozed[0]!.snoozedUntil!).toISOString()).toBe(
                `${shiftDate(utcToday(), 1)}T09:00:00.000Z`,
            );
            const html = await (await get("/notifications")).text();
            expect(html).toContain("Back tomorrow 9:00 · Household");
        });

        test("an admin's snooze on a household row snoozes it for the member too", async () => {
            await sync();
            const adminRow = await stored("admin", "food_expiring");
            const memberRow = await stored("member", "food_expiring");
            const res = await post(
                `/notifications/${adminRow.id}/snooze`,
                { until: "tomorrow" },
                "admin",
            );
            expect(res.status).toBe(303);
            expect((await inbox("member")).today).toHaveLength(0);
            expect((await inbox("member")).snoozed.map((r) => r.id)).toEqual([
                memberRow.id,
            ]);
            expect((await inbox("admin")).snoozed.map((r) => r.id)).toEqual([
                adminRow.id,
            ]);
        });

        test("a member's snooze stays on their own row", async () => {
            await sync();
            const memberRow = await stored("member", "food_expiring");
            await post(`/notifications/${memberRow.id}/snooze`, {
                until: "tomorrow",
            });
            expect((await inbox("member")).snoozed).toHaveLength(1);
            expect((await inbox("admin")).today).toHaveLength(1);
        });

        test("1 week moves it a week out", async () => {
            await sync();
            const mine = await stored("member", "food_expiring");
            const before = new Date();
            await post(`/notifications/${mine.id}/snooze`, { until: "week" });
            const box = await inbox("member");
            expect(
                near(
                    box.snoozed[0]!.snoozedUntil,
                    new Date(before.getTime() + 7 * 86_400_000),
                ),
            ).toBe(true);
        });

        test("anything else is a 400", async () => {
            await sync();
            const mine = await stored("member", "food_expiring");
            const res = await post(`/notifications/${mine.id}/snooze`, {
                until: "never",
            });
            expect(res.status).toBe(400);
        });
    });

    const prefsOf = async (who: Who) =>
        (
            await getCtx().sql`
                select kind, enabled from public.notification_prefs
                where user_id = ${people[who]} order by kind
            `
        ).map((p: { kind: string; enabled: boolean }) => [p.kind, p.enabled]);

    describe("POST /settings/notifications", () => {
        test("turning a kind off answers 303 back to the inbox and drops its rows", async () => {
            await sync();
            expect((await inbox("member")).today).toHaveLength(1);
            const res = await post("/settings/notifications", {
                kind: "food_expiring",
                enabled: "false",
            });
            expect(res.status).toBe(303);
            expect(res.headers.get("location")).toBe("/notifications");
            expect(await prefsOf("member")).toEqual([["food_expiring", false]]);
            expect((await inbox("member")).today).toHaveLength(0);
        });

        test("kind=allergens is refused", async () => {
            const off = await post("/settings/notifications", {
                kind: "allergens",
                enabled: "false",
            });
            const on = await post("/settings/notifications", {
                kind: "allergens",
                enabled: "true",
            });
            expect(off.status).toBe(422);
            expect(on.status).toBe(422);
            expect(await prefsOf("member")).toEqual([]);
        });

        test("an unknown kind or a missing switch is a 400", async () => {
            const unknown = await post("/settings/notifications", {
                kind: "nope",
                enabled: "false",
            });
            const bare = await post("/settings/notifications", {
                kind: "running_low",
            });
            expect(unknown.status).toBe(400);
            expect(bare.status).toBe(400);
            expect(await prefsOf("member")).toEqual([]);
        });
    });

    describe("GET /settings/notifications", () => {
        const switchOf = (html: string, kind: string) => {
            const row = html.slice(
                html.indexOf(`id="notification-kind-${kind}"`),
            );
            return row.slice(0, row.indexOf("</li>"));
        };

        test("answers 200 for a member: the base kinds on, the extras off, no Allergens row", async () => {
            const res = await get("/settings/notifications");
            expect(res.status).toBe(200);
            const html = await res.text();
            for (const kind of [
                "food_expiring",
                "running_low",
                "weigh_in_due",
            ]) {
                expect(switchOf(html, kind)).toContain('aria-checked="true"');
            }
            for (const kind of ["recipe_changes", "new_usuals"]) {
                expect(switchOf(html, kind)).toContain('aria-checked="false"');
            }
            expect(html).not.toContain('id="notification-kind-allergens"');
            expect(html).not.toContain(">Allergens<");
        });

        test("shows the viewer's own choices, not another member's", async () => {
            await post("/settings/notifications", {
                kind: "running_low",
                enabled: "false",
            });
            await post("/settings/notifications", {
                kind: "recipe_changes",
                enabled: "true",
            });
            const mine = await (await get("/settings/notifications")).text();
            expect(switchOf(mine, "running_low")).toContain(
                'aria-checked="false"',
            );
            expect(switchOf(mine, "recipe_changes")).toContain(
                'aria-checked="true"',
            );
            const theirs = await (
                await get("/settings/notifications", "admin")
            ).text();
            expect(switchOf(theirs, "running_low")).toContain(
                'aria-checked="true"',
            );
            expect(switchOf(theirs, "recipe_changes")).toContain(
                'aria-checked="false"',
            );
        });
    });

    describe("POST /settings/notifications from the Settings page", () => {
        test("a toggle saves and goes back to Settings › Notifications, with no toast", async () => {
            const res = await post("/settings/notifications", {
                kind: "recipe_changes",
                enabled: "true",
                return: "/settings/notifications",
            });
            expect(res.status).toBe(303);
            expect(res.headers.get("location")).toBe("/settings/notifications");
            expect(res.headers.get("set-cookie")).toBeNull();
            expect(await prefsOf("member")).toEqual([["recipe_changes", true]]);
            const html = await (await get("/settings/notifications")).text();
            expect(html).toContain('id="notification-kind-recipe_changes"');
        });

        test("a kind turned on again brings its rows back to the inbox", async () => {
            await sync();
            await post("/settings/notifications", {
                kind: "food_expiring",
                enabled: "false",
                return: "/settings/notifications",
            });
            expect((await inbox("member")).today).toHaveLength(0);
            await post("/settings/notifications", {
                kind: "food_expiring",
                enabled: "true",
                return: "/settings/notifications",
            });
            expect((await inbox("member")).today).toHaveLength(1);
        });

        test("turning Allergens off is refused in place, on the Settings page", async () => {
            const res = await post("/settings/notifications", {
                kind: "allergens",
                enabled: "false",
                return: "/settings/notifications",
            });
            expect(res.status).toBe(422);
            const html = await res.text();
            expect(html).toMatch(
                /role="alert">Allergen notifications can(&#39;|&#x27;|&#039;|')t be turned off\./,
            );
            expect(html).toContain('id="notification-kind-food_expiring"');
            expect(html).not.toContain("fd-notifications__filter");
            expect(await prefsOf("member")).toEqual([]);
        });

        test("the return field cannot send anyone off-site or to another page", async () => {
            for (const bad of [
                "https://evil.example/",
                "//evil.example",
                "/settings/notifications/../x",
                "/settings/notifications?x=1",
                "/settings",
                "javascript:alert(1)",
                "",
            ]) {
                const res = await post("/settings/notifications", {
                    kind: "running_low",
                    enabled: "false",
                    return: bad,
                });
                expect(res.status).toBe(303);
                expect(res.headers.get("location")).toBe("/notifications");
            }
        });

        test("an Allergens refusal from the inbox's menu still renders the inbox", async () => {
            const res = await post("/settings/notifications", {
                kind: "allergens",
                enabled: "false",
            });
            expect(res.status).toBe(422);
            expect(await res.text()).toContain("fd-notifications");
        });
    });

    describe("who may call", () => {
        test("a request without a session never reaches the handlers", async () => {
            const page = await app.request("http://x/notifications", {
                redirect: "manual",
            });
            // Signed out, the inbox is the sign-in page.
            const html = await page.text();
            expect(html).toContain('action="/approve"');
            expect(html).not.toContain("Greek yogurt");
            const res = await app.request("http://x/settings/notifications", {
                method: "POST",
                headers: {
                    "content-type": "application/x-www-form-urlencoded",
                },
                body: new URLSearchParams({
                    kind: "running_low",
                    enabled: "false",
                }).toString(),
                redirect: "manual",
            });
            expect([401, 302, 303]).toContain(res.status);
            const [{ n }] = await getCtx().sql`
                select count(*)::int as n from public.notification_prefs
            `;
            expect(n).toBe(0);
        });
    });

    describe("the bell on any page", () => {
        test("carries the dot while something is new, and none after the inbox is opened", async () => {
            const today = await (await get("/kitchen/fridge")).text();
            expect(today).toContain("fd-bell--unread");
            await get("/notifications");
            const after = await (await get("/kitchen/fridge")).text();
            expect(after).toContain('class="fd-bell"');
            expect(after).not.toContain("fd-bell--unread");
        });

        test("is the viewer's own: another member's new row lights no dot", async () => {
            await getCtx()
                .sql`delete from public.fridge_items where id = ${yogurtId}::uuid`;
            await weighInDue("admin");
            await sync("admin");
            const page = await (await get("/kitchen/fridge")).text();
            expect(page).not.toContain("fd-bell--unread");
            expect(await unread("admin")).toBe(true);
        });
    });
});
