import { describe, expect, test } from "bun:test";
import { LOGIN_ERRORS } from "../copy/login.js";
import type { ViewerFlags } from "./lib/flags.js";
import { loginErrorText, siteLoginNext } from "./login.js";
import {
    alcoholUnit,
    hiddenNutrients,
    isHideableNutrient,
    profileTimezone,
    type ApiProfile,
} from "./profile.js";
import { viewerFlagsFromApi } from "./viewer-flags.js";
import { foodOf, type ApiFoodRow } from "./kitchen.js";

function profile(patch: Partial<ApiProfile> = {}): ApiProfile {
    return {
        hidden_nutrients: [],
        alcohol_tracking_enabled: false,
        preferred_drink_unit: null,
        timezone: null,
        ...patch,
    } as ApiProfile;
}

describe("the sign-in page's words", () => {
    test("a refused sign-up to a closed deploy reads as a wrong password", () => {
        expect(loginErrorText("signup_closed")).toBe(
            LOGIN_ERRORS.invalidCredentials,
        );
        expect(loginErrorText("invalid_credentials")).toBe(
            LOGIN_ERRORS.invalidCredentials,
        );
    });

    test("a code it does not know never reads as a wrong password", () => {
        for (const code of [
            "rate_limited",
            "sign_in_unavailable",
            "<b>x</b>",
        ]) {
            expect(loginErrorText(code)).toBe(LOGIN_ERRORS.signInUnavailable);
        }
    });

    test("a share page comes back to itself; anything else to what it named", () => {
        const share = "/share?url=https%3A%2F%2Fx.test";
        expect(siteLoginNext(share, "/settings")).toBe(share);
        expect(siteLoginNext("/share/probe?u=1", undefined)).toBeNull();
        expect(siteLoginNext("/settings", " /recipes ")).toBe("/recipes");
        expect(siteLoginNext("/settings", "  ")).toBeNull();
        expect(siteLoginNext("/settings", undefined)).toBeNull();
    });
});

describe("a person's settings as Settings reads them", () => {
    test("hidden nutrients come in Settings' order and only the hideable ones", () => {
        expect(
            hiddenNutrients(
                profile({
                    // An older row may hold a name Settings no longer hides.
                    hidden_nutrients: [
                        "caffeine",
                        "alcohol",
                        "fiber",
                    ] as unknown as ApiProfile["hidden_nutrients"],
                }),
            ),
        ).toEqual(["fiber", "caffeine"]);
        expect(isHideableNutrient("sugar")).toBe(true);
        expect(isHideableNutrient("alcohol")).toBe(false);
    });

    test("alcohol shows in the drink unit only with tracking on", () => {
        expect(alcoholUnit(profile())).toBeNull();
        expect(alcoholUnit(profile({ alcohol_tracking_enabled: true }))).toBe(
            "us",
        );
        expect(
            alcoholUnit(
                profile({
                    alcohol_tracking_enabled: true,
                    preferred_drink_unit: "uk",
                }),
            ),
        ).toBe("uk");
    });

    test("no zone, or a blank one, is UTC", () => {
        expect(profileTimezone(profile())).toBe("UTC");
        expect(profileTimezone(profile({ timezone: "  " }))).toBe("UTC");
        expect(profileTimezone(profile({ timezone: "Europe/Paris" }))).toBe(
            "Europe/Paris",
        );
    });
});

describe("the viewer's flags", () => {
    const base = {
        barcodeCamera: false,
        mcpShareLinks: false,
        recipeLinkReader: true,
    } as unknown as ViewerFlags;

    test("the api's ui flags win; a flag it does not send keeps the TS value", () => {
        const flags = viewerFlagsFromApi(
            { "mcp-share-links": true, "barcode-camera": true },
            base,
        ) as unknown as Record<string, boolean>;
        expect(flags.mcpShareLinks).toBe(true);
        expect(flags.barcodeCamera).toBe(true);
        expect(flags.recipeLinkReader).toBe(true);
    });

    test("an api flag that is off turns the TS value off", () => {
        const flags = viewerFlagsFromApi({ "mcp-share-links": false }, {
            ...base,
            mcpShareLinks: true,
        } as ViewerFlags);
        expect(flags.mcpShareLinks).toBe(false);
    });
});

describe("a catalog row's badge as the api sent it", () => {
    function row(patch: Record<string, unknown>): ApiFoodRow {
        return {
            id: "f1",
            household_id: "h1",
            kind: "food",
            name: "Milk",
            normalized_name: "milk",
            default_unit: "g",
            allergens: [],
            restock_paused: false,
            restock_when_low: false,
            created_at: "2026-01-01T00:00:00.000Z",
            updated_at: "2026-01-01T00:00:00.000Z",
            off_quality: null,
            ...patch,
        } as unknown as ApiFoodRow;
    }

    test("the score and its label are copied, never worked out from the quality", () => {
        // Quality that would score well on its own: the page still draws the
        // api's 43, which is the plain food's usual product's.
        const food = foodOf(
            row({
                score: 43,
                score_label: "middling",
                off_quality: {
                    nutriscore_grade: "a",
                    nova_group: 1,
                    ecoscore_grade: "a",
                    additives: [],
                    fetched_at: "2026-01-01T00:00:00.000Z",
                },
            }),
        );
        expect(food.score).toBe(43);
        expect(food.scoreLabel).toBe("middling");
    });

    test("a row the api sent no score on has none, and no label to read as not enough data", () => {
        const food = foodOf(row({}));
        expect(food.score).toBeNull();
        expect(food.scoreLabel).toBeNull();
    });
});
