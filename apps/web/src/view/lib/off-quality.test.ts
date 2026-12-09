import { expect, test } from "bun:test";
import { additiveRisk } from "./additive-risk.js";

const FETCHED = "2026-11-07T12:00:00.000Z";
test("additiveRisk tiers", () => {
    expect(additiveRisk("en:e250")).toBe("high");
    expect(additiveRisk("en:e150c")).toBe("moderate");
    expect(additiveRisk("en:e129")).toBe("none");
    expect(additiveRisk("en:e330")).toBeNull();
    expect(additiveRisk("  EN:E250 ")).toBe("high");
});
