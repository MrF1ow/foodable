// The generated half of the contract package: what `bun run contract:gen` wrote
// from the api's OpenAPI document. The typed client is what the web builds against,
// so a field the api answers has to be in it, and a field the api only adds has to
// stay optional on the rows a page loaded before the release still sends.

import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join } from "node:path";

type Schema = {
    required?: string[];
    properties: Record<string, { anyOf?: { type: string }[]; type?: string }>;
};

const document = JSON.parse(
    readFileSync(join(import.meta.dir, "..", "openapi.json"), "utf8"),
) as { components: { schemas: Record<string, Schema> } };
const schemas = document.components.schemas;

describe("the product score in the contract", () => {
    test("a food row and a food's detail carry the score and its label", () => {
        for (const name of ["FoodRow", "FoodDetailOut"]) {
            const props = schemas[name]!.properties;
            const kinds = props.score!.anyOf!.map((a) => a.type).sort();
            expect(kinds).toEqual(["integer", "null"]);
            expect(props.score_label!.type).toBe("string");
        }
    });

    test("a food row has them, and optional, so a row sent without them still reads", () => {
        const row = schemas.FoodRow!;
        expect(Object.keys(row.properties)).toContain("score");
        expect(Object.keys(row.properties)).toContain("score_label");
        expect(row.required ?? []).not.toContain("score");
        expect(row.required ?? []).not.toContain("score_label");
    });

    test("a food's detail always answers both", () => {
        const required = schemas.FoodDetailOut!.required ?? [];
        expect(required).toContain("score");
        expect(required).toContain("score_label");
    });
});
