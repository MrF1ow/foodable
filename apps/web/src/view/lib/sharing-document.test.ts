import { describe, expect, test } from "bun:test";

import type { Recipe, RecipeIngredient } from "./recipes.js";
import {
    parseShareDocument,
    SHARE_DOCUMENT_MAX_BYTES,
    ShareDocumentError,
} from "./sharing-document.js";

describe("parseShareDocument", () => {
    test("not JSON, not an object, and oversize text are refused", () => {
        expect(() => parseShareDocument("{nope")).toThrow(ShareDocumentError);
        expect(() => parseShareDocument("[]")).toThrow(ShareDocumentError);
        expect(() => parseShareDocument("null")).toThrow(ShareDocumentError);
        expect(() =>
            parseShareDocument(" ".repeat(SHARE_DOCUMENT_MAX_BYTES + 1)),
        ).toThrow(/too large/i);
    });
});
