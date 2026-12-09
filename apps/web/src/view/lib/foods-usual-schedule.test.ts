import { describe, expect, test } from "bun:test";
import {
    mergedFoodFields,
    newFood,
    NO_USUAL_SCHEDULE,
    usualLowLevel,
    type Food,
    type UsualScheduleFields,
} from "./foods.js";

const HH = "hh-schedule";

/** Every schedule field set to something other than its default. */
const SCHEDULED: UsualScheduleFields = {
    restockSchedule: "every_n_weeks",
    restockEveryWeeks: 3,
    restockPaused: true,
    restockWhenLow: true,
    restockLowLevel: 6,
    lastRestockedOn: "2026-11-02",
};

function scheduleOf(food: Food): UsualScheduleFields {
    return {
        restockSchedule: food.restockSchedule,
        restockEveryWeeks: food.restockEveryWeeks,
        restockPaused: food.restockPaused,
        restockWhenLow: food.restockWhenLow,
        restockLowLevel: food.restockLowLevel,
        lastRestockedOn: food.lastRestockedOn,
    };
}
describe("a new food has no schedule", () => {
    test("newFood defaults every field", () => {
        const food = newFood({ householdId: HH, kind: "food", name: "Milk" });
        expect(scheduleOf(food)).toEqual(NO_USUAL_SCHEDULE);
    });

    test("newFood carries a schedule it is given", () => {
        const food = newFood({
            householdId: HH,
            kind: "food",
            name: "Milk",
            ...SCHEDULED,
        });
        expect(scheduleOf(food)).toEqual(SCHEDULED);
    });
});

describe("merging foods keeps the schedule that exists", () => {
    test("a dropped low level is not borrowed when the kept food measures in its own unit", () => {
        const keep = newFood({
            householdId: HH,
            kind: "food",
            name: "Milk",
            usualAmount: { amount: 2000, unit: "ml" },
        });
        const drop = newFood({
            householdId: HH,
            kind: "food",
            name: "Milks",
            usualAmount: { amount: 4, unit: "each" },
            restockLowLevel: 1,
        });
        expect(mergedFoodFields(keep, drop).restockLowLevel).toBeNull();
    });
});

describe("usualLowLevel", () => {
    test("the household's own level wins, even zero", () => {
        expect(
            usualLowLevel({
                restockLowLevel: 6,
                usualAmount: { amount: 24, unit: "each" },
            }),
        ).toBe(6);
        expect(
            usualLowLevel({
                restockLowLevel: 0,
                usualAmount: { amount: 24, unit: "each" },
            }),
        ).toBe(0);
    });

    test("defaults to a quarter of the usual amount, computed rather than stored", () => {
        expect(
            usualLowLevel({
                restockLowLevel: null,
                usualAmount: { amount: 24, unit: "each" },
            }),
        ).toBe(6);
        expect(
            usualLowLevel({
                restockLowLevel: null,
                usualAmount: { amount: 2, unit: "l" },
            }),
        ).toBe(0.5);
    });

    test("is unknown with neither a level nor a usual amount", () => {
        expect(
            usualLowLevel({ restockLowLevel: null, usualAmount: null }),
        ).toBeNull();
    });
});
