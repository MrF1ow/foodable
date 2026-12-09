import { Hono, type Context } from "hono";
import { bodyLimit } from "hono/body-limit";
import { AVATAR_MAX_BYTES, validateAvatar } from "../../view/lib/avatar.js";
import { getBaseUrl } from "../../view/lib/url.js";
import { formText } from "../form.js";
import { ApiCallError, unwrap, unwrapEmpty, webApi } from "../api.js";
import { requireMember, requireSiteUser } from "../middleware.js";
import { settingsAccountPage } from "../settings-api.js";
import { settingsBackHref } from "../settings-back.js";

export const avatarRoutes = new Hono();

/** A whole request above this is refused before it is buffered: the picture
 *  limit plus room for the multipart framing. */
const UPLOAD_BODY_LIMIT = 96 * 1024;

const TOO_LARGE_MESSAGE = `Pictures must be ${AVATAR_MAX_BYTES / 1024} KB or smaller. Pick a smaller one, or one your browser can shrink for you.`;

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function notFound(c: Context): Response {
    return c.text("Not found", 404);
}

// Serves a member's picture to the members of their household, from the api.
// Anyone else, and any id without a picture, gets the same 404, so the answer
// does not say who exists. The api's answer carries its own policy that never
// lets the bytes render as a document; it is relayed as it came.
avatarRoutes.get("/avatars/:userId", requireSiteUser, async (c) => {
    const target = c.req.param("userId");
    if (!UUID.test(target)) return notFound(c);
    const ifNoneMatch = c.req.header("if-none-match");
    const { data, response } = await webApi(c).GET(
        "/api/v1/household/avatars/{user_id}",
        {
            params: { path: { user_id: target } },
            headers: ifNoneMatch ? { "if-none-match": ifNoneMatch } : {},
            parseAs: "stream",
        },
    );
    // The client has read a refusal's body already; the answer is the same 404.
    if (response.status !== 200 && response.status !== 304) return notFound(c);
    const headers = new Headers();
    for (const name of AVATAR_HEADERS) {
        const value = response.headers.get(name);
        if (value != null) headers.set(name, value);
    }
    if (response.status === 304) {
        return new Response(null, { status: 304, headers });
    }
    return new Response(data as ReadableStream<Uint8Array>, {
        status: 200,
        headers,
    });
});

const AVATAR_HEADERS = [
    "content-type",
    "x-content-type-options",
    "cache-control",
    "content-disposition",
    "content-security-policy",
    "etag",
];

function accountUrl(backHref: string): string {
    return backHref === "/"
        ? "/settings/account"
        : `/settings/account?from=${encodeURIComponent(backHref)}`;
}

async function refuse(
    c: Context,
    backHref: string,
    message: string,
    status: 413 | 422,
): Promise<Response> {
    const page = await settingsAccountPage(c, {
        backHref,
        error: message,
    });
    return c.html(page.html, page.status === 200 ? status : page.status);
}

// Self only: the picture always belongs to the signed-in member. The limit
// sits in front of the body parser so an oversized upload is dropped before it
// is buffered; it answers with the Settings page rather than JSON.
avatarRoutes.post(
    "/settings/account/photo",
    requireMember,
    async (c, next) => {
        return next();
    },
    bodyLimit({
        maxSize: UPLOAD_BODY_LIMIT,
        onError: async (c) =>
            refuse(
                c,
                settingsBackHref({
                    referer: c.req.header("referer"),
                    origin: getBaseUrl(c),
                }),
                TOO_LARGE_MESSAGE,
                413,
            ),
    }),
    async (c) => {
        const body = await c.req.parseBody();
        const backHref = settingsBackHref({
            from: formText(body, "from"),
            referer: undefined,
            origin: getBaseUrl(c),
        });
        const file = body.photo;
        if (!(file instanceof File)) {
            return refuse(c, backHref, "Choose a picture to upload.", 422);
        }
        const bytes = new Uint8Array(await file.arrayBuffer());
        const check = validateAvatar(bytes);
        if (!check.ok) {
            return refuse(c, backHref, check.message, 422);
        }
        // The api checks the bytes again (by magic number) and their size.
        try {
            await unwrap(
                webApi(c).PUT("/api/v1/household/avatars/me", {
                    body: bytes as unknown as string,
                    bodySerializer: (raw: unknown) => raw as Uint8Array,
                    headers: { "content-type": check.contentType },
                }),
            );
        } catch (err) {
            if (
                err instanceof ApiCallError &&
                (err.status === 413 || err.status === 422)
            ) {
                return refuse(
                    c,
                    backHref,
                    err.status === 413
                        ? TOO_LARGE_MESSAGE
                        : (err.detail ?? "Choose a JPEG, PNG or WebP picture."),
                    err.status,
                );
            }
            throw err;
        }
        // toast: none
        return c.redirect(accountUrl(backHref), 303);
    },
);

avatarRoutes.post(
    "/settings/account/photo/remove",
    requireMember,
    async (c) => {
        const body = await c.req.parseBody();
        const backHref = settingsBackHref({
            from: formText(body, "from"),
            referer: undefined,
            origin: getBaseUrl(c),
        });
        await unwrapEmpty(webApi(c).DELETE("/api/v1/household/avatars/me"));
        // toast: none
        return c.redirect(accountUrl(backHref), 303);
    },
);
