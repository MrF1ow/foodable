// The Today meal routes' calls to the api: Delete this and later forwards its
// scope, a plain delete sends none, and the edit sheet sends no day (a meal
// stays on its day; the api reads the time on the meal's own day).
import { afterEach, describe, expect, test } from "bun:test";
import {
    fakeApi,
    problem,
    testSessionCookie,
} from "../../test-support/fake-api.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../index.js");

const ALICE = "11111111-1111-4111-8111-111111111111";
const HOUSEHOLD = { id: "33333333-3333-4333-8333-333333333333", name: "Home" };
const MEAL = "44444444-4444-4444-8444-444444444444";

afterEach(() => {
    fakeApi.reset();
});

function signedIn() {
    fakeApi.person(ALICE, {
        displayName: "Alice",
        household: HOUSEHOLD,
        role: "owner",
    });
}

async function post(path: string, fields: Record<string, string>) {
    return app.request(`http://test${path}`, {
        method: "POST",
        headers: {
            cookie: testSessionCookie(ALICE),
            "content-type": "application/x-www-form-urlencoded",
            origin: "http://localhost",
        },
        body: new URLSearchParams(fields).toString(),
    });
}

describe("POST /meals/:id/delete", () => {
    test("Delete this and later asks the api for the following scope", async () => {
        signedIn();
        const asked: string[] = [];
        fakeApi.on("DELETE", "/api/v1/nutrition/meals/{id}", (req) => {
            asked.push(req.query.get("scope") ?? "(none)");
            return {
                json: { deleted: 3, meal_ids: ["m1", "m2", "m3"] },
            };
        });
        const res = await post(`/meals/${MEAL}/delete`, {
            return_to: "/?date=2027-01-07",
            scope: "following",
        });
        expect(res.status).toBe(303);
        expect(res.headers.get("location")).toBe("/?date=2027-01-07");
        expect(asked).toEqual(["following"]);
    });

    test("a plain delete sends no scope and the api's 204 is enough", async () => {
        signedIn();
        const asked: string[] = [];
        fakeApi.on("DELETE", "/api/v1/nutrition/meals/{id}", (req) => {
            asked.push(req.query.get("scope") ?? "(none)");
            return { status: 204 };
        });
        const res = await post(`/meals/${MEAL}/delete`, { return_to: "/" });
        expect(res.status).toBe(303);
        expect(asked).toEqual(["(none)"]);
    });

    test("any other scope is forwarded as typed, and the api's refusal is the answer", async () => {
        signedIn();
        const asked: string[] = [];
        fakeApi.on("DELETE", "/api/v1/nutrition/meals/{id}", (req) => {
            asked.push(req.query.get("scope") ?? "(none)");
            return problem(
                422,
                "invalid_input",
                "scope must be one or following.",
            );
        });
        const res = await post(`/meals/${MEAL}/delete`, {
            return_to: "/",
            scope: "all",
        });
        expect(asked).toEqual(["all"]);
        expect(res.status).toBe(400);
    });
});

describe("POST /meals/:id/edit", () => {
    test("the sheet's day is not sent: the api keeps the meal on its own day", async () => {
        signedIn();
        const sent: unknown[] = [];
        fakeApi.on("POST", "/api/v1/nutrition/meals/{id}/sheet-edit", (req) => {
            sent.push(req.body);
            return { json: { id: MEAL } };
        });
        const res = await post(`/meals/${MEAL}/edit`, {
            return_to: "/?date=2027-01-07",
            date: "2027-01-07",
            meal_type: "lunch",
            logged_time: "12:30",
            servings: "2",
        });
        expect(res.status).toBe(303);
        expect(sent).toEqual([
            {
                meal_type: "lunch",
                logged_time: "12:30",
                item_amounts: {},
                servings: "2",
            },
        ]);
    });
});
