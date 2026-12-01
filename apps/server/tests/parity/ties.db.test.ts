// Q75: a batch's rows share one created_at, and readers order by created_at,
// id, so the order a household sees depends on the ids. With the id seam the
// ids are the same in every recording, and so is the order.
import { afterEach, beforeEach, expect, test } from "bun:test";
import { setFallbackActorForTests } from "../../src/db/actor.js";
import { liveNotificationsStore } from "../../src/db/notifications.js";
import { setSqlForTests } from "../../src/db/sql.js";
import { seedHousehold, seedMember } from "../../src/db/testing/fixtures.js";
import { describeDb } from "../../src/db/testing/pg.js";
import { findPgBin } from "../../src/db/testing/pg-temp.js";
import { PARITY_NOW_ENV } from "../../src/domain/clock.js";
import {
    PARITY_IDS_ENV,
    PARITY_ID_NAMESPACE,
    setParityCall,
    uuid5,
} from "../../src/domain/ids.js";
import { fanOutEvent } from "../../src/domain/notifications.js";

const pgAvailable = await findPgBin();

const saved = {
    now: process.env[PARITY_NOW_ENV],
    ids: process.env[PARITY_IDS_ENV],
};
beforeEach(() => {
    process.env[PARITY_NOW_ENV] = "2026-11-30T14:00:00.000Z";
    process.env[PARITY_IDS_ENV] = "1";
});
afterEach(() => {
    for (const [key, value] of [
        [PARITY_NOW_ENV, saved.now],
        [PARITY_IDS_ENV, saved.ids],
    ] as const) {
        if (value === undefined) delete process.env[key];
        else process.env[key] = value;
    }
    setParityCall(0);
    setSqlForTests(null);
});

describeDb(
    pgAvailable !== null,
    "same-instant notifications",
    (getCtx) => {
        test("five written in one instant list in one order across four recordings", async () => {
            const { sql, truncateAll } = getCtx();
            const orders: string[][] = [];
            const created: string[][] = [];
            for (let recording = 0; recording < 4; recording++) {
                await truncateAll();
                setSqlForTests(sql);
                const owner = await seedHousehold(sql);
                const members = [owner.userId];
                for (let i = 0; i < 4; i++) {
                    members.push(await seedMember(sql, owner.householdId));
                }
                setFallbackActorForTests({
                    kind: "user",
                    userId: owner.userId,
                    householdId: owner.householdId,
                });
                // One call of the recorder: its ids are <call>#0, <call>#1, …
                setParityCall(7);
                const { now } = await import("../../src/domain/clock.js");
                const rows = fanOutEvent({
                    householdId: owner.householdId,
                    event: {
                        kind: "recipe_changes",
                        subjectKind: "recipe",
                        subjectId: uuid5(PARITY_ID_NAMESPACE, "a-recipe"),
                        payload: { recipeName: "Beef chili" },
                    },
                    actorUserId: null,
                    members: members.map((userId) => ({
                        userId,
                        role: "member" as const,
                    })),
                    // Event notifications are off until a person turns them on.
                    prefs: members.map((userId) => ({
                        householdId: owner.householdId,
                        userId,
                        kind: "recipe_changes" as const,
                        enabled: true,
                        updatedAt: now().toISOString(),
                    })),
                    now: now(),
                });
                expect(rows).toHaveLength(5);
                await liveNotificationsStore().insertMany(rows);
                const listed = await liveNotificationsStore().listForHousehold(
                    owner.householdId,
                );
                expect(listed).toHaveLength(5);
                // All five carry the one frozen instant: only the id breaks the tie.
                expect(new Set(listed.map((r) => r.createdAt)).size).toBe(1);
                orders.push(listed.map((r) => r.id));
                created.push(rows.map((r) => r.id));
            }
            // The ids a recording makes are the seam's, whoever the members are...
            for (const ids of created) expect(ids).toEqual(created[0]!);
            // ...so every recording lists the five in the same order.
            for (const order of orders) expect(order).toEqual(orders[0]!);
            // The rows share a created_at, so that order is id order.
            expect(orders[0]).toEqual([...orders[0]!].sort());
            // And it is the seam's ids: the event id is the call's first (7#0),
            // the five rows take 7#1 … 7#5.
            expect(new Set(orders[0])).toEqual(
                new Set(
                    [1, 2, 3, 4, 5].map((n) =>
                        uuid5(PARITY_ID_NAMESPACE, `7#${n}`),
                    ),
                ),
            );
        });
    },
    { actor: null },
);
