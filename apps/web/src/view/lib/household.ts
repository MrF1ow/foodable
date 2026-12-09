import { MIN_PASSWORD_LENGTH } from "./auth.js";
import { can, type Action } from "./permissions.js";
import { validateTz } from "./tz.js";

/** `admin` is an elevated member: they manage the household (settings,
 * stores, everyone's rules, adding people) alongside the owner. Ownership
 * itself (roles, removal, transfer, the bot token) stays with the owner. */
export type MemberRole = "owner" | "admin" | "member";
export type HouseholdMember = {
    householdId: string;
    userId: string;
    role: MemberRole;
    displayName: string;
};

export const RECIPE_PLACE_KINDS = [
    "grocery",
    "recipe_site",
    "meal_kit",
    "other",
] as const;

export type RecipePlaceKind = (typeof RECIPE_PLACE_KINDS)[number];

export type RecipeSearchPlace = {
    name: string;
    kind: RecipePlaceKind;
    url: string | null;
};

export type RestockPreferences = {
    enabled: boolean;
    weekday: 0 | 1 | 2 | 3 | 4 | 5 | 6;
    time: string;
    lastRunOn: string | null;
    /** Grocery lines the last run added; missing means unknown (older runs). */
    lastRunAdded?: number | null;
};

export const DEFAULT_RESTOCK: RestockPreferences = {
    enabled: false,
    weekday: 6,
    time: "07:00",
    lastRunOn: null,
};

export type SocialReadersPreferences = {
    tiktok: boolean;
    facebook: boolean;
};

export const DEFAULT_SOCIAL_READERS: SocialReadersPreferences = {
    tiktok: false,
    facebook: false,
};

export type HouseholdPreferences = {
    constraints: string[];
    budget: string | null;
    shoppingCadence: string | null;
    timezone: string | null;
    restock: RestockPreferences;
    socialReaders: SocialReadersPreferences;
};

export const EMPTY_HOUSEHOLD_PREFERENCES: HouseholdPreferences = {
    constraints: [],
    budget: null,
    shoppingCadence: null,
    timezone: null,
    restock: { ...DEFAULT_RESTOCK },
    socialReaders: { ...DEFAULT_SOCIAL_READERS },
};

export const HOUSEHOLD_TZ_ERROR = "Enter a valid IANA timezone.";
export const RESTOCK_WEEKDAY_ERROR = "Pick a day from Sunday to Saturday.";
export const RESTOCK_ENABLED_ERROR =
    "Restock must be on or off (true or false).";
export const PLURALS_SAME_FOOD_ERROR =
    "Treat singular and plural as the same food must be on or off (true or false).";
export const RESTOCK_TIME_ERROR = "Enter a time as HH:MM, 24-hour.";
export type ParseResult<T> =
    { ok: true; value: T } | { ok: false; error: string };

export type HouseholdPreferencesPatch = {
    constraints?: string[];
    budget?: string | null;
    shoppingCadence?: string | null;
    timezone?: string | null;
    restock?: {
        enabled?: boolean;
        weekday?: number;
        time?: string;
    };
};

export type HouseholdConfigPatch = {
    name?: string;
    recipeSearchPlaces?: RecipeSearchPlace[];
    preferences?: HouseholdPreferencesPatch;
    pluralsSameFood?: boolean;
};

export type RequireMemberResult =
    | { ok: true; member: HouseholdMember }
    | { ok: false; error: "not_a_member" };

export type RequireOwnerResult =
    | { ok: true; member: HouseholdMember }
    | { ok: false; error: "not_a_member" | "not_owner" };

export type RequireManagerResult =
    | { ok: true; member: HouseholdMember }
    | { ok: false; error: "not_a_member" | "not_manager" };
export function isRestockWeekday(
    value: unknown,
): value is 0 | 1 | 2 | 3 | 4 | 5 | 6 {
    return (
        typeof value === "number" &&
        Number.isInteger(value) &&
        value >= 0 &&
        value <= 6
    );
}

const RESTOCK_TIME_RE = /^([01]\d|2[0-3]):[0-5]\d$/;

export function isRestockTime(value: unknown): value is string {
    return typeof value === "string" && RESTOCK_TIME_RE.test(value);
}
export function requireMemberOfHousehold(
    member: HouseholdMember | null | undefined,
    householdId: string | null,
): RequireMemberResult {
    if (member == null) return { ok: false, error: "not_a_member" };
    if (householdId != null && member.householdId !== householdId) {
        return { ok: false, error: "not_a_member" };
    }
    return { ok: true, member };
}

export function requireOwner(
    member: HouseholdMember | null | undefined,
    householdId: string | null = null,
): RequireOwnerResult {
    const check = requireMemberOfHousehold(member, householdId);
    if (!check.ok) return check;
    if (!can(check.member, "household.owner_only").ok) {
        return { ok: false, error: "not_owner" };
    }
    return { ok: true, member: check.member };
}

export function canManageHousehold(member: HouseholdMember): boolean {
    return can(member, "household.manage").ok;
}

/** Owner or admin. */
export function requireManager(
    member: HouseholdMember | null | undefined,
    householdId: string | null = null,
): RequireManagerResult {
    const check = requireMemberOfHousehold(member, householdId);
    if (!check.ok) return check;
    if (!canManageHousehold(check.member)) {
        return { ok: false, error: "not_manager" };
    }
    return { ok: true, member: check.member };
}
export type ManagedMemberAction = "transfer" | "remove" | "role";

const MANAGED_MEMBER_ACTIONS = {
    transfer: "member.transfer_ownership",
    remove: "member.remove",
    role: "member.change_role",
} as const satisfies Record<ManagedMemberAction, Action>;

export type ManagedMemberResult =
    { ok: true; target: HouseholdMember } | { ok: false; error: string };

/** The owner acting on another person: hand them ownership, change their
 * role between admin and member, or remove them.
 * The database enforces the same rules (transfer_household_ownership); this
 * is what turns a bad request into a readable message before it gets there. */
export function checkManagedMember(
    owner: HouseholdMember,
    target: HouseholdMember | null | undefined,
    action: ManagedMemberAction,
): ManagedMemberResult {
    const permission = MANAGED_MEMBER_ACTIONS[action];
    const allowed = can(owner, permission);
    if (!allowed.ok) return { ok: false, error: allowed.reason };
    if (target == null || target.householdId !== owner.householdId) {
        return { ok: false, error: "That person is not in this household." };
    }
    const aimed = can(owner, permission, {
        userId: target.userId,
        role: target.role,
    });
    if (!aimed.ok) return { ok: false, error: aimed.reason };
    return { ok: true, target };
}
export type DashboardAccess =
    | {
          ok: true;
          mode: "self" | "peer";
          viewer: HouseholdMember;
          subject: HouseholdMember;
      }
    | { ok: false; error: "not_a_member" | "not_a_peer" };
export function dashboardAccess(
    viewer: HouseholdMember | null,
    subject: HouseholdMember | null,
): DashboardAccess {
    if (viewer == null) return { ok: false, error: "not_a_member" };
    if (subject == null || subject.userId === viewer.userId) {
        return { ok: true, mode: "self", viewer, subject: viewer };
    }
    if (subject.householdId !== viewer.householdId) {
        return { ok: false, error: "not_a_peer" };
    }
    return { ok: true, mode: "peer", viewer, subject };
}
export function isRecipePlaceKind(value: string): value is RecipePlaceKind {
    return (RECIPE_PLACE_KINDS as readonly string[]).includes(value);
}
function optionalText(value: unknown): string | null | undefined {
    if (value === undefined) return undefined;
    if (value === null) return null;
    if (typeof value !== "string") return undefined;
    const trimmed = value.trim();
    return trimmed ? trimmed : null;
}

function parseRecipePlace(value: unknown): ParseResult<RecipeSearchPlace> {
    if (!value || typeof value !== "object" || Array.isArray(value)) {
        return { ok: false, error: "Unknown recipe place kind." };
    }
    const record = value as { name?: unknown; kind?: unknown; url?: unknown };
    if (typeof record.name !== "string" || !record.name.trim()) {
        return { ok: false, error: "Unknown recipe place kind." };
    }
    if (typeof record.kind !== "string" || !isRecipePlaceKind(record.kind)) {
        return { ok: false, error: "Unknown recipe place kind." };
    }
    let url: string | null = null;
    if (record.url !== undefined && record.url !== null) {
        if (typeof record.url !== "string") {
            return { ok: false, error: "Unknown recipe place kind." };
        }
        url = record.url.trim() ? record.url.trim() : null;
    }
    return {
        ok: true,
        value: {
            name: record.name.trim(),
            kind: record.kind,
            url,
        },
    };
}
function parseNameList(value: unknown, error: string): ParseResult<string[]> {
    if (!Array.isArray(value)) return { ok: false, error };
    const items: string[] = [];
    for (const item of value) {
        if (typeof item !== "string") return { ok: false, error };
        const trimmed = item.trim();
        if (trimmed) items.push(trimmed);
    }
    return { ok: true, value: items };
}

function parseTimezonePatch(value: unknown): ParseResult<string | null> {
    if (value === null) return { ok: true, value: null };
    if (typeof value !== "string") {
        return { ok: false, error: HOUSEHOLD_TZ_ERROR };
    }
    const trimmed = value.trim();
    if (!trimmed) return { ok: true, value: null };
    if (!validateTz(trimmed)) {
        return { ok: false, error: HOUSEHOLD_TZ_ERROR };
    }
    return { ok: true, value: trimmed };
}

function parseRestockPatchFields(input: {
    restock_enabled?: unknown;
    restock_weekday?: unknown;
    restock_time?: unknown;
    restock?: unknown;
}): ParseResult<NonNullable<HouseholdPreferencesPatch["restock"]>> {
    const patch: NonNullable<HouseholdPreferencesPatch["restock"]> = {};
    let any = false;

    const enabledRaw =
        input.restock_enabled !== undefined
            ? input.restock_enabled
            : input.restock &&
                typeof input.restock === "object" &&
                !Array.isArray(input.restock)
              ? (input.restock as { enabled?: unknown }).enabled
              : undefined;
    if (enabledRaw !== undefined) {
        if (typeof enabledRaw !== "boolean") {
            return { ok: false, error: RESTOCK_ENABLED_ERROR };
        }
        patch.enabled = enabledRaw;
        any = true;
    }

    const weekdayRaw =
        input.restock_weekday !== undefined
            ? input.restock_weekday
            : input.restock &&
                typeof input.restock === "object" &&
                !Array.isArray(input.restock)
              ? (input.restock as { weekday?: unknown }).weekday
              : undefined;
    if (weekdayRaw !== undefined) {
        if (!isRestockWeekday(weekdayRaw)) {
            return { ok: false, error: RESTOCK_WEEKDAY_ERROR };
        }
        patch.weekday = weekdayRaw;
        any = true;
    }

    const timeRaw =
        input.restock_time !== undefined
            ? input.restock_time
            : input.restock &&
                typeof input.restock === "object" &&
                !Array.isArray(input.restock)
              ? (input.restock as { time?: unknown }).time
              : undefined;
    if (timeRaw !== undefined) {
        if (!isRestockTime(timeRaw)) {
            return { ok: false, error: RESTOCK_TIME_ERROR };
        }
        patch.time = timeRaw;
        any = true;
    }

    if (!any) return { ok: true, value: {} };
    return { ok: true, value: patch };
}

function parseHouseholdPreferencesPatch(
    value: unknown,
): ParseResult<HouseholdPreferencesPatch> {
    if (!value || typeof value !== "object" || Array.isArray(value)) {
        return { ok: false, error: "Household preferences must be an object." };
    }
    const prefs = value as {
        constraints?: unknown;
        budget?: unknown;
        shoppingCadence?: unknown;
        shopping_cadence?: unknown;
        timezone?: unknown;
        restock?: unknown;
    };
    const patch: HouseholdPreferencesPatch = {};
    if (prefs.constraints !== undefined) {
        const constraints = parseNameList(
            prefs.constraints,
            "Constraints must be a list of names.",
        );
        if (!constraints.ok) return constraints;
        patch.constraints = constraints.value;
    }
    const budgetRaw = prefs.budget !== undefined ? prefs.budget : undefined;
    if (budgetRaw !== undefined) {
        const budget = optionalText(budgetRaw);
        if (budget === undefined) {
            return {
                ok: false,
                error: "Budget and shopping cadence must be text.",
            };
        }
        patch.budget = budget;
    }
    const cadenceRaw =
        prefs.shoppingCadence !== undefined
            ? prefs.shoppingCadence
            : prefs.shopping_cadence;
    if (cadenceRaw !== undefined) {
        const shoppingCadence = optionalText(cadenceRaw);
        if (shoppingCadence === undefined) {
            return {
                ok: false,
                error: "Budget and shopping cadence must be text.",
            };
        }
        patch.shoppingCadence = shoppingCadence;
    }
    if (prefs.timezone !== undefined) {
        const tz = parseTimezonePatch(prefs.timezone);
        if (!tz.ok) return tz;
        patch.timezone = tz.value;
    }
    const restockFields = parseRestockPatchFields({
        restock: prefs.restock,
    });
    if (!restockFields.ok) return restockFields;
    if (Object.keys(restockFields.value).length > 0) {
        patch.restock = restockFields.value;
    }
    return { ok: true, value: patch };
}

export function parseHouseholdConfigPatch(
    value: unknown,
): ParseResult<HouseholdConfigPatch> {
    if (!value || typeof value !== "object" || Array.isArray(value)) {
        return { ok: false, error: "Household config must be an object." };
    }
    const record = value as {
        name?: unknown;
        recipeSearchPlaces?: unknown;
        recipe_search_places?: unknown;
        preferences?: unknown;
        timezone?: unknown;
        restock_enabled?: unknown;
        restock_weekday?: unknown;
        restock_time?: unknown;
        restock_last_run_on?: unknown;
        plurals_same_food?: unknown;
    };
    const patch: HouseholdConfigPatch = {};
    if (record.name !== undefined) {
        if (typeof record.name !== "string" || !record.name.trim()) {
            return { ok: false, error: "Enter a household name." };
        }
        patch.name = record.name.trim();
    }
    const placesRaw =
        record.recipeSearchPlaces !== undefined
            ? record.recipeSearchPlaces
            : record.recipe_search_places;
    if (placesRaw !== undefined) {
        if (!Array.isArray(placesRaw)) {
            return { ok: false, error: "Unknown recipe place kind." };
        }
        const recipeSearchPlaces: RecipeSearchPlace[] = [];
        for (const item of placesRaw) {
            const parsed = parseRecipePlace(item);
            if (!parsed.ok) return parsed;
            recipeSearchPlaces.push(parsed.value);
        }
        patch.recipeSearchPlaces = recipeSearchPlaces;
    }
    if (record.preferences !== undefined) {
        const preferences = parseHouseholdPreferencesPatch(record.preferences);
        if (!preferences.ok) return preferences;
        patch.preferences = preferences.value;
    }
    const prefPatch: HouseholdPreferencesPatch = {
        ...(patch.preferences ?? {}),
    };
    let prefTouched = patch.preferences != null;
    if (record.timezone !== undefined) {
        const tz = parseTimezonePatch(record.timezone);
        if (!tz.ok) return tz;
        prefPatch.timezone = tz.value;
        prefTouched = true;
    }
    const restockTop = parseRestockPatchFields({
        restock_enabled: record.restock_enabled,
        restock_weekday: record.restock_weekday,
        restock_time: record.restock_time,
    });
    if (!restockTop.ok) return restockTop;
    if (Object.keys(restockTop.value).length > 0) {
        prefPatch.restock = {
            ...(prefPatch.restock ?? {}),
            ...restockTop.value,
        };
        prefTouched = true;
    }
    if (prefTouched) {
        patch.preferences = prefPatch;
    }
    if (record.plurals_same_food !== undefined) {
        if (typeof record.plurals_same_food !== "boolean") {
            return { ok: false, error: PLURALS_SAME_FOOD_ERROR };
        }
        patch.pluralsSameFood = record.plurals_same_food;
    }
    return { ok: true, value: patch };
}

const FORM_SWITCH_ON = new Set(["on", "1", "true"]);
const FORM_SWITCH_OFF = new Set(["off", "0", "false"]);

/**
 * Coerces the strings a Household settings form posts into the typed shape
 * `parseHouseholdConfigPatch` checks: `on`/`off` become booleans, the weekday
 * a number, `HH:MM` stays text and an empty field is null. Only fields the
 * form carries appear, and a value that does not coerce is passed through
 * as it came so the patch parser names the error.
 */
export function parseHouseholdSettingsForm(
    form: Readonly<Record<string, string | undefined>>,
): Record<string, unknown> {
    const out: Record<string, unknown> = {};
    const text = (key: string): string | undefined => {
        const value = form[key];
        return value === undefined ? undefined : value.trim();
    };
    const enabled = text("restock_enabled");
    if (enabled !== undefined) {
        const lower = enabled.toLowerCase();
        out.restock_enabled = FORM_SWITCH_ON.has(lower)
            ? true
            : FORM_SWITCH_OFF.has(lower)
              ? false
              : enabled === ""
                ? null
                : enabled;
    }
    const weekday = text("restock_weekday");
    if (weekday !== undefined) {
        out.restock_weekday =
            weekday === ""
                ? null
                : /^\d+$/.test(weekday)
                  ? Number(weekday)
                  : weekday;
    }
    const time = text("restock_time");
    if (time !== undefined) out.restock_time = time === "" ? null : time;
    const timezone = text("timezone");
    if (timezone !== undefined)
        out.timezone = timezone === "" ? null : timezone;
    return out;
}
export type LoginIdentifier =
    { kind: "email"; email: string } | { kind: "username"; username: string };

/** The most characters a member's name may have (the Add member field's maxlength). */
export const MEMBER_NAME_MAX_LENGTH = 80;

export type MemberDraft = {
    displayName: string;
    login: LoginIdentifier;
    password: string;
};
const USERNAME_RE = /^[a-z0-9][a-z0-9._-]{1,30}$/;
function parseEmailLogin(raw: string): ParseResult<LoginIdentifier> {
    const email = raw.trim().toLowerCase();
    if (!email.includes("@") || email.length < 3) {
        return { ok: false, error: "Enter a valid email address." };
    }
    return { ok: true, value: { kind: "email", email } };
}

function parseUsernameLogin(raw: string): ParseResult<LoginIdentifier> {
    const username = raw.trim().toLowerCase();
    if (!USERNAME_RE.test(username)) {
        return { ok: false, error: "Enter a valid username." };
    }
    return { ok: true, value: { kind: "username", username } };
}

export function parseMemberInput(raw: unknown): ParseResult<MemberDraft> {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
        return { ok: false, error: "Enter a name." };
    }
    const record = raw as {
        display_name?: unknown;
        password?: unknown;
        email?: unknown;
        username?: unknown;
        login?: unknown;
    };
    if (
        typeof record.display_name !== "string" ||
        !record.display_name.trim()
    ) {
        return { ok: false, error: "Enter a name." };
    }
    if (record.display_name.trim().length > MEMBER_NAME_MAX_LENGTH) {
        return {
            ok: false,
            error: `Name must be at most ${MEMBER_NAME_MAX_LENGTH} characters.`,
        };
    }
    // The Settings form has one "Email or username" field, like sign-in
    // (`authEmailForSignIn`): an `@` makes it an email. Two separate fields
    // read as "fill in both", which this parser has to refuse.
    const single = typeof record.login === "string" ? record.login.trim() : "";
    const email = single ? (single.includes("@") ? single : "") : record.email;
    const username = single
        ? single.includes("@")
            ? ""
            : single
        : record.username;
    const hasEmail = typeof email === "string" && email.trim() !== "";
    const hasUsername = typeof username === "string" && username.trim() !== "";
    if (hasEmail === hasUsername) {
        return { ok: false, error: "Enter an email or username." };
    }
    if (
        typeof record.password !== "string" ||
        record.password.length < MIN_PASSWORD_LENGTH
    ) {
        return {
            ok: false,
            error: `Password must be at least ${MIN_PASSWORD_LENGTH} characters.`,
        };
    }
    const login = hasEmail
        ? parseEmailLogin(email as string)
        : parseUsernameLogin(username as string);
    if (!login.ok) return login;
    return {
        ok: true,
        value: {
            displayName: record.display_name.trim(),
            login: login.value,
            password: record.password,
        },
    };
}
