// The sign-in page, rendered by the web and posted to the api.
//
// The api owns every pending sign-in (a login session): `/authorize` starts an
// agent's and sends the browser to `/login?ls=<id>`; a signed-out visitor of any
// app page gets one started here (`POST /auth/login-sessions`, with the share
// path to come back to). The form posts to `/approve` (Caddy sends it to the
// api), which answers 303 to the return path or the agent's callback, or to
// `/login?ls=<id>&error=<code>` with the reason it refused.
import type { Context } from "hono";
import { LOGIN } from "../copy/login.js";
import { escapeHtml } from "../html.js";
import { field } from "./components/v2/field.js";
import {
    appScriptHref,
    appStylesheetHref,
    getAppCss,
    getAppJs,
} from "../widgets.js";
import { ApiCallError, unwrap, webApi } from "./api.js";
import { loginErrorText, siteLoginNext } from "../view/login.js";

export type LoginPageView = {
    sessionId: string;
    /** The whole callback an agent's code goes to; null for a site sign-in. */
    connectTo: string | null;
    /** The name the agent registered with, if any (its own claim). */
    connectClient?: string | null;
    /** Show the invite-code box (the deploy signs up by invite). */
    invite: boolean;
    error?: string | null;
};

/** The login template filled for one pending sign-in, every value escaped. */
export async function renderLoginPage(view: LoginPageView): Promise<string> {
    // The signed-in app's assets are hashed on first use; hash them now so this
    // page and the first app page after it carry the same ?v= hrefs.
    await getAppCss();
    await getAppJs();
    const template = await Bun.file("./public/login.html").text();
    const errorHtml = view.error
        ? `<p class="fd-auth__error" role="alert">${escapeHtml(view.error)}</p>`
        : "";
    const connectHint = view.connectTo
        ? [
              LOGIN.signingInToConnect,
              view.connectClient ? `“${view.connectClient}” at` : null,
              view.connectTo,
          ]
              .filter((part) => part !== null)
              .map(escapeHtml)
              .join(" ")
        : escapeHtml(LOGIN.tagline);
    const inviteFields = view.invite
        ? field({
              id: "invite_code",
              name: "invite_code",
              label: LOGIN.inviteCodeLabel,
              labelHidden: true,
              placeholder: LOGIN.inviteCodeLabel,
              type: "text",
              autocomplete: "off",
              autocapitalize: "none",
              spellcheck: false,
          })
        : "";
    return template
        .replaceAll("{{SESSION_ID}}", () => escapeHtml(view.sessionId))
        .replaceAll("{{ERROR}}", () => errorHtml)
        .replaceAll("{{CONNECT_HINT}}", () => connectHint)
        .replaceAll("{{INVITE_FIELDS}}", () => inviteFields)
        .replaceAll("{{APP_CSS_HREF}}", () => appStylesheetHref())
        .replaceAll("{{APP_JS_HREF}}", () => appScriptHref());
}

type StartedSession = { id: string; invite: boolean } | { refused: string };

/** A new site sign-in at the api that returns to `next` (the api keeps only a safe share path). */
async function startSiteLogin(
    c: Context,
    next: string | null,
): Promise<StartedSession> {
    try {
        const created = await unwrap(
            webApi(c).POST("/auth/login-sessions", {
                body: { next: next ?? null },
            }),
        );
        return {
            id: created.id,
            invite: created.signup_policy === "invite",
        };
    } catch (err) {
        if (err instanceof ApiCallError && err.status === 429) {
            return { refused: loginErrorText("rate_limited") };
        }
        throw err;
    }
}

/**
 * The sign-in page for a signed-out visitor of an app page: 200 on a GET, 401
 * on any other method so Turbo renders it in place of the form it posted, 400
 * when it carries an error.
 */
export async function siteLoginPage(
    c: Context,
    error?: string,
): Promise<Response> {
    const url = new URL(c.req.url);
    const started = await startSiteLogin(
        c,
        siteLoginNext(url.pathname + url.search, c.req.query("next")),
    );
    const html = await renderLoginPage(
        "refused" in started
            ? {
                  sessionId: "",
                  connectTo: null,
                  invite: false,
                  error: started.refused,
              }
            : {
                  sessionId: started.id,
                  connectTo: null,
                  invite: started.invite,
                  error,
              },
    );
    const status =
        error || "refused" in started
            ? 400
            : c.req.method === "GET"
              ? 200
              : 401;
    return c.html(html, status);
}

/**
 * `GET /login?ls=<id>[&error=<code>]`: the page for a pending sign-in the api
 * started (an agent's from `/authorize`, or a site one a failed post came back
 * from). An unknown or spent id starts a new site sign-in.
 */
export async function loginRoute(c: Context): Promise<Response> {
    const ls = c.req.query("ls")?.trim() ?? "";
    const code = c.req.query("error")?.trim() ?? "";
    const error = code ? loginErrorText(code) : null;
    if (ls) {
        try {
            const view = await unwrap(
                webApi(c).GET("/auth/login-sessions/{session_id}", {
                    params: { path: { session_id: ls } },
                }),
            );
            const html = await renderLoginPage({
                sessionId: ls,
                connectTo:
                    view.purpose === "oauth"
                        ? (view.redirect_uri ?? null)
                        : null,
                connectClient:
                    view.purpose === "oauth" ? view.client_name : null,
                invite: view.signup_policy === "invite",
                error,
            });
            return c.html(html, error ? 400 : 200);
        } catch (err) {
            if (
                !(err instanceof ApiCallError) ||
                (err.status !== 404 && err.status !== 422)
            ) {
                throw err;
            }
        }
        return siteLoginPage(
            c,
            error ?? loginErrorText("login_session_expired"),
        );
    }
    return siteLoginPage(c, error ?? undefined);
}
