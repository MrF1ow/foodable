// What a recipe sheet says when the api refuses a write.
import { afterEach, describe, expect, test } from "bun:test";
import type { ApiProblem } from "@foodable/contract";
import { ApiCallError } from "../api.js";
import {
    fakeApi,
    problem,
    testSessionCookie,
} from "../../test-support/fake-api.js";
import { encodeGroceryPick } from "../../view/recipes.js";
import {
    decodeToastFlash,
    readToastCookie,
    TOAST_COOKIE,
} from "../components/toast.js";
import { refusalOf } from "./recipes.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../index.js");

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

describe("POST /recipes/:id/log/add-missing", () => {
    const ALICE = "11111111-1111-4111-8111-111111111111";
    const HOUSEHOLD = {
        id: "33333333-3333-4333-8333-333333333333",
        name: "Home",
    };
    const RECIPE = "55555555-5555-4555-8555-555555555555";
    const GARLIC = "7b1c9d2e-0000-4000-8000-000000000001";
    const EGGS = "7b1c9d2e-0000-4000-8000-000000000003";
    const ADD = "/api/v1/recipes/missing-foods/grocery";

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

    async function post(fields: [string, string][]) {
        const res = await app.request(
            `http://test/recipes/${RECIPE}/log/add-missing`,
            {
                method: "POST",
                headers: {
                    cookie: testSessionCookie(ALICE),
                    "content-type": "application/x-www-form-urlencoded",
                    origin: "http://localhost",
                },
                body: new URLSearchParams(fields).toString(),
            },
        );
        const cookie = res.headers
            .getSetCookie()
            .map((h) => h.split(";")[0] ?? "")
            .find((h) => h.startsWith(`${TOAST_COOKIE}=`));
        return {
            status: res.status,
            location: res.headers.get("location"),
            toast: cookie
                ? decodeToastFlash(readToastCookie(cookie) ?? "")
                : null,
            outcome: res.headers
                .getSetCookie()
                .find((h) => h.startsWith("foodable_grocery_outcome=")),
        };
    }

    const garlic = encodeGroceryPick({
        foodId: GARLIC,
        amount: 2,
        unit: "cloves",
        ticked: true,
        name: "Garlic",
    });
    const eggs = encodeGroceryPick({
        foodId: EGGS,
        amount: 4,
        unit: "each",
        ticked: false,
        name: "Eggs",
    });
    const sheet = (...picks: string[]): [string, string][] => [
        ["from", "2026-11-11"],
        ["to", "2026-11-13"],
        ["log_key", "k9"],
        ["submit_key", "sheet-1"],
        ...picks.map((p): [string, string] => ["pick", p]),
    ];
    const answer = (over: Record<string, unknown> = {}) => ({
        json: {
            missing: 1,
            added: [],
            on_list: [],
            unknown: [],
            skipped: [],
            raised: [],
            repeated: false,
            not_added: [],
            ...over,
        },
    });
    const line = (food_id: string, display_name: string) => ({
        line_id: "l1",
        food_id,
        display_name,
        amount: 2,
        unit: "cloves",
        store_id: null,
        note: null,
    });

    test("each ticked row goes to the api with the key; a ticked one adds what is missing, one the person ticked adds what it shows", async () => {
        signedIn();
        const sent: unknown[] = [];
        fakeApi.on("POST", ADD, (req) => {
            sent.push(req.body);
            return answer({ added: [line(GARLIC, "Garlic")] });
        });
        const res = await post(sheet(garlic, eggs));
        expect(sent).toEqual([
            {
                from: "2026-11-11",
                to: "2026-11-13",
                food_ids: [GARLIC, EGGS],
                recipe_id: RECIPE,
                submit_key: "sheet-1",
                picks: [
                    { food_id: GARLIC, amount: 2, unit: "cloves", more: false },
                    { food_id: EGGS, amount: 4, unit: "each", more: true },
                ],
            },
        ]);
        // Back on the same days and log, with what was added.
        expect(res.status).toBe(303);
        expect(res.location).toBe(
            `/recipes/${RECIPE}?logged=2026-11-11&logged_through=2026-11-13&log_key=k9`,
        );
        // Said on the page's Logged line, once and on this recipe; no toast.
        expect(res.toast).toBeNull();
        expect(res.outcome).toBe(
            `foodable_grocery_outcome=0.; Max-Age=60; Path=/recipes/${RECIPE}; HttpOnly; SameSite=Lax`,
        );
    });

    test("a repeated send names what it ticked beyond the first one as not added", async () => {
        signedIn();
        fakeApi.on("POST", ADD, () =>
            answer({
                repeated: true,
                added: [line(GARLIC, "Garlic")],
                not_added: [
                    { food_id: EGGS, display_name: "Eggs", unit: "each" },
                ],
            }),
        );
        const res = await post(sheet(garlic, eggs));
        expect(res.toast).toBeNull();
        expect(res.outcome).toStartWith("foodable_grocery_outcome=1.Eggs;");
    });

    test("an older api's answer, without the newer fields, still says what was added", async () => {
        signedIn();
        fakeApi.on("POST", ADD, () => ({
            json: {
                missing: 0,
                added: [line(GARLIC, "Garlic")],
                on_list: [],
                unknown: [],
                skipped: [],
            },
        }));
        const res = await post(sheet(garlic));
        expect(res.status).toBe(303);
        expect(res.outcome).toStartWith("foodable_grocery_outcome=0.;");
    });

    test("nothing ticked says so and calls no api", async () => {
        signedIn();
        const res = await post(sheet());
        expect(fakeApi.calls.filter((c) => c.path === ADD)).toHaveLength(0);
        expect(res.status).toBe(303);
        expect(res.location).toBe(
            `/recipes/${RECIPE}?logged=2026-11-11&logged_through=2026-11-13&log_key=k9`,
        );
        expect(res.toast?.key).toBe("missing.sheet.none");
    });

    test("a refusal such as no store shows as it always did, on the same days", async () => {
        signedIn();
        fakeApi.on("POST", ADD, () =>
            problem(422, "invalid_input", "Add a store first."),
        );
        const res = await post(sheet(garlic));
        expect(res.status).toBe(303);
        expect(res.location).toContain("logged=2026-11-11");
        expect(res.toast).toEqual({
            key: "missing.notice",
            params: { message: "Add a store first." },
        });
    });

    test("an old open page's post, with no key, sends only the foods it names", async () => {
        signedIn();
        const sent: unknown[] = [];
        fakeApi.on("POST", ADD, (req) => {
            sent.push(req.body);
            return answer({ added: [line(GARLIC, "Garlic")] });
        });
        const res = await post([
            ["from", "2026-11-11"],
            ["to", "2026-11-11"],
            ["food_ids[]", GARLIC],
        ]);
        expect(sent).toEqual([
            { from: "2026-11-11", to: "2026-11-11", food_ids: [GARLIC] },
        ]);
        expect(res.status).toBe(303);
        expect(res.location).toBe(`/recipes/${RECIPE}`);
    });

    test("days and a key that are not what the sheet writes never reach the address", async () => {
        signedIn();
        fakeApi.on("POST", ADD, () =>
            answer({ added: [line(GARLIC, "Garlic")] }),
        );
        const odd = await post([
            ["from", "//evil.example"],
            ["to", "x"],
            ["log_key", "a b"],
            ["submit_key", "sheet-1"],
            ["pick", garlic],
        ]);
        expect(odd.location).toBe(`/recipes/${RECIPE}`);
        const key = await post([
            ["from", "2026-11-11"],
            ["to", "2026-11-11"],
            ["log_key", `k/../${"z".repeat(100)}`],
            ["submit_key", "sheet-1"],
            ["pick", garlic],
        ]);
        expect(key.location).toBe(
            `/recipes/${RECIPE}?logged=2026-11-11&log_key=k${"z".repeat(63)}`,
        );
    });
});
