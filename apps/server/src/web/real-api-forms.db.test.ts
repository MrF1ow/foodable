// The rewired forms against the real api (P15): each Settings, household,
// avatar and sign-in form, one success and one refusal, through the web's whole
// route table with the api it runs beside in production (`startRealApi`, on
// this test's database). Each asserts the status, the redirect and the words
// the person sees, as 767f9128 (the TS app before the api) answered; where the
// answer moved on purpose (Q42's sign-in redirects, the Flags page that did not
// exist), the comment says so. The FakeApi tests elsewhere prove the web's own
// logic; these prove the web and the api agree.
import {
    afterAll,
    beforeAll,
    beforeEach,
    describe,
    expect,
    test,
} from "bun:test";
import { liveAgentActionDeps } from "../db/agent-actions.js";
import { sampleGroceryLine } from "../db/contract/helpers.js";
import { liveGroceryStore } from "../db/grocery.js";
import { setSqlForTests } from "../db/sql.js";
import { describeDb } from "../db/testing/pg.js";
import {
    asUser,
    seedFood,
    seedGrocerySection,
    seedGroceryStore,
    seedHousehold,
    seedMember,
} from "../db/testing/fixtures.js";
import { withAgentAction } from "../domain/agent-actions.js";
import { hashToken, mintShareToken } from "../domain/sharing.js";
import { findPgBin } from "../db/testing/pg-temp.js";
import { resetFlagsForTests } from "../flags.js";
import { startRealApi, type RealApi } from "../test-support/real-api.js";
import { setApiFetchForTests } from "./api.js";

process.env.OAUTH_CLIENT_ID ||= "test-client";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret-thirty-two-chars-min";
process.env.SESSION_SECRET ||= "test-session-secret-0123456789abcdef";

const { app } = await import("../index.js");

const pgAvailable = await findPgBin();
const uvAvailable = Bun.which("uv") !== null;

const FORM = { "content-type": "application/x-www-form-urlencoded" };

/** The answer a browser would get: status, where it goes, its cookies and the page's text. */
type Answer = {
    status: number;
    location: string | null;
    cookies: string[];
    html: string;
};

async function answer(res: Response): Promise<Answer> {
    return {
        status: res.status,
        location: res.headers.get("location"),
        cookies: res.headers.getSetCookie(),
        html: await res.text(),
    };
}

/** The `nm_session=<token>` a sign-in set, as the browser sends it back. */
function sessionFrom(res: Answer): string {
    const line = res.cookies.find((c) => c.startsWith("nm_session="));
    if (!line) throw new Error("no nm_session was set");
    return line.split(";")[0]!;
}

function sessionIdOf(html: string): string {
    const found = /name="session_id" value="([^"]*)"/.exec(html);
    if (!found?.[1]) throw new Error("the sign-in page has no session id");
    return found[1];
}

// 1x1 PNG: the smallest picture the avatar check accepts.
const PNG_1X1 = Uint8Array.from(
    atob(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=",
    ),
    (ch) => ch.charCodeAt(0),
);

describeDb(
    pgAvailable !== null && uvAvailable,
    "the rewired forms against the real api",
    (getCtx) => {
        let api: RealApi;
        let owner: string;
        let admin: string;
        let member: string;
        let householdId: string;
        const cookies = new Map<string, string>();

        beforeAll(async () => {
            api = await startRealApi({
                databaseUrl: getCtx().pg.url,
                env: { FOODABLE_SIGNUP_POLICY: "open" },
            });
        }, 120_000);

        afterAll(async () => {
            await api?.stop();
            setSqlForTests(null);
            resetFlagsForTests();
        });

        beforeEach(async () => {
            const { sql, truncateAll } = getCtx();
            await truncateAll();
            setSqlForTests(sql);
            ({ userId: owner, householdId } = await seedHousehold(sql));
            await sql`update public.household_members set display_name = 'Olive' where user_id = ${owner}`;
            admin = await seedMember(sql, householdId, {
                role: "admin",
                displayName: "Adele",
            });
            member = await seedMember(sql, householdId, {
                displayName: "Bob",
            });
            cookies.clear();
        });

        async function cookieOf(userId: string): Promise<string> {
            let cookie = cookies.get(userId);
            if (!cookie) {
                cookie = await api.signIn(userId);
                cookies.set(userId, cookie);
            }
            return cookie;
        }

        async function get(userId: string | null, path: string) {
            return answer(
                await app.request(`http://x${path}`, {
                    headers: userId ? { cookie: await cookieOf(userId) } : {},
                }),
            );
        }

        async function post(
            userId: string | null,
            path: string,
            form: Record<string, string> = {},
        ) {
            return answer(
                await app.request(`http://x${path}`, {
                    method: "POST",
                    headers: {
                        ...FORM,
                        ...(userId ? { cookie: await cookieOf(userId) } : {}),
                    },
                    body: new URLSearchParams(form).toString(),
                }),
            );
        }

        async function send(
            path: string,
            init: {
                method?: string;
                cookie?: string;
                body?: RequestInit["body"];
            } = {},
            headers: Record<string, string> = {},
        ) {
            return answer(
                await app.request(`http://x${path}`, {
                    method: init.method ?? "GET",
                    headers: {
                        ...headers,
                        ...(init.cookie ? { cookie: init.cookie } : {}),
                    },
                    body: init.body,
                }),
            );
        }

        /** A person with a login and no household. */
        async function loner(): Promise<string> {
            const id = crypto.randomUUID();
            await getCtx().sql`
                insert into public.users (id, email)
                values (${id}, ${`loner-${id}@foodable.test`})
            `;
            return id;
        }

        /** An agent clearing one grocery line as `as`, recorded as the guard records it. */
        async function agentClears(as: string): Promise<string> {
            const { sql } = getCtx();
            await sql`
                update public.household_members set agents_can_delete = true where user_id = ${as}
            `;
            const storeId = await seedGroceryStore(sql, householdId, "Main");
            const sectionId = await seedGrocerySection(
                sql,
                householdId,
                storeId,
            );
            const foodId = await seedFood(sql, householdId);
            const grocery = liveGroceryStore();
            const line = await asUser(
                owner,
                () =>
                    grocery.insertLine(
                        sampleGroceryLine(
                            {
                                householdId,
                                userId: owner,
                                otherHouseholdId: crypto.randomUUID(),
                                storeId,
                                sectionId,
                                foodId,
                                locationId: crypto.randomUUID(),
                            },
                            { displayName: "Milk" },
                        ),
                    ),
                householdId,
            );
            const { action } = await asUser(
                owner,
                () =>
                    withAgentAction(
                        liveAgentActionDeps(),
                        {
                            householdId,
                            memberId: as,
                            connection: "Claude",
                            personId: as,
                            role: as === owner ? "owner" : "member",
                        },
                        {
                            tool: "delete_grocery_line",
                            summary: "Deleted grocery line Milk",
                        },
                        async (rec) => {
                            await rec.captureByIds(
                                "grocery_lines",
                                [line.id],
                                "deleted",
                            );
                            await grocery.deleteLine(householdId, line.id);
                        },
                    ),
                householdId,
            );
            return action.id;
        }

        describe("profile", () => {
            test("the Account name sheet saves the name and goes back to Account", async () => {
                const res = await post(member, "/settings", {
                    display_name: "Bobby",
                    return: "/settings/account",
                });
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/account",
                ]);
                const [row] = await getCtx().sql`
                    select display_name from public.household_members where user_id = ${member}
                `;
                expect(row.display_name).toBe("Bobby");
            });

            test("a name past 80 characters is refused in place with the sheet's words", async () => {
                const res = await post(member, "/settings", {
                    display_name: "B".repeat(81),
                    return: "/settings/account",
                });
                expect([res.status, res.location]).toEqual([400, null]);
                expect(res.html).toContain(
                    "Name must be at most 80 characters.",
                );
            });
        });

        describe("goals", () => {
            test("one goal field saves alone: 303 back to Goals", async () => {
                const res = await post(member, "/settings/goals/field", {
                    field: "daily_calories",
                    value: "2100",
                });
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/goals",
                ]);
                const [row] = await getCtx().sql`
                    select daily_calories from public.nutrition_goals where user_id = ${member}
                `;
                expect(Number(row.daily_calories)).toBe(2100);
            });

            test("a value out of range is a 422 with the form's words, and nothing is saved", async () => {
                const res = await post(member, "/settings/goals/field", {
                    field: "daily_calories",
                    value: "-5",
                });
                expect([res.status, res.location]).toEqual([422, null]);
                expect(res.html).toContain("fd-");
                const [row] = await getCtx().sql`
                    select count(*)::int as n from public.nutrition_goals where user_id = ${member}
                `;
                expect(row.n).toBe(0);
            });
        });

        describe("timezone", () => {
            test("a zone from the list is saved: 303 back to Account", async () => {
                const res = await post(member, "/settings", {
                    group: "nutrition",
                    timezone: "Europe/Paris",
                    return: "/settings/account",
                });
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/account",
                ]);
                const [row] = await getCtx().sql`
                    select timezone from public.profiles where user_id = ${member}
                `;
                expect(row.timezone).toBe("Europe/Paris");
            });

            test("a zone that is not one is refused in place", async () => {
                const res = await post(member, "/settings", {
                    group: "nutrition",
                    timezone: "Mars/Olympus",
                });
                expect([res.status, res.location]).toEqual([400, null]);
                expect(res.html).toContain("Choose a time zone from the list.");
            });
        });

        // A form that does not carry a field leaves it as it was, as on
        // 767f9128 (`mergeHouseholdConfig` and `upsertProfile` kept every
        // field the post left out).
        describe("a post without a field leaves the stored value", () => {
            async function profileRow(userId: string) {
                const [row] = await getCtx().sql`
                    select to_jsonb(p) - 'updated_at' as row
                    from public.profiles p where user_id = ${userId}
                `;
                return row?.row ?? null;
            }

            test("household time zone: an empty post keeps the household's zone", async () => {
                const set = await post(owner, "/settings/household/timezone", {
                    timezone: "America/Chicago",
                });
                expect([set.status, set.location]).toEqual([
                    303,
                    "/settings/household",
                ]);
                const res = await post(owner, "/settings/household/timezone");
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/household",
                ]);
                const [row] = await getCtx().sql`
                    select household_preferences->>'timezone' as tz
                    from public.households where id = ${householdId}
                `;
                expect(row.tz).toBe("America/Chicago");
            });

            test("profile prefs: a nutrition post with no fields keeps the row", async () => {
                await post(member, "/settings", {
                    group: "nutrition",
                    timezone: "Europe/Paris",
                    preferred_weight_unit: "lb",
                    preferred_drink_unit: "uk",
                    has_widgets_enabled: "1",
                    has_alcohol_tracking_enabled: "1",
                    alcohol_tracking_enabled: "true",
                });
                const before = await profileRow(member);
                expect(before).not.toBeNull();
                const res = await post(member, "/settings", {
                    group: "nutrition",
                    return: "/settings/account",
                });
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/account",
                ]);
                expect(await profileRow(member)).toEqual(before);
            });

            test("units: a post with neither unit keeps both", async () => {
                await post(member, "/settings/units", {
                    preferred_weight_unit: "lb",
                    preferred_drink_unit: "uk",
                });
                const before = await profileRow(member);
                const res = await post(member, "/settings/units");
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/units",
                ]);
                expect(await profileRow(member)).toEqual(before);
            });

            test("account: a post with no name and no theme keeps both", async () => {
                await post(member, "/settings", {
                    display_name: "Bobby",
                    theme: "dark",
                });
                const before = await profileRow(member);
                const res = await post(member, "/settings", {
                    return: "/settings/account",
                });
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/account",
                ]);
                expect(await profileRow(member)).toEqual(before);
                const [row] = await getCtx().sql`
                    select display_name from public.household_members where user_id = ${member}
                `;
                expect(row.display_name).toBe("Bobby");
            });
        });

        describe("household rename", () => {
            test("a manager renames the household: 303 to the Household page", async () => {
                const res = await post(owner, "/settings/household/name", {
                    name: "The Burrow",
                });
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/household",
                ]);
                const page = await get(owner, "/settings/household");
                expect(page.html).toContain("The Burrow");
            });

            test("a member is refused with the Not allowed gate", async () => {
                const res = await post(member, "/settings/household/name", {
                    name: "Mine now",
                });
                expect(res.status).toBe(403);
                expect(res.html).toContain("Not allowed");
            });
        });

        describe("members", () => {
            const newMember = {
                display_name: "Cora",
                login: "cora",
                password: "a-long-enough-password",
            };

            test("add: the owner adds a person with a login: 303 to Household", async () => {
                const res = await post(owner, "/settings/household", newMember);
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/household",
                ]);
                const page = await get(owner, "/settings/household");
                expect(page.html).toContain("Cora");
            });

            test("add: a login already in use is refused on the sheet with 767f9128's words", async () => {
                await post(owner, "/settings/household", newMember);
                const res = await post(owner, "/settings/household", {
                    ...newMember,
                    display_name: "Cora again",
                });
                expect([res.status, res.location]).toEqual([400, null]);
                expect(res.html).toContain("That login is already in use.");
            });

            test("role: the owner makes a member an admin: 303 to their page", async () => {
                const res = await post(
                    owner,
                    `/settings/household/members/${member}/role`,
                    { role: "admin" },
                );
                expect([res.status, res.location]).toEqual([
                    303,
                    `/settings/household/members/${member}`,
                ]);
            });

            test("role: the owner's own role is refused on their page", async () => {
                const res = await post(
                    owner,
                    `/settings/household/members/${owner}/role`,
                    { role: "member" },
                );
                expect([res.status, res.location]).toEqual([400, null]);
                expect(res.html).toContain('role="alert"');
            });

            // Council C402: a forged role value gets 767f9128's words, which
            // judged the person before the value.
            test("role: a forged value for the owner's own role says what 767f9128 said", async () => {
                const res = await post(
                    owner,
                    `/settings/household/members/${owner}/role`,
                    { role: "bogus" },
                );
                expect([res.status, res.location]).toEqual([400, null]);
                expect(res.html).toContain(
                    "You are the owner. Transfer ownership to change your role.",
                );
                expect(res.html).not.toContain("Choose admin or member.");
            });

            test("role: a forged value for someone outside the household says what 767f9128 said", async () => {
                const res = await post(
                    owner,
                    `/settings/household/members/${crypto.randomUUID()}/role`,
                    { role: "bogus" },
                );
                expect([res.status, res.location]).toEqual([400, null]);
                expect(res.html).toContain(
                    "That person is not in this household.",
                );
                expect(res.html).not.toContain("Choose admin or member.");
            });

            test("role: a forged value for a member is still refused as 767f9128 refused it", async () => {
                const res = await post(
                    owner,
                    `/settings/household/members/${member}/role`,
                    { role: "bogus" },
                );
                expect([res.status, res.location]).toEqual([400, null]);
                expect(res.html).toContain("Choose admin or member.");
                const [row] = await getCtx().sql`
                    select role from public.household_members where user_id = ${member}
                `;
                expect(row.role).toBe("member");
            });

            // Council C440: a row removed twice (two tabs, a double click) says
            // what 767f9128 said.
            test("rules: removing a dislike that is already gone says what 767f9128 said", async () => {
                const added = await post(
                    member,
                    `/settings/household/members/${member}/dislikes`,
                    { display_name: "Beets" },
                );
                expect(added.status).toBe(303);
                const [row] = await getCtx().sql`
                    select id from public.member_dislikes where user_id = ${member}
                `;
                const path = `/settings/household/members/${member}/dislikes/${row.id}/remove`;
                expect((await post(member, path)).status).toBe(303);
                const again = await post(member, path);
                expect([again.status, again.location]).toEqual([400, null]);
                expect(again.html).toContain("That entry is already gone.");
                expect(again.html).not.toContain(
                    "That person is not in this household.",
                );
            });

            test("hand-over: the owner hands the household to an admin: 303 to Household", async () => {
                const res = await post(
                    owner,
                    `/settings/household/members/${admin}/make-owner`,
                );
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/household",
                ]);
                const [row] = await getCtx().sql`
                    select role from public.household_members where user_id = ${admin}
                `;
                expect(row.role).toBe("owner");
            });

            test("hand-over: someone outside the household is refused with 767f9128's words", async () => {
                const res = await post(
                    owner,
                    `/settings/household/members/${crypto.randomUUID()}/make-owner`,
                );
                expect([res.status, res.location]).toEqual([400, null]);
                expect(res.html).toContain(
                    "That person is not in this household.",
                );
            });

            test("remove: a confirmed removal: 303 to Household, and they are gone", async () => {
                const res = await post(
                    owner,
                    `/settings/household/members/${member}/remove`,
                    { confirm: "yes" },
                );
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/household",
                ]);
                const [row] = await getCtx().sql`
                    select count(*)::int as n from public.users where id = ${member}
                `;
                expect(row.n).toBe(0);
            });

            test("remove: an unconfirmed post asks for the sheet's confirm", async () => {
                const res = await post(
                    owner,
                    `/settings/household/members/${member}/remove`,
                );
                expect([res.status, res.location]).toEqual([400, null]);
                expect(res.html).toContain(
                    "Confirm removing Bob in the sheet.",
                );
            });

            test("remove: yourself without confirm says what 767f9128 said", async () => {
                const res = await post(
                    owner,
                    `/settings/household/members/${owner}/remove`,
                );
                expect([res.status, res.location]).toEqual([400, null]);
                expect(res.html).toContain(
                    "You can't remove yourself. Make someone else the owner first.",
                );
                expect(res.html).not.toContain("Confirm removing");
            });

            test("a member id that is no uuid is the plain Not found gate, never the api's validation text", async () => {
                for (const action of ["remove", "make-owner", "role"]) {
                    const res = await post(
                        owner,
                        `/settings/household/members/not-a-uuid/${action}`,
                        { confirm: "yes", role: "admin" },
                    );
                    expect([action, res.status]).toEqual([action, 404]);
                    expect(res.html).toContain("Page not found");
                    expect(res.html).not.toContain("Input should be");
                }
            });
        });

        describe("invites", () => {
            test("the owner makes a code: the invites page shows it once", async () => {
                const res = await post(owner, "/settings/household/invites");
                expect([res.status, res.location]).toEqual([200, null]);
                const [row] = await getCtx().sql`
                    select count(*)::int as n from public.household_invites
                `;
                expect(row.n).toBe(1);
            });

            test("revoking an id that is not one is the plain 400", async () => {
                const res = await post(
                    owner,
                    "/settings/household/invites/revoke",
                    { invite_id: "nope" },
                );
                expect([res.status, res.location, res.html]).toEqual([
                    400,
                    null,
                    "Bad Request",
                ]);
            });

            test("an admin is refused with the Not allowed gate", async () => {
                const res = await post(admin, "/settings/household/invites");
                expect(res.status).toBe(403);
                expect(res.html).toContain("Not allowed");
            });
        });

        describe("rotate token", () => {
            test("the owner gets a new token on a page that is never cached", async () => {
                const res = await app.request(
                    "http://x/settings/household/rotate-token",
                    {
                        method: "POST",
                        headers: { cookie: await cookieOf(owner), ...FORM },
                    },
                );
                expect(res.status).toBe(200);
                expect(res.headers.get("cache-control")).toBe("no-store");
                expect(await res.text()).toContain("nt_hh_");
            });

            test("an admin is refused with the Not allowed gate", async () => {
                const res = await post(
                    admin,
                    "/settings/household/rotate-token",
                );
                expect(res.status).toBe(403);
                expect(res.html).toContain("Not allowed");
            });
        });

        describe("AI connections", () => {
            test("disconnect: an app's tokens go and the page comes back", async () => {
                const res = await post(
                    member,
                    "/settings/ai-connections/disconnect",
                    { client: "some-app" },
                );
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/ai-connections",
                ]);
            });

            test("disconnect: QA's repro, an id with a slash, is the same 303 as 767f9128", async () => {
                const res = await post(
                    owner,
                    "/settings/ai-connections/disconnect",
                    { client: "a/b" },
                );
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/ai-connections",
                ]);
            });

            test("disconnect: no app chosen is refused in place", async () => {
                const res = await post(
                    owner,
                    "/settings/ai-connections/disconnect",
                    { client: "" },
                );
                expect([res.status, res.location]).toEqual([400, null]);
                expect(res.html).toContain("Choose an app to disconnect.");
            });

            test("undo: the owner undoes an agent's change: 303 back, and the row is back", async () => {
                const actionId = await agentClears(member);
                const res = await post(
                    owner,
                    `/settings/ai-connections/actions/${actionId}/undo`,
                );
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/ai-connections",
                ]);
                const [row] = await getCtx().sql`
                    select count(*)::int as n from public.grocery_lines
                `;
                expect(row.n).toBe(1);
            });

            test("undo: a change that is not there is a 404 in place with 767f9128's words", async () => {
                const res = await post(
                    owner,
                    `/settings/ai-connections/actions/${crypto.randomUUID()}/undo`,
                );
                expect([res.status, res.location]).toEqual([404, null]);
                expect(res.html).toContain("That change was not found.");
            });
        });

        describe("notification preferences", () => {
            test("a kind switched off: 303 back to the preferences", async () => {
                const res = await post(member, "/settings/notifications", {
                    kind: "food_expiring",
                    enabled: "false",
                    return: "/settings/notifications",
                });
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/notifications",
                ]);
            });

            test("allergens cannot be switched off", async () => {
                const res = await post(member, "/settings/notifications", {
                    kind: "allergens",
                    enabled: "false",
                    return: "/settings/notifications",
                });
                expect(res.status).toBeGreaterThanOrEqual(400);
                expect(res.location).toBeNull();
                expect(res.html).toContain(
                    "Allergen notifications can't be turned off.",
                );
            });
        });

        describe("flags (new in P15: no 767f9128 answer)", () => {
            test("the owner switches a flag: 303 back to Flags, showing it on", async () => {
                const res = await post(owner, "/settings/flags", {
                    name: "mcp-share-links",
                    value: "1",
                });
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/flags",
                ]);
                const [row] = await getCtx().sql`
                    select value from public.feature_flag_values where name = 'mcp-share-links'
                `;
                expect(row.value).toBe(true);
            });

            test("a flag that does not exist is a 404 in place", async () => {
                const res = await post(owner, "/settings/flags", {
                    name: "no-such-flag",
                    value: "1",
                });
                expect([res.status, res.location]).toEqual([404, null]);
                expect(res.html).toContain("That flag does not exist.");
            });
        });

        describe("create household", () => {
            test("a person with no household names one: 303 to Today", async () => {
                const id = await loner();
                const res = await post(id, "/create-household", {
                    household_name: "Second home",
                    display_name: "Lou",
                });
                expect([res.status, res.location]).toEqual([303, "/"]);
            });

            test("without both names the gate asks again", async () => {
                const id = await loner();
                const res = await post(id, "/create-household", {
                    household_name: "",
                    display_name: "Lou",
                });
                expect([res.status, res.location]).toEqual([400, null]);
                expect(res.html).toContain(
                    "Enter a household name and your name.",
                );
            });
        });

        describe("avatars", () => {
            function upload(userId: string, bytes: Uint8Array, type: string) {
                const form = new FormData();
                form.set("photo", new File([bytes], "me", { type }));
                return cookieOf(userId).then((cookie) =>
                    send("/settings/account/photo", {
                        method: "POST",
                        cookie,
                        body: form,
                    }),
                );
            }

            test("a square picture is saved: 303 to Account", async () => {
                const res = await upload(member, PNG_1X1, "image/png");
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/account",
                ]);
                const [row] = await getCtx().sql`
                    select count(*)::int as n from public.member_avatars where user_id = ${member}
                `;
                expect(row.n).toBe(1);
            });

            test("a file that is not a picture is a 422 on Account with 767f9128's words", async () => {
                const res = await upload(
                    member,
                    new TextEncoder().encode("GIF89a not really"),
                    "image/gif",
                );
                expect([res.status, res.location]).toEqual([422, null]);
                expect(res.html).toContain("Use a JPEG, PNG or WebP picture.");
            });
        });

        describe("the session cookie through the web", () => {
            test("QA's repro: a session slid for an https visitor keeps Secure, PUBLIC_ORIGIN unset", async () => {
                const cookie = await cookieOf(member);
                const slide = () => getCtx().sql`
                    update public.site_sessions set last_seen_at = now() - interval '2 days'
                `;
                await slide();
                const https = await send(
                    "/settings",
                    { cookie },
                    { "x-forwarded-proto": "https" },
                );
                expect(https.status).toBe(200);
                const secure = https.cookies.find((c) =>
                    c.startsWith("nm_session="),
                );
                expect(secure).toContain("Max-Age=2592000");
                expect(secure).toContain("; Secure");
                await slide();
                const plain = await send("/settings", { cookie });
                const insecure = plain.cookies.find((c) =>
                    c.startsWith("nm_session="),
                );
                expect(insecure).toContain("Max-Age=2592000");
                expect(insecure).not.toContain("Secure");
            });
        });

        describe("the sign-in limiter, from one address", () => {
            // Council's repro: 767f9128's beginSiteLogin had no limiter, so the
            // 121st view in a minute still draws a page whose Continue works.
            test("125 signed-out page views each draw a working sign-in page, and a sign-in after them costs one hit", async () => {
                let last = "";
                for (let i = 0; i < 125; i++) {
                    const page = await get(null, "/settings");
                    expect([i, page.status]).toEqual([i, 200]);
                    expect(page.html).not.toContain("sign in right now");
                    last = sessionIdOf(page.html);
                }
                const signUp = await send(
                    "/approve",
                    {
                        method: "POST",
                        body: new URLSearchParams({
                            session_id: last,
                            email: "pia@example.test",
                            password: "a-long-enough-password",
                        }).toString(),
                    },
                    FORM,
                );
                expect([signUp.status, signUp.location]).toEqual([303, "/"]);
                const [row] = await getCtx().sql`
                    select coalesce(sum(count), 0)::int as hits
                    from public.rate_limit_buckets where key like 'auth:%'
                `;
                expect(row.hits).toBe(1);
            });
        });

        // Council C301: the kill switches Settings › Flags offers rule the
        // web's own (still TS) paths too, not just the api's.
        describe("the kill switches follow Settings › Flags in the web too", () => {
            async function flag(name: string, value: "0" | "1") {
                const res = await post(owner, "/settings/flags", {
                    name,
                    value,
                });
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/flags",
                ]);
            }

            test("off-lookups: switched off, the log search asks Open Food Facts nothing; on, it asks", async () => {
                const real = globalThis.fetch;
                const asked: string[] = [];
                globalThis.fetch = (async (
                    input: string | URL | Request,
                    init?: RequestInit,
                ) => {
                    const url = String(
                        input instanceof Request ? input.url : input,
                    );
                    if (url.includes("openfoodfacts.org")) {
                        asked.push(url);
                        return Response.json({ products: [] });
                    }
                    return real(input, init);
                }) as typeof fetch;
                const agent = process.env.OFF_USER_AGENT;
                process.env.OFF_USER_AGENT = "Foodable (test@example.invalid)";
                try {
                    await flag("off-lookups", "0");
                    const off = await get(
                        owner,
                        "/api/log/search?q=zzoffswitchoff&online=1",
                    );
                    expect(off.status).toBe(200);
                    expect(asked).toEqual([]);
                    await flag("off-lookups", "1");
                    const on = await get(
                        owner,
                        "/api/log/search?q=zzoffswitchon&online=1",
                    );
                    expect(on.status).toBe(200);
                    expect(asked.length).toBeGreaterThan(0);
                } finally {
                    globalThis.fetch = real;
                    if (agent === undefined) delete process.env.OFF_USER_AGENT;
                    else process.env.OFF_USER_AGENT = agent;
                }
            });

            test("recipe-link-reader: switched off, a link import is paused; on, it is read", async () => {
                const importLink = () =>
                    post(owner, "/recipes/import", {
                        url: "https://recipes.example.invalid/soup",
                    });
                await flag("recipe-link-reader", "0");
                const off = await importLink();
                expect(off.html).toContain(
                    "Recipe link reading is paused. Paste the recipe instead.",
                );
                await flag("recipe-link-reader", "1");
                const on = await importLink();
                expect(on.html).not.toContain(
                    "Recipe link reading is paused. Paste the recipe instead.",
                );
            });
        });

        describe("share links follow Settings › Flags (one flag source)", () => {
            async function groceryLink(): Promise<string> {
                const token = mintShareToken();
                await getCtx().sql`
                    insert into public.share_links (
                        id, household_id, kind, target_id, token_hash, created_by, expires_at
                    ) values (
                        ${crypto.randomUUID()}, ${householdId}, 'grocery_list', null,
                        ${hashToken(token)}, ${owner}, now() + interval '1 day'
                    )
                `;
                return token;
            }

            async function flag(value: "0" | "1") {
                const res = await post(owner, "/settings/flags", {
                    name: "mcp-share-links",
                    value,
                });
                expect([res.status, res.location]).toEqual([
                    303,
                    "/settings/flags",
                ]);
            }

            test("off: the link is the one 404; switched on in Settings › Flags it opens; off again it is closed", async () => {
                const token = await groceryLink();
                const off = await get(null, `/s/${token}`);
                expect([off.status, off.html]).toEqual([404, "Not found"]);
                await flag("1");
                // The api's own answer first, so a failure says which side closed it.
                const admitted = await fetch(
                    `${api.url}/api/v1/recipes/share-views/${token}`,
                );
                expect(admitted.status).toBe(200);
                const on = await get(null, `/s/${token}`);
                expect([on.status, on.html.slice(0, 80)]).toEqual([
                    200,
                    expect.stringContaining("<!doctype html>"),
                ]);
                expect(on.html).toContain("<!doctype html>");
                await flag("0");
                const offAgain = await get(null, `/s/${token}`);
                expect(offAgain.status).toBe(404);
            });
        });

        describe("sign-in and sign-up (Q42: 303s where 767f9128 answered 302 and a 400 in place)", () => {
            async function signInPage(): Promise<string> {
                const page = await get(null, "/settings");
                expect(page.status).toBe(200);
                return sessionIdOf(page.html);
            }

            async function approve(form: Record<string, string>) {
                return send(
                    "/approve",
                    {
                        method: "POST",
                        body: new URLSearchParams(form).toString(),
                    },
                    FORM,
                );
            }

            test("sign-up under the open policy, then sign-in: 303 to Today with a session", async () => {
                const up = await approve({
                    session_id: await signInPage(),
                    email: "nora@example.test",
                    password: "a-long-enough-password",
                });
                expect([up.status, up.location]).toEqual([303, "/"]);
                const home = await get(null, "/");
                expect(home.status).toBe(200);
                const signedUp = await send("/", { cookie: sessionFrom(up) });
                expect(signedUp.html).toContain("Name your household");

                const back = await approve({
                    session_id: await signInPage(),
                    email: "nora@example.test",
                    password: "a-long-enough-password",
                });
                expect([back.status, back.location]).toEqual([303, "/"]);
                expect(sessionFrom(back)).not.toBe(sessionFrom(up));
            });

            test("a wrong password goes back to the sign-in page with the reason", async () => {
                await approve({
                    session_id: await signInPage(),
                    email: "nora@example.test",
                    password: "a-long-enough-password",
                });
                const ls = await signInPage();
                const wrong = await approve({
                    session_id: ls,
                    email: "nora@example.test",
                    password: "not-the-password",
                });
                expect(wrong.status).toBe(303);
                expect(wrong.location).toBe(
                    `/login?ls=${ls}&error=invalid_credentials`,
                );
                expect(wrong.cookies).toEqual([]);
                const page = await get(null, wrong.location!);
                expect(page.status).toBe(400);
                expect(page.html).toContain(
                    "Wrong email, username or password.",
                );
            });

            // Council C421: 767f9128's rateLimitAuth stamped both headers on
            // every /approve answer, a sign-in's redirect included; the web
            // relays the api's.
            test("every /approve answer through the web carries the limit headers", async () => {
                const limits: (string | null)[][] = [];
                for (const form of [
                    {
                        session_id: await signInPage(),
                        email: "nora@example.test",
                        password: "a-long-enough-password",
                    },
                    {
                        session_id: "no-such-session",
                        email: "nora@example.test",
                        password: "a-long-enough-password",
                    },
                ]) {
                    const res = await app.request("http://x/approve", {
                        method: "POST",
                        headers: FORM,
                        body: new URLSearchParams(form).toString(),
                    });
                    limits.push([
                        String(res.status),
                        res.headers.get("x-ratelimit-limit"),
                        res.headers.get("x-ratelimit-remaining"),
                    ]);
                }
                expect(limits).toEqual([
                    ["303", "30", "29"],
                    ["303", "30", "28"],
                ]);
            });
        });

        // A `FOODABLE_FLAGS` overlay of `internal` answers each viewer the same in
        // the web as in the api's routes and tools: on for the owner, off for a
        // member, as 767f9128's role-aware `evaluateInternal` was everywhere.
        // This block runs its own api with the overlay, on the same database.
        describe("FOODABLE_FLAGS=mcp-share-links:internal", () => {
            let overlaid: RealApi;

            beforeAll(async () => {
                overlaid = await startRealApi({
                    databaseUrl: getCtx().pg.url,
                    env: {
                        FOODABLE_SIGNUP_POLICY: "open",
                        FOODABLE_FLAGS: "mcp-share-links:internal",
                    },
                });
            }, 120_000);

            afterAll(async () => {
                await overlaid?.stop();
                // Back to the block's own api (stop installs the fake).
                process.env.API_URL = api.url;
                setApiFetchForTests(null);
            });

            test("the owner sees Shared links and its page; a member gets neither", async () => {
                const ownerHome = await get(owner, "/settings/household");
                const memberHome = await get(member, "/settings/household");
                expect(ownerHome.html).toContain(
                    'href="/settings/household/shared-links"',
                );
                expect(memberHome.html).not.toContain(
                    'href="/settings/household/shared-links"',
                );
                const ownerPage = await get(
                    owner,
                    "/settings/household/shared-links",
                );
                const memberPage = await get(
                    member,
                    "/settings/household/shared-links",
                );
                expect([ownerPage.status, memberPage.status]).toEqual([
                    200, 404,
                ]);
            });

            // Council C321: the Flags page shows what the overlay makes the
            // flag for the owner, held, and keeps the owner's row.
            test("Settings › Flags shows the overlay's value, held, and the owner's row stays", async () => {
                await getCtx().sql`
                    insert into public.feature_flag_values (household_id, name, value)
                    values (${householdId}, 'mcp-share-links', 'false'::jsonb)
                `;
                const page = await get(owner, "/settings/flags");
                expect(page.status).toBe(200);
                const row =
                    page.html
                        .split('<li class="fd-item-row"')
                        .find((r) => r.includes(">mcp-share-links<")) ?? "";
                expect(row).toContain(
                    "Set by the environment (FOODABLE_FLAGS)",
                );
                expect(row).toContain('aria-checked="true"');
                expect(row).toContain(" disabled");
                expect(row).not.toContain('action="/settings/flags"');
                const [stored] = await getCtx().sql`
                    select value from public.feature_flag_values
                    where household_id = ${householdId} and name = 'mcp-share-links'
                `;
                expect(stored.value).toBe(false);
            });
        });
    },
);
