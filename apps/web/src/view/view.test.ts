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
        expect(siteLoginNext("/share/probe?u=1", undefined)).toBe(
            "/share/probe?u=1",
        );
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
