// What the sign-in page says, and where a site sign-in returns to (Q42, Q53).
// Pure: no database, no api.
import { LOGIN_ERRORS } from "../copy/login.js";

// GoTrue's own words for a new login the api refused (apps/api accounts.py), so
// the page says what it said when the TS server signed people up.
const WEAK_PASSWORD = "Password should be at least 12 characters.";
const INVALID_EMAIL = "Unable to validate email address: invalid format";
const SESSION_EXPIRED = "That sign-in has expired; start again.";
const FIELDS_REQUIRED = "Enter your email or username and your password.";

/**
 * The line above Continue for the api's refusal `code` (`/login?error=<code>`).
 * The code is the only thing the redirect carries, so a crafted link can show
 * one of these lines and nothing else.
 */
export function loginErrorText(code: string): string {
    switch (code) {
        case "invalid_credentials":
        // Sign-up closed to this email reads as a wrong password, as before.
        case "signup_closed":
            return LOGIN_ERRORS.invalidCredentials;
        case "invite_required":
            return LOGIN_ERRORS.inviteRequired;
        case "invalid_invite":
            return LOGIN_ERRORS.invalidInvite;
        case "weak_password":
            return WEAK_PASSWORD;
        case "invalid_email":
            return INVALID_EMAIL;
        case "login_session_expired":
            return SESSION_EXPIRED;
        case "invalid_input":
            return FIELDS_REQUIRED;
        default:
            // rate_limited, sign_in_unavailable and anything new: never a wrong password.
            return LOGIN_ERRORS.signInUnavailable;
    }
}

/**
 * Where a site sign-in should come back to: the share page the visitor opened,
 * or the `next` it named. The api keeps only a safe `/share` path of it and
 * sends everything else to `/`.
 */
export function siteLoginNext(
    requestPath: string,
    next: string | undefined,
): string | null {
    const path = requestPath.split("?")[0] ?? "";
    if (path === "/share" || path === "/share/probe") return requestPath;
    const named = next?.trim();
    return named ? named : null;
}
