// What a log sheet says when the api refuses a write: the api's sentence for
// its own rules, the sheet's own words for a field the request check refused.
import { describe, expect, test } from "bun:test";
import type { ApiProblem } from "@foodable/contract";
import { ApiCallError } from "../api.js";
import { logRefusal } from "./log.js";
import { editRefusal } from "./today-meals.js";

const FALLBACK = "Could not log this meal.";

function refused(
    status: number,
    detail: string | null,
    errors?: { path: string; message: string }[],
): ApiCallError {
    const problem = {
        type: "about:blank",
        title: "Invalid input",
        status,
        code: "invalid_input",
        detail,
        ...(errors ? { errors } : {}),
    } as ApiProblem;
    return new ApiCallError(status, problem);
}

describe("logRefusal", () => {
    test("a field the api's request check refused shows the sheet's own words", () => {
        const nul = refused(
            422,
            "body.description: Text cannot hold a NUL character",
            [
                {
                    path: "body.description",
                    message: "Text cannot hold a NUL character",
                },
            ],
        );
        expect(logRefusal(nul, FALLBACK)).toBe(FALLBACK);
        const query = refused(422, "query.date: Input should be a valid date", [
            { path: "query.date", message: "Input should be a valid date" },
        ]);
        expect(logRefusal(query, "Could not log water.")).toBe(
            "Could not log water.",
        );
    });

    test("a refusal by the api's own rules shows the api's sentence", () => {
        const implausible = refused(
            422,
            "30 lb is outside the plausible body-weight range (20–500 kg / 44–1102 lb).",
        );
        expect(logRefusal(implausible, "Could not log weight.")).toBe(
            "30 lb is outside the plausible body-weight range (20–500 kg / 44–1102 lb).",
        );
        const listed = refused(422, null, [
            { path: "", message: "Enter an amount greater than zero." },
        ]);
        expect(logRefusal(listed, FALLBACK)).toBe(
            "Enter an amount greater than zero.",
        );
        expect(logRefusal(refused(409, "Already logged."), FALLBACK)).toBe(
            "Already logged.",
        );
    });

    test("a failure that is not a refusal goes on to the app's handler", () => {
        expect(() => logRefusal(refused(500, "boom"), FALLBACK)).toThrow(
            ApiCallError,
        );
    });
});

describe("editRefusal (the meal edit sheet)", () => {
    test("a NUL in the hidden date field shows the sheet's own words, not the api's", () => {
        const nul = refused(
            422,
            "body.date: Text cannot hold a NUL character",
            [
                {
                    path: "body.date",
                    message: "Text cannot hold a NUL character",
                },
            ],
        );
        expect(editRefusal(nul)).toBe("Could not save this meal.");
    });

    test("the api's own refusal and a twin meal keep the api's sentence", () => {
        expect(
            editRefusal(
                refused(
                    409,
                    "Someone else changed this at the same time. Try again.",
                ),
            ),
        ).toBe("Someone else changed this at the same time. Try again.");
        expect(
            editRefusal(refused(422, "Enter an amount greater than zero.")),
        ).toBe("Enter an amount greater than zero.");
        expect(editRefusal(refused(500, "boom"))).toBeNull();
    });
});
