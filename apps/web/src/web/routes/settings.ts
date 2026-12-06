import { Hono, type Context } from "hono";
import { createMiddleware } from "hono/factory";
import { parseAppearanceInput } from "../shell.js";

import {
    ACCOUNT_NAME_SHEET_ID,
    parseNutritionPrefsInput,
} from "../pages/v2/settings-account.js";
import {
    createHouseholdFormHtml,
    notAllowedHtml,
    refusalHtml,
    renderSettingsSavedV2Route,
    renderSettingsScoreHouseholdV2Route,
    renderSettingsScoreV2Route,
} from "../loaders.js";
import {
    parseScoreForm,
    parseScoreIntent,
    SCORE_HOUSEHOLD_PATH,
    SCORE_PATH,
    type ScoreFormDraft,
} from "../pages/v2/settings-score.js";
import {
    AI_AGENT_DELETE_PATH,
    AI_DESTRUCTIVE_PATH,
    AI_DISCONNECT_PATH,
    AI_PAGE_PATH,
    AI_WIDGETS_PATH,
} from "../pages/v2/settings-ai.js";
import { isValidDisplayTheme } from "../pages/v2/settings-home.js";
import { formText } from "../form.js";
import {
    requireManager,
    requireMember,
    requireAction,
    requireSiteUser,
    memberOf,
    resolveSiteViewer,
    siteMember,
} from "../middleware.js";
import {
    canManageHousehold,
    MEMBER_NAME_MAX_LENGTH,
} from "../../view/lib/household.js";
import { alcoholUnit, isHideableNutrient } from "../../view/profile.js";
import {
    apiGoals,
    apiProfile,
    settingsAccountPage,
    settingsAiPage,
    settingsFlagsPage,
    settingsGoalsPage,
    settingsHelpPage,
    settingsHomePage,
    settingsNutrientsPage,
    settingsTimezonePage,
    settingsUnitsPage,
} from "../settings-api.js";
import { formRefusal } from "../kitchen-api.js";
import type { ScoreChoice } from "../../view/lib/product-score.js";
import {
    ApiCallError,
    firstErrorMessage,
    unwrap,
    unwrapEmpty,
    webApi,
} from "../api.js";
import type { ApiSchemas } from "@foodable/contract";
import {
    isSwitchableNutrient,
    NUTRIENTS_PATH,
} from "../pages/v2/settings-nutrients.js";
import { UNITS_PATH } from "../pages/v2/settings-units.js";
import { isDrinkUnit } from "../../view/lib/alcohol.js";
import { isWeightUnit } from "../../view/lib/units.js";
import { isCalendarDate } from "../../view/lib/insights.js";
import { validateTz } from "../../view/lib/tz.js";
import {
    GOALS_FORM_FIELDS,
    goalsDraftFrom,
    parseGoalsForm,
    type GoalsFormDraft,
    type GoalsFormField,
} from "../pages/v2/settings-goals-form.js";
import { getBaseUrl } from "../../view/lib/url.js";
import { settingsBackHref, settingsUrlWithBack } from "../settings-back.js";
import {
    SETTINGS_AI_VIEW,
    SETTINGS_GOALS_VIEW,
    SETTINGS_VIEW,
    viewFirst,
} from "../views-api.js";
import { APP_PATHS } from "../route-map.js";
import { avatarRoutes } from "./avatars.js";

export const settingsRoutes = new Hono();
settingsRoutes.route("/", avatarRoutes);

/** Change some of the signed-in person's own settings. */
async function patchProfile(
    c: Context,
    patch: ApiSchemas["ProfileUpdate"],
): Promise<void> {
    await unwrap(
        webApi(c).PATCH("/api/v1/profile/profiles/me", { body: patch }),
    );
}

function resolveBackHref(c: Context) {
    return settingsBackHref({
        from: c.req.query("from"),
        referer: c.req.header("referer"),
        origin: getBaseUrl(c),
    });
}

settingsRoutes.get(
    "/settings",
    viewFirst(SETTINGS_VIEW),
    requireSiteUser,
    async (c) => {
        const page = await settingsHomePage(c);
        return c.html(page.html, page.status);
    },
);

settingsRoutes.get(
    "/settings/account",
    viewFirst(SETTINGS_VIEW),
    requireSiteUser,
    async (c) => {
        const backHref = resolveBackHref(c);
        const page = await settingsAccountPage(c, { backHref });
        return c.html(page.html, page.status);
    },
);

// Time zone is a page of its own, with a search field (`?q=`).
settingsRoutes.get(
    APP_PATHS.settingsTimezone,
    viewFirst(SETTINGS_VIEW),
    requireSiteUser,
    async (c) => {
        const page = await settingsTimezonePage(c, {
            backHref: resolveBackHref(c),
            q: c.req.query("q"),
        });
        return c.html(page.html, page.status);
    },
);

settingsRoutes.get(
    "/settings/units",
    viewFirst(SETTINGS_VIEW),
    requireSiteUser,
    async (c) => {
        const page = await settingsUnitsPage(c);
        return c.html(page.html, page.status);
    },
);

settingsRoutes.get(
    "/settings/nutrients",
    viewFirst(SETTINGS_VIEW),
    requireSiteUser,
    async (c) => {
        const page = await settingsNutrientsPage(c);
        return c.html(page.html, page.status);
    },
);

// Display and Export data are rows on Settings now; their old pages are gone,
// so a bookmark lands there.
settingsRoutes.get("/settings/display", (c) => {
    // toast: none (retired page)
    return c.redirect(APP_PATHS.settings, 301);
});
settingsRoutes.get("/settings/export", (c) => {
    // toast: none (retired page)
    return c.redirect(APP_PATHS.settings, 301);
});

settingsRoutes.get(
    "/settings/goals",
    viewFirst(SETTINGS_GOALS_VIEW),
    requireSiteUser,
    async (c) => {
        const page = await settingsGoalsPage(c);
        return c.html(page.html, page.status);
    },
);

// One goal at a time: the page edits in place and each field posts alone when
// it is left. The new value is validated against the stored goals (so the
// "at least one daily target" rule still holds), and only that column is
// written, so two quick edits to different fields cannot overwrite each other.
settingsRoutes.post("/settings/goals/field", requireMember, async (c) => {
    const userId = c.get("userId");
    const body = await c.req.parseBody();
    const field = formText(body, "field");
    const known = GOALS_FORM_FIELDS.find((f) => f === field);
    const [profile, { goals: stored }] = await Promise.all([
        apiProfile(c),
        apiGoals(c, userId),
    ]);
    const alcohol = alcoholUnit(profile);
    // The alcohol field is not on the page with tracking off.
    if (!known || (known === "daily_alcohol_g" && alcohol == null)) {
        return c.text("Unknown goals field.", 400);
    }
    const value = formText(body, "value");
    const values = {
        ...goalsDraftFrom(stored, alcohol),
        [known]: value,
    } as GoalsFormDraft;
    let parsed = parseGoalsForm(values, { alcohol, stored });
    // A stored value the form's bounds no longer accept (one set through MCP,
    // or rounded into a drink unit) must not block saving another field: judge
    // the posted field alone, with the refused stored ones left out.
    if (!parsed.ok && parsed.invalid && !parsed.invalid.includes(known)) {
        const others = Object.fromEntries(
            parsed.invalid.map((f) => [f, ""]),
        ) as Partial<GoalsFormDraft>;
        const retry = parseGoalsForm(
            { ...values, ...others },
            {
                alcohol,
                stored,
            },
        );
        if (retry.ok) parsed = retry;
    }
    const refuse = async (
        error: string,
        invalid: readonly GoalsFormField[],
    ) => {
        const page = await settingsGoalsPage(c, {
            error,
            draft: values,
            invalid,
        });
        // A non-member gets the membership page with its own status.
        return c.html(page.html, page.status === 200 ? 422 : page.status);
    };
    if (!parsed.ok) {
        return refuse(
            parsed.errors.join(" "),
            parsed.invalid && parsed.invalid.length > 0
                ? parsed.invalid
                : [known],
        );
    }
    // Only this column is written; the api records today as the day the goals
    // were set when a target changed (a rename alone is not).
    try {
        await unwrap(
            webApi(c).PATCH("/api/v1/goals/daily-goals/me", {
                body: { [known]: parsed.input[known] },
            }),
        );
    } catch (err) {
        if (err instanceof ApiCallError && err.status === 422) {
            return refuse(
                err.detail ?? firstErrorMessage(err) ?? "Check the value.",
                [known],
            );
        }
        throw err;
    }
    // toast: none
    return c.redirect("/settings/goals", 303);
});

settingsRoutes.post("/settings/goals/days/clear", requireMember, async (c) => {
    const body = await c.req.parseBody();
    const date = formText(body, "date").trim();
    if (!isCalendarDate(date)) {
        const page = await settingsGoalsPage(c, {
            error: "Choose a valid day.",
        });
        return c.html(page.html, page.status === 200 ? 400 : page.status);
    }
    // Always the caller's own rows: the api takes the person from the session.
    await unwrapEmpty(
        webApi(c).DELETE("/api/v1/goals/daily-goals/me/days/{date}", {
            params: { path: { date } },
        }),
    );
    // toast: none
    return c.redirect("/settings/goals", 303);
});

// Clear all goals: the person's own standing targets, goal name and note, and
// every per-day override, in one step (the MCP twin is set_nutrition_goals with
// clear: true and the standing fields null). Only ever the caller's rows: the
// api takes the person from the session.
settingsRoutes.post("/settings/goals/clear-all", requireMember, async (c) => {
    await unwrapEmpty(webApi(c).DELETE("/api/v1/goals/daily-goals/me"));
    // toast: none
    return c.redirect("/settings/goals", 303);
});

settingsRoutes.get(SCORE_PATH, requireSiteUser, async (c) => {
    const page = await renderSettingsScoreV2Route(c);
    return c.html(page.html, page.status);
});

/** The viewer's score settings change: only the fields sent. */
async function patchScore(
    c: Context,
    body: ApiSchemas["ScoreSettingsUpdate"],
): Promise<void> {
    await unwrap(webApi(c).PATCH("/api/v1/foods/score-settings/me", { body }));
}

settingsRoutes.post(SCORE_PATH, requireMember, async (c) => {
    const body = await c.req.parseBody();
    const intent = parseScoreIntent(formText(body, "intent"));
    // Always the caller's own record: the api takes the member from the
    // session, never the form. Each save changes only what it sends, so
    // changing one switch keeps the choice and the other switch.
    switch (intent) {
        case "household":
            await patchScore(c, { choice: null });
            // toast: none
            return c.redirect(SCORE_PATH, 303);
        case "warn_traces":
        case "compare_goals": {
            await patchScore(
                c,
                intent === "warn_traces"
                    ? { warn_traces: formText(body, "value") === "1" }
                    : { compare_goals: formText(body, "value") === "1" },
            );
            // toast: none — the switch itself shows the new state
            return c.redirect(SCORE_PATH, 303);
        }
        case "choice": {
            const parsed = parseScoreForm(body);
            if (!parsed.ok) {
                return refusedScorePage(c, parsed.error, parsed.draft);
            }
            try {
                await patchScore(c, { choice: scoreChoiceBody(parsed.choice) });
            } catch (err) {
                return refusedScorePage(
                    c,
                    formRefusal(err, "Pick a score preset."),
                );
            }
            // toast: none
            return c.redirect(SCORE_PATH, 303);
        }
        default: {
            const page = await renderSettingsScoreV2Route(c, {
                error: "Choose what to save.",
            });
            return c.html(page.html, 400);
        }
    }
});

/** A parsed choice as the api reads it. */
function scoreChoiceBody(choice: ScoreChoice): ApiSchemas["ScoreChoiceIn"] {
    return {
        preset: choice.preset,
        weights: choice.weights ? { ...choice.weights } : null,
    };
}

async function refusedScorePage(
    c: Context,
    error: string,
    draft?: ScoreFormDraft,
) {
    const page = await renderSettingsScoreV2Route(c, {
        error,
        draft,
    });
    // A non-member gets the membership page with its own status.
    return c.html(page.html, page.status === 200 ? 400 : page.status);
}

/**
 * A member who is not an owner or admin is told what they cannot do here, not
 * that they need a membership (requireManager's answer for anyone refused).
 */
const explainManagerOnly = createMiddleware(async (c, next) => {
    const viewer = await resolveSiteViewer(c);
    const member = viewer ? memberOf(viewer) : null;
    if (member != null && !canManageHousehold(member)) {
        return c.html(
            notAllowedHtml(
                "Only an owner or admin can change the household default.",
            ),
            403,
        );
    }
    await next();
});

settingsRoutes.get(
    SCORE_HOUSEHOLD_PATH,
    requireSiteUser,
    explainManagerOnly,
    requireManager,
    async (c) => {
        const page = await renderSettingsScoreHouseholdV2Route(c);
        return c.html(page.html, page.status);
    },
);

// Owners and admins only, whatever the page shows: the middleware refuses
// anyone else with 403 before this runs.
settingsRoutes.post(
    SCORE_HOUSEHOLD_PATH,
    requireSiteUser,
    explainManagerOnly,
    requireManager,
    async (c) => {
        const body = await c.req.parseBody();
        const intent = formText(body, "intent");
        if (intent === "clear") {
            await unwrap(
                webApi(c).PUT("/api/v1/foods/score-settings/household", {
                    body: { choice: null },
                }),
            );
            // toast: none
            return c.redirect(SCORE_HOUSEHOLD_PATH, 303);
        }
        if (intent !== "choice") {
            const page = await renderSettingsScoreHouseholdV2Route(c, {
                error: "Choose what to save.",
            });
            return c.html(page.html, 400);
        }
        const parsed = parseScoreForm(body);
        if (!parsed.ok) {
            const page = await renderSettingsScoreHouseholdV2Route(c, {
                error: parsed.error,
                draft: parsed.draft,
            });
            return c.html(page.html, page.status === 200 ? 400 : page.status);
        }
        try {
            await unwrap(
                webApi(c).PUT("/api/v1/foods/score-settings/household", {
                    body: { choice: scoreChoiceBody(parsed.choice) },
                }),
            );
        } catch (err) {
            const page = await renderSettingsScoreHouseholdV2Route(c, {
                error: formRefusal(err, "Pick a score preset."),
            });
            return c.html(page.html, page.status === 200 ? 400 : page.status);
        }
        // Back to the editor: the default saves as it changes.
        // toast: none
        return c.redirect(SCORE_HOUSEHOLD_PATH, 303);
    },
);

settingsRoutes.get(
    "/settings/ai-connections",
    viewFirst(SETTINGS_AI_VIEW),
    requireSiteUser,
    async (c) => {
        const page = await settingsAiPage(c, {
            mcpUrl: `${getBaseUrl(c)}/mcp`,
            // Narrows Recent changes to one app; read-only, so a GET.
            app: c.req.query("app"),
        });
        return c.html(page.html, page.status);
    },
);

// The longest id an app can hold: a uuid, or the deploy-wide client id.
const CLIENT_ID_MAX = 200;
// Postgres text cannot hold a NUL, and no app id carries any control
// character, so a value with one is a bad choice rather than a database error.
const CONTROL_CHARACTER = /\p{Cc}/u;

async function aiPageWith(c: Context, error: string, status: 400 | 404 | 409) {
    const page = await settingsAiPage(c, {
        mcpUrl: `${getBaseUrl(c)}/mcp`,
        error,
    });
    return c.html(page.html, page.status === 200 ? status : page.status);
}

settingsRoutes.post(AI_DISCONNECT_PATH, requireMember, async (c) => {
    const body = await c.req.parseBody();
    const client = formText(body, "client").trim();
    if (
        client === "" ||
        client.length > CLIENT_ID_MAX ||
        CONTROL_CHARACTER.test(client)
    ) {
        return aiPageWith(c, "Choose an app to disconnect.", 400);
    }
    // Always the caller's own tokens: the api takes the member from the
    // session. The marker stands for tokens with no recorded app.
    try {
        await unwrapEmpty(
            webApi(c).DELETE("/api/v1/household/ai-connections/{client_id}", {
                params: { path: { client_id: client } },
            }),
        );
    } catch (err) {
        // An id no route can name (one with a "/") is an app this person never
        // connected: nothing to disconnect, the same 303 as 767f9128.
        if (!(err instanceof ApiCallError) || err.status !== 404) throw err;
    }
    // toast: none
    return c.redirect("/settings/ai-connections", 303);
});

// The household switch: only the owner flips it (403 for anyone else). The
// form posts the value the switch should take.
settingsRoutes.post(
    AI_DESTRUCTIVE_PATH,
    requireAction("agents.household_switch"),
    async (c) => {
        const body = await c.req.parseBody();
        const value = formText(body, "allowed").trim();
        if (value !== "0" && value !== "1") {
            return aiPageWith(c, "Choose Allowed or Off.", 400);
        }
        await unwrap(
            webApi(c).PUT("/api/v1/household/agent-permissions", {
                body: { household_allowed: value === "1" },
            }),
        );
        // toast: none — the switch shows the new state
        return c.redirect(AI_PAGE_PATH, 303);
    },
);

// "Your agents can delete": the signed-in member's own switch for the agents
// they connected. The api takes the person from the session, never the form,
// so a member can only ever move their own, and refuses turning it on while the
// owner's household switch is off.
settingsRoutes.post(AI_AGENT_DELETE_PATH, requireMember, async (c) => {
    const body = await c.req.parseBody();
    const value = formText(body, "allowed").trim();
    if (value !== "0" && value !== "1") {
        return aiPageWith(c, "Choose On or Off.", 400);
    }
    try {
        await unwrap(
            webApi(c).PUT("/api/v1/household/agent-permissions", {
                body: { member_allowed: value === "1" },
            }),
        );
    } catch (err) {
        if (err instanceof ApiCallError && err.status === 409) {
            return aiPageWith(
                c,
                "Agents cannot delete while the household switch is off.",
                400,
            );
        }
        throw err;
    }
    // toast: none — the switch shows the new state
    return c.redirect(AI_PAGE_PATH, 303);
});

// "Show cards in chat": the member's own switch (profiles.widgets_enabled).
settingsRoutes.post(AI_WIDGETS_PATH, requireMember, async (c) => {
    const body = await c.req.parseBody();
    const value = formText(body, "enabled").trim();
    if (value !== "0" && value !== "1") {
        return aiPageWith(c, "Choose On or Off.", 400);
    }
    await patchProfile(c, { widgets_enabled: value === "1" });
    // toast: none — the switch shows the new state
    return c.redirect(AI_PAGE_PATH, 303);
});

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

// Undo one agent change. Any member may post; the api lets only the owner and
// the member the agent acted as through, and answers a refusal with the
// sentence the page shows.
settingsRoutes.post(
    `${AI_PAGE_PATH}/actions/:id/undo`,
    requireMember,
    async (c) => {
        const id = c.req.param("id");
        if (!UUID.test(id)) {
            return aiPageWith(c, "That change was not found.", 404);
        }
        try {
            await unwrap(
                webApi(c).POST("/api/v1/agent/actions/{action_id}/undo", {
                    params: { path: { action_id: id } },
                }),
            );
        } catch (err) {
            if (
                err instanceof ApiCallError &&
                (err.status === 404 || err.status === 409 || err.status === 400)
            ) {
                return aiPageWith(
                    c,
                    err.detail ?? "That change could not be undone.",
                    err.status,
                );
            }
            throw err;
        }
        // toast: none
        return c.redirect(AI_PAGE_PATH, 303);
    },
);

// Settings › Flags: the owner switches a flag for the household. The api
// decides who may (`flags.manage`, the owner) and which names exist.
settingsRoutes.get(
    APP_PATHS.settingsFlags,
    viewFirst(SETTINGS_VIEW),
    requireAction("flags.manage"),
    async (c) => {
        const page = await settingsFlagsPage(c);
        return c.html(page.html, page.status);
    },
);

settingsRoutes.post(
    APP_PATHS.settingsFlags,
    requireAction("flags.manage"),
    async (c) => {
        const body = await c.req.parseBody();
        const name = formText(body, "name").trim();
        const value = formText(body, "value").trim();
        const refuse = async (error: string, status: 400 | 404) => {
            const page = await settingsFlagsPage(c, { error });
            return c.html(
                page.html,
                page.status === 200 ? status : page.status,
            );
        };
        if (!name || (value !== "0" && value !== "1")) {
            return refuse("Choose a flag and On or Off.", 400);
        }
        try {
            await unwrap(
                webApi(c).PUT("/api/v1/flags/{name}", {
                    params: { path: { name } },
                    body: { value: value === "1" },
                }),
            );
        } catch (err) {
            if (err instanceof ApiCallError && err.status === 404) {
                return refuse("That flag does not exist.", 404);
            }
            if (err instanceof ApiCallError && err.status === 422) {
                return refuse(err.detail ?? "Choose On or Off.", 400);
            }
            throw err;
        }
        // toast: none — the switch shows the new state
        return c.redirect(APP_PATHS.settingsFlags, 303);
    },
);

settingsRoutes.get("/settings/saved", requireSiteUser, async (c) => {
    const food = c.req.query("food")?.trim();
    const page = await renderSettingsSavedV2Route(c, {
        q: c.req.query("q"),
        // A link from a warning (a recipe's ingredient) opens that food's edit
        // sheet on load; an id the household has no food for opens none.
        openModalId: food ? `food-edit-${food}` : undefined,
    });
    return c.html(page.html, page.status);
});

settingsRoutes.post("/settings/export", requireSiteUser, async (c) => {
    let downloadPath: string | null | undefined;
    try {
        downloadPath = (
            await unwrap(webApi(c).POST("/api/v1/nutrition/exports"))
        ).download_path;
    } catch (err) {
        // Over the person's limit: the api's words and wait, as TS answered.
        if (err instanceof ApiCallError && err.status === 429) {
            return c.text("Too many requests. Try again in a minute.", 429, {
                "Retry-After": err.retryAfter ?? "60",
            });
        }
        throw err;
    }
    if (!downloadPath) {
        const page = await settingsHomePage(c, {
            error: "Nothing to export yet.",
        });
        // A non-member gets the membership page with its own status.
        return c.html(page.html, page.status === 200 ? 400 : page.status);
    }
    // toast: none
    return c.redirect(downloadPath, 303);
});

// Weight and drink units (Settings › Units). Each field is written only when
// the form carries it, and an empty value clears the choice.
settingsRoutes.post(UNITS_PATH, requireMember, async (c) => {
    const body = await c.req.parseBody();
    const weight = formText(body, "preferred_weight_unit").trim();
    const drink = formText(body, "preferred_drink_unit").trim();
    const hasWeight = "preferred_weight_unit" in body;
    const hasDrink = "preferred_drink_unit" in body;
    if (hasWeight && weight !== "" && !isWeightUnit(weight)) {
        const page = await settingsUnitsPage(c, { error: "Choose kg or lb." });
        return c.html(page.html, page.status === 200 ? 400 : page.status);
    }
    if (hasDrink && drink !== "" && !isDrinkUnit(drink)) {
        const page = await settingsUnitsPage(c, {
            error: "Choose US drinks or UK units.",
        });
        return c.html(page.html, page.status === 200 ? 400 : page.status);
    }
    const prefs = parseNutritionPrefsInput({
        preferred_weight_unit: hasWeight ? weight : undefined,
        preferred_drink_unit: hasDrink ? drink : undefined,
    });
    if (
        prefs.preferred_weight_unit !== undefined ||
        prefs.preferred_drink_unit !== undefined
    ) {
        await patchProfile(c, {
            preferred_weight_unit: prefs.preferred_weight_unit,
            preferred_drink_unit: prefs.preferred_drink_unit,
        });
    }
    // toast: none — the row shows the new value
    return c.redirect(UNITS_PATH, 303);
});

// One Nutrients shown switch. Alcohol is its own opt-in; fiber, sugar and
// caffeine are kept in the member's hidden list, edited in place.
settingsRoutes.post(NUTRIENTS_PATH, requireMember, async (c) => {
    const body = await c.req.parseBody();
    const nutrient = formText(body, "nutrient").trim();
    const shown = formText(body, "shown").trim();
    if (!isSwitchableNutrient(nutrient) || (shown !== "0" && shown !== "1")) {
        const page = await settingsNutrientsPage(c, {
            error: "Choose a nutrient and On or Off.",
        });
        return c.html(page.html, page.status === 200 ? 400 : page.status);
    }
    if (nutrient === "alcohol") {
        await patchProfile(c, { alcohol_tracking_enabled: shown === "1" });
    } else if (isHideableNutrient(nutrient)) {
        // One statement in the api, so two switches posted at once both land.
        await unwrap(
            webApi(c).PUT(
                "/api/v1/profile/profiles/me/hidden-nutrients/{nutrient}",
                {
                    params: { path: { nutrient } },
                    body: { hidden: shown === "0" },
                },
            ),
        );
    }
    // toast: none — the switch shows the new state
    return c.redirect(NUTRIENTS_PATH, 303);
});

settingsRoutes.post("/settings/display", requireMember, async (c) => {
    const body = await c.req.parseBody();
    const themeRaw = formText(body, "theme");
    if (!isValidDisplayTheme(themeRaw)) {
        const page = await settingsHomePage(c, {
            error: "Choose Auto, Light, or Dark.",
        });
        return c.html(page.html, 400);
    }
    const appearance = parseAppearanceInput({
        theme: themeRaw === "system" ? "system" : themeRaw,
    });
    await patchProfile(c, appearance);
    // toast: none — Turbo applies the new theme on the page it lands on
    return c.redirect(APP_PATHS.settings, 303);
});

settingsRoutes.get(
    "/settings/help",
    viewFirst(SETTINGS_VIEW),
    requireSiteUser,
    async (c) => {
        const page = await settingsHelpPage(c, {
            q: c.req.query("q"),
        });
        return c.html(page.html, page.status);
    },
);

// The old household preferences page is gone; Household in the new app is the
// one place for household settings, so a bookmark lands there.
settingsRoutes.get("/settings/household-settings", async (c) => {
    // toast: none (retired page)
    return c.redirect(APP_PATHS.settingsHousehold, 301);
});

// A checkbox posts nothing when it is off, so "absent" cannot tell Off from
// "this form has no such field". A form that has the checkbox says so with a
// hidden `has_<name>` marker; without the marker or the value the field is
// left out of the patch, and the stored choice survives a partial save.
function carriedCheckbox(
    body: Parameters<typeof formText>[0],
    name: string,
): boolean | undefined {
    if (!(name in body) && !(`has_${name}` in body)) return undefined;
    return formText(body, name) === "true";
}

settingsRoutes.post("/settings", requireMember, async (c) => {
    const body = await c.req.parseBody();
    const origin = getBaseUrl(c);
    const backHref = settingsBackHref({
        from: formText(body, "from"),
        referer: undefined,
        origin,
    });
    // The Account name sheet and the time zone page post here and come back
    // to Account; only that exact path is honoured, anything else goes to
    // Settings as before.
    const redirectTo =
        formText(body, "return") === APP_PATHS.settingsAccount
            ? APP_PATHS.settingsAccount
            : settingsUrlWithBack(backHref);
    const group = formText(body, "group");
    if (group === "nutrition") {
        const prefs = parseNutritionPrefsInput({
            timezone: body.timezone,
            preferred_weight_unit: body.preferred_weight_unit,
            widgets_enabled: carriedCheckbox(body, "widgets_enabled"),
            alcohol_tracking_enabled: carriedCheckbox(
                body,
                "alcohol_tracking_enabled",
            ),
            preferred_drink_unit: body.preferred_drink_unit,
        });
        if (prefs.timezone) {
            if (!validateTz(prefs.timezone)) {
                const page = await settingsTimezonePage(c, {
                    backHref,
                    error: "Choose a time zone from the list.",
                });
                return c.html(
                    page.html,
                    page.status === 200 ? 400 : page.status,
                );
            }
        } else {
            delete prefs.timezone;
        }
        await patchProfile(c, prefs);
        // toast: none
        return c.redirect(redirectTo, 303);
    }
    const displayName = formText(body, "display_name").trim();
    // Same cap as Add member (`parseMemberInput`).
    if (displayName.length > MEMBER_NAME_MAX_LENGTH) {
        const page = await settingsAccountPage(c, {
            backHref,
            openSheetId: ACCOUNT_NAME_SHEET_ID,
            error: `Name must be at most ${MEMBER_NAME_MAX_LENGTH} characters.`,
        });
        return c.html(page.html, page.status === 200 ? 400 : page.status);
    }
    if ("theme" in body) {
        const appearance = parseAppearanceInput({ theme: body.theme });
        await patchProfile(c, appearance);
    }
    if (displayName) {
        await unwrap(
            webApi(c).PATCH("/api/v1/household/members/me", {
                body: { display_name: displayName },
            }),
        );
    }
    // toast: none
    return c.redirect(redirectTo, 303);
});

settingsRoutes.post("/create-household", requireSiteUser, async (c) => {
    const body = await c.req.parseBody();
    const name = String(body.household_name ?? "").trim();
    const displayName = String(body.display_name ?? "").trim();
    if (!name || !displayName) {
        return c.html(
            createHouseholdFormHtml("Enter a household name and your name."),
            400,
        );
    }
    // The api decides who may start one (the sign-up policy, a household
    // already there, the caller already in one).
    try {
        await unwrap(
            webApi(c).POST("/api/v1/household", {
                body: { household_name: name, display_name: displayName },
            }),
        );
    } catch (err) {
        if (err instanceof ApiCallError && err.status === 403) {
            const viewer = await resolveSiteViewer(c);
            return c.html(refusalHtml(viewer ? memberOf(viewer) : null), 403);
        }
        if (err instanceof ApiCallError && err.status === 422) {
            return c.html(
                createHouseholdFormHtml(
                    err.detail ??
                        firstErrorMessage(err) ??
                        "Could not create the household.",
                ),
                400,
            );
        }
        throw err;
    }
    // toast: none
    return c.redirect("/", 303);
});
