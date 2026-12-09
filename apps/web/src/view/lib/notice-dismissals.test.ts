import { expect, test } from "bun:test";
import { normalizePairIds } from "./notice-dismissals.js";

test("normalizePairIds orders uuids", () => {
    const a = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb";
    const b = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa";
    expect(normalizePairIds(a, b)).toEqual({
        subjectId: b,
        relatedKey: a,
    });
});
