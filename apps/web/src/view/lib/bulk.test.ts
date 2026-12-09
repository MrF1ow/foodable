import { expect, test } from "bun:test";
import { BULK_MAX_IDS, BulkSelectionError, parseBulkIds } from "./bulk.js";

const HH = "hh-1";
const TODAY = "2026-11-13";

test("parseBulkIds keeps each uuid once and refuses anything else", () => {
    const a = crypto.randomUUID();
    const b = crypto.randomUUID();
    expect(parseBulkIds([a, b, a, ` ${b} `])).toEqual([a, b]);
    expect(parseBulkIds(a)).toEqual([a]);
    expect(() => parseBulkIds(undefined)).toThrow(BulkSelectionError);
    expect(() => parseBulkIds([])).toThrow(BulkSelectionError);
    expect(() => parseBulkIds([a, "not-a-uuid"])).toThrow(BulkSelectionError);
    expect(() => parseBulkIds([a, new File([], "x")])).toThrow(
        BulkSelectionError,
    );
    const many = Array.from({ length: BULK_MAX_IDS + 1 }, () =>
        crypto.randomUUID(),
    );
    expect(() => parseBulkIds(many)).toThrow(BulkSelectionError);
    expect(parseBulkIds(many.slice(0, BULK_MAX_IDS))).toHaveLength(
        BULK_MAX_IDS,
    );
});
const OWNER = { userId: "u1", isOwner: true };
const MEMBER = { userId: "u1", isOwner: false };
