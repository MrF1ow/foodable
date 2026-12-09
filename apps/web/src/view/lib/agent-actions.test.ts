import { describe, expect, test } from "bun:test";

describe("the module's comments", () => {
    test("carry no plan or phase wording", async () => {
        // Imported as text, so the sibling module is checked whenever it is.
        const source = (await import("./agent-actions.ts", {
            with: { type: "text" },
        })) as unknown as { default: string };
        expect(source.default.length).toBeGreaterThan(1000);
        expect(source.default).not.toMatch(/\bphase\b|\bplan\b/i);
    });
});
