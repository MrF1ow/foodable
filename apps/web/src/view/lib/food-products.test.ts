import { test, expect } from "bun:test";
import { effectiveFood, newFood, type Food } from "./foods.js";

const HH = "hh-products";
const HH2 = "hh-other";
test("effectiveFood unions allergens without duplicates", () => {
    const plain: Food = {
        ...newFood({ householdId: HH, kind: "food", name: "X" }),
        allergens: ["milk", "egg"],
    };
    const usual: Food = {
        ...newFood({ householdId: HH, kind: "food", name: "Y" }),
        genericFoodId: plain.id,
        allergens: ["egg", "soy"],
    };
    const catalog = new Map([
        [plain.id, { ...plain, usualProductId: usual.id }],
        [usual.id, usual],
    ]);
    const eff = effectiveFood({ ...plain, usualProductId: usual.id }, catalog);
    expect(eff.allergens).toEqual(["milk", "egg", "soy"]);
});
test("effectiveFood ignores invalid usual", () => {
    const plain = newFood({ householdId: HH, kind: "food", name: "Eggs" });
    const missing = effectiveFood(
        { ...plain, usualProductId: crypto.randomUUID() },
        new Map([[plain.id, plain]]),
    );
    expect(missing.product).toBeNull();
    const archivedUsual = newFood({
        householdId: HH,
        kind: "food",
        name: "U",
    });
    archivedUsual.archivedAt = new Date().toISOString();
    const wrongPlain = newFood({
        householdId: HH,
        kind: "food",
        name: "Other",
    });
    const wrongLink = newFood({
        householdId: HH,
        kind: "food",
        name: "U2",
        genericFoodId: wrongPlain.id,
    });
    const cat = new Map([
        [plain.id, { ...plain, usualProductId: archivedUsual.id }],
        [archivedUsual.id, archivedUsual],
        [wrongLink.id, wrongLink],
    ]);
    expect(
        effectiveFood({ ...plain, usualProductId: archivedUsual.id }, cat)
            .product,
    ).toBeNull();
    expect(
        effectiveFood({ ...plain, usualProductId: wrongLink.id }, cat).product,
    ).toBeNull();
});

test("effectiveFood does not mutate inputs", () => {
    const plain = newFood({ householdId: HH, kind: "food", name: "Eggs" });
    const usual = newFood({
        householdId: HH,
        kind: "food",
        name: "U",
        genericFoodId: plain.id,
        calories: 1,
    });
    const plainCopy = { ...plain, usualProductId: usual.id };
    const allergensBefore = [...plain.allergens];
    const cat = new Map([
        [plain.id, plainCopy],
        [usual.id, usual],
    ]);
    effectiveFood(plainCopy, cat);
    expect(plain.allergens).toEqual(allergensBefore);
});
