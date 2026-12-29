// What a recipe sheet says when the api refuses a write.
import { describe, expect, test } from "bun:test";
import type { ApiProblem } from "@foodable/contract";
import { ApiCallError } from "../api.js";
import { refusalOf } from "./recipes.js";

function refused(status: number, code: string, detail: string | null) {
    const problem = {
        type: "about:blank",
        title: "Refused",
        status,
        code,
        detail,
    } as ApiProblem;
    return new ApiCallError(status, problem);
}

describe("refusalOf", () => {
    test("a food that needs its numbers (400) is the api's sentence, shown in the sheet", () => {
        expect(
            refusalOf(
                refused(400, "needs_macros", "Prawn needs its calories."),
            ),
        ).toEqual({ message: "Prawn needs its calories.", status: 400 });
        expect(refusalOf(refused(400, "needs_macros", null))).toEqual({
            message: "The food needs its calories and macros.",
            status: 400,
        });
    });

    test("any other 400 still reaches the app's failure page", () => {
        const other = refused(400, "invalid_input", "No.");
        expect(() => refusalOf(other)).toThrow(other);
    });

    test("a 422 stays the sheet's, a 403 stays a refusal by role", () => {
        expect(
            refusalOf(refused(422, "invalid_input", "Unknown recipe.")),
        ).toEqual({ message: "Unknown recipe.", status: 400 });
        expect(refusalOf(refused(403, "forbidden", "No."))).toEqual({
            message: "No.",
            status: 403,
        });
    });
});
