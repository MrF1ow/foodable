import { test, expect } from "bun:test";
import { newFood, similarFoods } from "./foods.js";

const HH = "hh-similar";

function offLookup() {
    return async () => null;
}

test("similarFoods egg matches Eggs by same_words", () => {
    const foods = [newFood({ householdId: HH, kind: "food", name: "Eggs" })];
    const hits = similarFoods("egg", foods, new Map(), { kind: "food" });
    expect(hits).toHaveLength(1);
    expect(hits[0]!.food.name).toBe("Eggs");
    expect(hits[0]!.why).toBe("same_words");
});

test("similarFoods green onion matches Green onions", () => {
    const foods = [
        newFood({ householdId: HH, kind: "food", name: "Green onions" }),
    ];
    const hits = similarFoods("green onion", foods, new Map(), {
        kind: "food",
    });
    expect(hits[0]?.why).toBe("same_words");
});

test("similarFoods chicken egg uses contains_words", () => {
    const foods = [newFood({ householdId: HH, kind: "food", name: "Eggs" })];
    const hits = similarFoods("chicken egg", foods, new Map(), {
        kind: "food",
    });
    expect(hits.some((h) => h.why === "contains_words")).toBe(true);
});

test("similarFoods branded skips contains_words", () => {
    const foods = [newFood({ householdId: HH, kind: "food", name: "Eggs" })];
    const hits = similarFoods("chicken egg", foods, new Map(), {
        kind: "food",
        branded: true,
    });
    expect(hits.every((h) => h.why !== "contains_words")).toBe(true);
});

test("similarFoods different kind never suggested", () => {
    const foods = [newFood({ householdId: HH, kind: "supply", name: "Eggs" })];
    expect(similarFoods("egg", foods, new Map(), { kind: "food" })).toEqual([]);
});
test("similarFoods caps at three", () => {
    const foods = ["Egg foo", "Egg bar", "Egg baz", "Egg qux"].map((name) =>
        newFood({ householdId: HH, kind: "food", name }),
    );
    const hits = similarFoods("egg", foods, new Map(), { kind: "food" });
    expect(hits.length).toBeLessThanOrEqual(3);
});
test("similarFoods rule order same_words before contains_words before word_match", () => {
    const eggs = newFood({ householdId: HH, kind: "food", name: "Eggs" });
    const eggWhites = newFood({
        householdId: HH,
        kind: "food",
        name: "Egg whites",
    });
    const hits = similarFoods("chicken egg", [eggs, eggWhites], new Map(), {
        kind: "food",
    });
    const why = hits.map((h) => h.why);
    const sameIdx = why.indexOf("same_words");
    const containsIdx = why.indexOf("contains_words");
    const wordIdx = why.indexOf("word_match");
    if (sameIdx >= 0 && containsIdx >= 0)
        expect(sameIdx).toBeLessThan(containsIdx);
    if (containsIdx >= 0 && wordIdx >= 0) {
        expect(containsIdx).toBeLessThan(wordIdx);
    }
    expect(hits[0]!.food.name).toBe("Eggs");
});
