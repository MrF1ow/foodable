// The Kitchen's pages and forms on the api (P16): each page reads one composite
// view (`/api/v1/views/kitchen-pages/*`, `/settings/{stores,places,saved}`) with
// the viewer in it, and the page builders read the rows through the pure
// mappers in `view/kitchen.ts`. The shell's chrome (notices, bell) still loads
// through `attention.ts` until its area moves (P15's call).
import type { Context } from "hono";
import type { HouseholdMember } from "../household.js";
import {
    SimilarFoodsError,
    type Food,
    type SimilarFoodWhy,
} from "../domain/foods.js";
import type { ApiProfile } from "../view/profile.js";
import { ApiCallError, firstErrorMessage } from "./api.js";
import {
    loadViewerNotices,
    viewerChromeWithAttention,
    type AppChromeBase,
} from "./attention.js";
import { memberOf, resolveSiteViewer, type SiteViewer } from "./middleware.js";
import { noHouseholdPage, type SettingsPage } from "./settings-api.js";
import { apiView, type ViewOf, type ViewPath } from "./views-api.js";

type PageOf<P extends ViewPath> = NonNullable<ViewOf<P>["page"]>;

export type KitchenBase<P extends ViewPath> = {
    viewer: SiteViewer;
    member: HouseholdMember;
    profile: ApiProfile;
    chrome: AppChromeBase;
    notices: Awaited<ReturnType<typeof loadViewerNotices>>;
    page: PageOf<P>;
};

/**
 * The member, the page's rows and the shell, from the page's view; the gate
 * page without a household (the create form when the api grants it).
 * `noticeOpts` picks the household day the notices count from, when the page
 * has it, so the shell does not read it again.
 */
export async function kitchenBase<P extends ViewPath>(
    c: Context,
    path: P,
    noticeOpts?: (page: PageOf<P>) => { today?: string },
    /** The path's `{param}`s, for a view of one thing. */
    params?: Record<string, string>,
): Promise<KitchenBase<P> | SettingsPage> {
    const view = await apiView(c, path, params);
    const viewer = await resolveSiteViewer(c);
    const member = viewer ? memberOf(viewer) : null;
    const page = view.page as PageOf<P> | null | undefined;
    if (!viewer || !member || !page) return noHouseholdPage(viewer);
    const profile = (page as { profile: ApiProfile }).profile;
    const notices = await loadViewerNotices(member, noticeOpts?.(page));
    const chrome = await viewerChromeWithAttention(profile, member, notices);
    return { viewer, member, profile, chrome, notices, page };
}

/**
 * The sentence a form shows for an api refusal it answers in place (409 and
 * 422, and a 404 the form names): the api's `detail`, else its first field
 * error, else `fallback`. Any other failure is rethrown for the app's handler
 * (`api-failure.ts`): sign-in for 401, the gates for 403, the error page.
 */
export function formRefusal(
    err: unknown,
    fallback: string,
    notFound?: string,
): string {
    if (err instanceof ApiCallError) {
        if (err.status === 404 && notFound) return notFound;
        // A barcode lookup that failed (Open Food Facts) reads as the form's error.
        if (
            err.status === 409 ||
            err.status === 422 ||
            err.code === "lookup_failed"
        ) {
            return err.detail ?? firstErrorMessage(err) ?? fallback;
        }
    }
    throw err;
}

/** A form amount as JSON: junk (NaN) is sent as 0, which the api refuses the same way. */
export function jsonAmount(amount: number): number {
    return Number.isFinite(amount) ? amount : 0;
}

/**
 * An optional number field as JSON: blank is null; junk (not a finite number)
 * is sent as -1, which the api refuses with the words TS used for junk ("…
 * cannot be negative.", "… must be greater than zero.").
 */
export function formNumber(raw: string): number | null {
    const text = raw.trim();
    if (text === "") return null;
    const n = Number(text);
    return Number.isFinite(n) ? n : -1;
}

const UUID_RE =
    /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Whether an id can name a row; the api refuses any other text with a 422. */
export function isUuid(id: string): boolean {
    return UUID_RE.test(id);
}

/** The uuid no row has. */
const NO_ROW = "00000000-0000-0000-0000-000000000000";

/**
 * A form's row id as the api reads it. Text that is not a uuid names no row,
 * so it is sent as the uuid no row has: the api then answers with the words
 * and status it gives any row that is gone, as c3cb1483 did, never with its
 * schema's text.
 */
export function rowId(id: string): string {
    return isUuid(id) ? id : NO_ROW;
}

type SimilarWire = {
    name: string;
    candidates: {
        food_id: string;
        name: string;
        brand?: string | null;
        why: SimilarFoodWhy;
    }[];
};

/**
 * The api's "did you mean" (409 with `similar`) as the `SimilarFoodsError` the
 * question is drawn from; null for any other failure. The question reads each
 * candidate's id, name and brand only.
 */
export function similarFoodsErrorOf(err: unknown): SimilarFoodsError | null {
    if (!(err instanceof ApiCallError) || err.status !== 409) return null;
    const similar = (err.problem as { similar?: SimilarWire[] } | null)
        ?.similar;
    if (!Array.isArray(similar)) return null;
    return new SimilarFoodsError(
        similar.map((entry) => ({
            name: entry.name,
            candidates: entry.candidates.map((c) => ({
                food: {
                    id: c.food_id,
                    name: c.name,
                    brand: c.brand ?? null,
                } as Food,
                why: c.why,
            })),
        })),
    );
}
