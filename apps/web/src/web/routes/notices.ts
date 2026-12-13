/**
 * The one-tap notices of the new app: acting on a usual running low or on what
 * a recipe meal is missing, and dismissing for the household a notice the
 * inbox does not carry (what the recipe meals are missing). Both routes only adapt: the
 * api looks the notice up again for this household and does nothing for one
 * that is no longer open. Opening the weigh-in sheet needs no route (the sheet
 * is on the page).
 */
import { Hono } from "hono";
import { NOTICE_CODES, type NoticeCode } from "../../view/lib/notices.js";
import { ApiCallError, unwrap, webApi } from "../api.js";
import { redirectWithToast } from "../components/toast.js";
import { formText } from "../form.js";
import { requireMember } from "../middleware.js";

/** The pages an action or a dismissal may send the person back to. */
export const NOTICE_BACK_PATHS = [
    "/",
    "/kitchen/usuals",
    "/kitchen/fridge",
    "/recipes",
] as const;
export type NoticeBack =
    (typeof NOTICE_BACK_PATHS)[number] | `/?date=${string}`;

/**
 * A path from a form, if it is one of ours; never an address taken from the
 * request. Today may carry the day it is showing (`/?date=YYYY-MM-DD`, a real
 * calendar date and nothing else), so acting from another day returns there.
 */
export function parseNoticeBack(value: string | undefined): NoticeBack {
    const known = NOTICE_BACK_PATHS.find((path) => path === value);
    if (known) return known;
    const day = /^\/\?date=(\d{4}-\d{2}-\d{2})$/.exec(value ?? "")?.[1];
    return day && isCalendarDate(day) ? `/?date=${day}` : "/";
}

function isCalendarDate(value: string): boolean {
    const parsed = new Date(`${value}T00:00:00Z`);
    return (
        !Number.isNaN(parsed.getTime()) &&
        parsed.toISOString().slice(0, 10) === value
    );
}

export const noticeActionRoutes = new Hono();

function noticeCodeOf(value: string): NoticeCode | null {
    return (NOTICE_CODES as readonly string[]).includes(value)
        ? (value as NoticeCode)
        : null;
}

/** What a notice may be about (the api refuses any other kind). */
const SUBJECT_KINDS = [
    "food",
    "recipe",
    "recipe_ingredient",
    "fridge_item",
    "grocery_line",
    "member",
] as const;
type SubjectKind = (typeof SUBJECT_KINDS)[number];

function subjectKindOf(value: string): SubjectKind | null {
    return (SUBJECT_KINDS as readonly string[]).includes(value)
        ? (value as SubjectKind)
        : null;
}

/**
 * Runs the one-tap action of the open notice about `subject_id` (a food).
 * A tap on a notice that was already acted on, dismissed or no longer applies
 * writes nothing and says so.
 */
noticeActionRoutes.post("/notices/:code/act", requireMember, async (c) => {
    const code = c.req.param("code");
    const body = await c.req.parseBody();
    const back = parseNoticeBack(formText(body, "back"));
    try {
        const result = await unwrap(
            webApi(c).POST("/api/v1/notices/notices/{code}/act", {
                params: { path: { code } },
                body: { subject_id: formText(body, "subject_id") },
            }),
        );
        if (result.status === "gone") {
            // toast: none
            return c.redirect(back, 303);
        }
        if (result.check_names.length > 0) {
            return redirectWithToast(c, back, "notice.added.check", {
                name: result.name ?? "",
            });
        }
        // toast: none
        return c.redirect(back, 303);
    } catch (err) {
        if (!(err instanceof ApiCallError)) throw err;
        // A code with no one-tap action.
        if (err.status === 404) return c.text("Not found", 404);
        if (err.status !== 409 && err.status !== 422) throw err;
        return redirectWithToast(c, back, "notice.error", {
            message: err.detail ?? "Could not add that.",
        });
    }
});

/**
 * Dismisses an open notice in place, with the key the notice itself carries
 * (code, subject, and the week or day the dismissal is held for), and returns
 * to the page it was on. Nothing else about the notice changes.
 *
 * The dismissal is for the whole household, so it takes the same permission
 * as the inbox's "dismiss for everyone". A code the inbox carries is refused:
 * the inbox is where it is dismissed, per person or for everyone.
 */
noticeActionRoutes.post("/notices/dismiss", requireMember, async (c) => {
    const body = await c.req.parseBody();
    const back = parseNoticeBack(formText(body, "back"));
    const code = noticeCodeOf(formText(body, "code"));
    if (!code) {
        // toast: none (nothing to dismiss)
        return c.redirect(back, 303);
    }
    const subjectKind = subjectKindOf(formText(body, "subject_kind"));
    try {
        await unwrap(
            webApi(c).POST("/api/v1/notices/marks/dismiss", {
                body: {
                    code,
                    // A kind no notice has names no open notice: the api
                    // answers "nothing to dismiss", as it does for one gone.
                    subject_kind: subjectKind ?? "food",
                    subject_id: subjectKind ? formText(body, "subject_id") : "",
                    related_id: formText(body, "related_id") || null,
                },
            }),
        );
    } catch (err) {
        // A notice that never can be dismissed, one the inbox carries, or a
        // person who may not dismiss for everyone: say what they can do.
        if (
            err instanceof ApiCallError &&
            (err.status === 403 || err.status === 422)
        ) {
            return redirectWithToast(c, back, "notice.error", {
                message: err.detail ?? "Could not dismiss that.",
            });
        }
        throw err;
    }
    // toast: none
    return c.redirect(back, 303);
});
