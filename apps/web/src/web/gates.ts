// The gate pages (create household, no household yet, not allowed, not found):
// the Brand hero and one column, no app bar (docs/agents/web-app.md). Pure.
import type { HouseholdMember } from "../view/lib/household.js";
import { renderGatePage, type ThemePref } from "./shell.js";
import {
    createHouseholdGate,
    noHouseholdGate,
    notAllowedGate,
    notFoundGate,
    unavailableGate,
} from "./pages/v2/gate.js";

/** The 403 for a person with no household: Log out is their way out. */
export function forbiddenDashboardHtml(theme: ThemePref = "system"): string {
    return renderGatePage("Household", noHouseholdGate(), theme);
}

/** The 403 for someone who is in the household but may not do this: they go
 * back to Today and stay signed in. */
export function notAllowedHtml(
    message?: string,
    theme: ThemePref = "system",
): string {
    return renderGatePage("Not allowed", notAllowedGate(message), theme);
}

/** The right 403 for a refusal: no household for a person without one, Not
 * allowed for a member. */
export function refusalHtml(
    member: HouseholdMember | null | undefined,
    message?: string,
    theme: ThemePref = "system",
): string {
    return member == null
        ? forbiddenDashboardHtml(theme)
        : notAllowedHtml(message, theme);
}

export function createHouseholdFormHtml(
    error?: string,
    theme: ThemePref = "system",
): string {
    return renderGatePage(
        "Create household",
        createHouseholdGate(error),
        theme,
    );
}

/** A page, store or pair that is not there: 404 at the call site. */
export function notFoundHtml(what = "Page", theme: ThemePref = "system") {
    return renderGatePage("Not found", notFoundGate(what), theme);
}

/** The app's error page: the api failed or did not answer in time (5xx at the call site). */
export function unavailableHtml(theme: ThemePref = "system") {
    return renderGatePage("Something went wrong", unavailableGate(), theme);
}
