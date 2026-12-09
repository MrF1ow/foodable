import { describe, expect, test } from "bun:test";
import { looksLikeSharedRecipeLink } from "./sharing-source.js";

const TOKEN = "A".repeat(43);

// ---------- reading: the fetch and the document ----------

describe("looksLikeSharedRecipeLink", () => {
    test("a link whose path is /s/<token> or /s/<token>.json is a share link, on any host", () => {
        for (const raw of [
            `https://kitchen.example/s/${TOKEN}`,
            ` https://kitchen.example/s/${TOKEN}.json `,
            `http://kitchen.example/s/${TOKEN}`,
            `https://127.0.0.1/s/${TOKEN}`,
            `https://kitchen.example/s/${TOKEN}?x=1#y`,
        ]) {
            expect(looksLikeSharedRecipeLink(raw)).toBe(true);
        }
    });

    test("an ordinary recipe link, other paths, short tokens and non-links are not", () => {
        for (const raw of [
            "https://www.seriouseats.com/pan-seared-salmon",
            "https://kitchen.example/s/short",
            `https://kitchen.example/shop/${TOKEN}`,
            `https://kitchen.example/s/${TOKEN}/more`,
            "",
            "pasta",
            '{"version":1}',
        ]) {
            expect(looksLikeSharedRecipeLink(raw)).toBe(false);
        }
    });
});
