// A page load brings the household's stored notifications up to date (the
// shell view syncs them before it reads the notices), through the web in
// front of the real api, on a test database.
import { beforeEach, expect, test } from "bun:test";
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
} from "../support/fixtures.js";
import { shiftDate, utcToday } from "../support/plans.js";
import { useRealApi } from "../support/web-db.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../src/index.js");

type Scene = {
    householdId: string;
    ownerId: string;
    memberId: string;
    itemId: string;
};

type OpenRow = {
    kind: string;
    recipient: string;
    subject: string | null;
    noticeKey: string;
    dismissedAt: string | null;
};

describeDb(
    realApiAvailable,
    "a page load syncs stored notifications",
    (getCtx) => {
        const web = useRealApi(getCtx);

        beforeEach(async () => {
            await getCtx().truncateAll();
        });

        // An owner and a member; Milk in the fridge expiring in two days; the
        // member's last weigh-in ten days ago. No time zone set: the household's
        // day is the UTC one.
        async function seedScene(): Promise<Scene> {
            const { sql } = getCtx();
            const { householdId, userId: ownerId } = await seedHousehold(sql);
            const memberId = await seedMember(sql, householdId, {
                displayName: "Mia",
            });
            const foodId = await seedFood(sql, householdId, { name: "Milk" });
            const locationId = await seedFridgeLocation(sql, householdId);
            const itemId = await seedFridgeItem(
                sql,
                householdId,
                locationId,
                foodId,
                { displayName: "Milk", amount: 1, unit: "l" },
            );
            await sql`
                update public.fridge_items
                set expires_on = ${shiftDate(utcToday(), 2)}
                where id = ${itemId}::uuid
            `;
            await sql`
                insert into public.weight_log (user_id, weight_g, logged_at)
                values (${memberId}::uuid, ${80_000}, now() - interval '10 days')
            `;
            return { householdId, ownerId, memberId, itemId };
        }

        /** The owner opens the fridge page (a household page: view + shell). */
        async function loadPage(scene: Scene): Promise<void> {
            const res = await app.request("http://x/kitchen/fridge", {
                headers: { cookie: await web.cookieOf(scene.ownerId) },
            });
            expect(res.status).toBe(200);
        }

        /** The notices the shell view gives a page (itself a page load). */
        async function shownCodes(scene: Scene): Promise<string[]> {
            const view = await web.as(
                scene.ownerId,
                "GET",
                "/api/v1/views/app-pages/shell",
            );
            return (view.page.notices as { code: string }[])
                .map((n) => n.code)
                .sort();
        }

        async function openRows(householdId: string): Promise<OpenRow[]> {
            const rows: any[] = await getCtx().sql`
                select kind, recipient_user_id::text as recipient,
                    subject_id::text as subject, notice_key,
                    dismissed_at::text as dismissed_at
                from public.notifications
                where household_id = ${householdId}::uuid
                  and source = 'condition' and resolved_at is null
                order by kind, recipient_user_id
            `;
            return rows.map((r) => ({
                kind: r.kind,
                recipient: r.recipient,
                subject: r.subject,
                noticeKey: r.notice_key,
                dismissedAt: r.dismissed_at,
            }));
        }

        test("a page load writes a row for each condition and member, Weigh-in due included", async () => {
            const scene = await seedScene();
            expect(await openRows(scene.householdId)).toEqual([]);
            await loadPage(scene);
            const rows = await openRows(scene.householdId);
            expect(
                rows.map((r) => [r.kind, r.recipient, r.subject]).sort(),
            ).toEqual(
                [
                    ["food_expiring", scene.ownerId, scene.itemId],
                    ["food_expiring", scene.memberId, scene.itemId],
                    ["weigh_in_due", scene.memberId, scene.memberId],
                ].sort(),
            );
            // The page still gets the notices themselves.
            expect(await shownCodes(scene)).toEqual([
                "fridge.expiring",
                "nutrition.weigh_in_due",
            ]);
        });

        test("one the household dismissed stays hidden, and its rows stay open for the day it clears", async () => {
            const scene = await seedScene();
            await loadPage(scene);
            // The household dismisses the expiring item for everyone.
            await getCtx().sql`
                insert into public.notice_dismissals (
                    household_id, code, subject_kind, subject_id, related_key, dismissed_by
                )
                values (
                    ${scene.householdId}, ${"fridge.expiring"}, ${"fridge_item"},
                    ${scene.itemId}, ${""}, ${scene.ownerId}
                )
            `;
            for (let i = 0; i < 3; i++) {
                await loadPage(scene);
                expect(await shownCodes(scene)).toEqual([
                    "nutrition.weigh_in_due",
                ]);
            }
            const expiring = (await openRows(scene.householdId)).filter(
                (r) => r.kind === "food_expiring",
            );
            expect(expiring).toHaveLength(2);
            expect(expiring.every((r) => r.dismissedAt === null)).toBe(true);
        });

        // The scene, with Peanut butter on the list and the owner allergic.
        async function seedPeanutConflict() {
            const scene = await seedScene();
            const { sql } = getCtx();
            await sql`
                insert into public.member_allergens (household_id, user_id, allergen)
                values (${scene.householdId}, ${scene.ownerId}, ${"peanut"})
            `;
            const foodId = await seedFood(sql, scene.householdId, {
                name: "Peanut butter",
            });
            await sql`
                update public.foods
                set allergens = ${sql.array(["peanut"], "text")}
                where id = ${foodId}::uuid
            `;
            const storeId = await seedGroceryStore(sql, scene.householdId);
            const lineId = await seedGroceryLine(sql, {
                householdId: scene.householdId,
                storeId,
                sectionId: await seedGrocerySection(
                    sql,
                    scene.householdId,
                    storeId,
                ),
                foodId,
                displayName: "Peanut butter",
                amount: 1,
                unit: "g",
            });
            return { scene, lineId };
        }

        const allergenRows = async (householdId: string) =>
            (await openRows(householdId)).filter((r) => r.kind === "allergens");

        test("a page files the Allergens conditions and shows no allergen notice itself", async () => {
            const { scene, lineId } = await seedPeanutConflict();
            for (let i = 0; i < 2; i++) {
                await loadPage(scene);
                // The page shows no allergen notice: the list shows that one.
                expect(await shownCodes(scene)).toEqual([
                    "fridge.expiring",
                    "nutrition.weigh_in_due",
                ]);
                // One row per member, and the same rows on every load.
                const allergens = await allergenRows(scene.householdId);
                expect(allergens.map((r) => r.noticeKey)).toEqual([
                    `grocery.allergen|grocery_line|${lineId}|`,
                    `grocery.allergen|grocery_line|${lineId}|`,
                ]);
                expect(allergens.map((r) => r.recipient).sort()).toEqual(
                    [scene.ownerId, scene.memberId].sort(),
                );
            }
        });

        test("an allergen read that fails neither breaks the page nor resolves the stored rows", async () => {
            const { scene } = await seedPeanutConflict();
            const { sql } = getCtx();
            await loadPage(scene);
            const filed = await allergenRows(scene.householdId);
            expect(filed).toHaveLength(2);
            await sql`alter table public.member_allergens rename to member_allergens_away`;
            try {
                await loadPage(scene);
            } finally {
                await sql`alter table public.member_allergens_away rename to member_allergens`;
            }
            // Not read as "no one is allergic": the rows are as they were.
            expect(await allergenRows(scene.householdId)).toEqual(filed);
        });

        test("a condition that clears resolves its rows on the next load", async () => {
            const scene = await seedScene();
            await loadPage(scene);
            await getCtx()
                .sql`delete from public.fridge_items where id = ${scene.itemId}::uuid`;
            await loadPage(scene);
            expect(
                (await openRows(scene.householdId)).map((r) => r.kind),
            ).toEqual(["weigh_in_due"]);
        });

        test("a failing sync is logged and the page still loads", async () => {
            const scene = await seedScene();
            const { sql } = getCtx();
            // Take the table away: the sync cannot read or write.
            await sql`alter table public.notifications rename to notifications_away`;
            try {
                await loadPage(scene);
            } finally {
                await sql`alter table public.notifications_away rename to notifications`;
            }
            expect(web.api.output()).toContain("sync failed");
        });
    },
);
