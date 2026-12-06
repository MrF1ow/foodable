import { describe, expect, test } from "bun:test";
import { duplicatePairs, looseFoodKey, newFood, type Food } from "./foods.js";

const HH = "hh-dup";
const HH2 = "hh-dup-2";

function refMap(entries: { id: string; count: number }[]): Map<string, number> {
    return new Map(entries.map((e) => [e.id, e.count]));
}

function withUniqueNorm(f: Food): Food {
    return {
        ...f,
        normalizedName: `${looseFoodKey(f.name)}-${crypto.randomUUID().slice(0, 8)}`,
    };
}
describe("duplicatePairs", () => {
    test("keep choice: refs, createdAt, id", () => {
        const mk = (id: string, name: string, createdAt: string): Food => ({
            ...newFood({ householdId: HH, kind: "food", name }),
            id,
            normalizedName: `${looseFoodKey(name)}-${id}`,
            createdAt,
            updatedAt: createdAt,
        });

        const foods: Food[] = [
            mk("a", "Salt", "2026-02-01T00:00:00.000Z"),
            mk("b", "salt", "2026-01-01T00:00:00.000Z"),
        ];
        const refs = refMap([
            { id: "a", count: 1 },
            { id: "b", count: 3 },
        ]);
        const { merges } = duplicatePairs(foods, refs);
        expect(merges[0]!.keep.id).toBe("b");
        expect(merges[0]!.reason).toContain("more references");

        const foods2: Food[] = [
            mk("c", "Pepper", "2026-01-02T00:00:00.000Z"),
            mk("d", "pepper", "2026-03-04T00:00:00.000Z"),
        ];
        const refs2 = refMap([
            { id: "c", count: 2 },
            { id: "d", count: 2 },
        ]);
        const r2 = duplicatePairs(foods2, refs2);
        expect(r2.merges[0]!.keep.id).toBe("c");
        expect(r2.merges[0]!.reason).toBe(
            "same references, older (2026-01-02 vs 2026-03-04)",
        );

        const foodsSameDay: Food[] = [
            mk("g", "Cocoa", "2026-06-01T10:00:00.000Z"),
            mk("h", "cocoa", "2026-06-01T12:00:00.000Z"),
        ];
        const rSameDay = duplicatePairs(
            foodsSameDay,
            refMap([
                { id: "g", count: 1 },
                { id: "h", count: 1 },
            ]),
        );
        expect(rSameDay.merges[0]!.keep.id).toBe("g");
        expect(rSameDay.merges[0]!.reason).toBe(
            "same references, older (2026-06-01T10:00:00.000Z vs 2026-06-01T12:00:00.000Z)",
        );

        const foods3: Food[] = [
            mk("e", "Mint", "2026-01-01T00:00:00.000Z"),
            mk("f", "mint", "2026-01-01T00:00:00.000Z"),
        ];
        const refs3 = refMap([
            { id: "e", count: 1 },
            { id: "f", count: 1 },
        ]);
        const r3 = duplicatePairs(foods3, refs3);
        expect(r3.merges[0]!.keep.id).toBe("e");
        expect(r3.merges[0]!.reason).toContain("lower id");
    });
});
