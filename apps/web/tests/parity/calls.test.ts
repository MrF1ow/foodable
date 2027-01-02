// The call list is the recording's input: every tool must be in it, with a
// call that succeeds and one that does not, in the order the calls can run.
import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { CALLS, type Json } from "../../../../scripts/parity/calls.js";
import { TOOL_DOMAINS } from "../../../../scripts/parity/domains.js";
import { TOOL_ACTIONS } from "../../src/view/lib/permissions.js";
import {
    API_ONLY_TOOLS,
    GOLDENS,
    GUARDED_SINCE_RECORDING,
    json,
    walk,
} from "./golden-files.js";
import { requirements } from "./role-rules.js";
import { SEED_KINDS, seedId } from "./spec.js";

// The recorded tools: the api's snapshot less the tools only the api has.
const SNAPSHOT: string[] = (
    JSON.parse(
        readFileSync(
            join(
                import.meta.dir,
                "..",
                "..",
                "..",
                "api",
                "tests",
                "snapshots",
                "tools-list.snapshot.json",
            ),
            "utf8",
        ),
    ) as string[]
).filter((tool) => !API_ONLY_TOOLS.includes(tool));

describe("the call list", () => {
    test("every tool has a call that works and a call that is refused or declined", () => {
        const missing: string[] = [];
        for (const tool of SNAPSHOT) {
            const mine = CALLS.filter((c) => c.tool === tool);
            if (!mine.some((c) => c.expect === "ok"))
                missing.push(`${tool}: no ok call`);
            if (!mine.some((c) => c.expect !== "ok"))
                missing.push(`${tool}: no refusal`);
        }
        expect(missing).toEqual([]);
    });

    test("no call names a tool that does not exist", () => {
        const known = new Set(SNAPSHOT);
        expect(
            CALLS.filter((c) => !known.has(c.tool)).map((c) => c.tool),
        ).toEqual([]);
    });

    test("every tool belongs to one api domain, and the map names no other tool", () => {
        // The recorded tools: the api's 104, less the two only the api has.
        expect(SNAPSHOT).toHaveLength(102);
        expect(Object.keys(TOOL_DOMAINS).sort()).toEqual([...SNAPSHOT].sort());
    });

    test("a reference is to a name an earlier call saved", () => {
        const saved = new Set<string>();
        const bad: string[] = [];
        const walk = (value: Json, where: string) => {
            if (Array.isArray(value))
                return value.forEach((v) => walk(v, where));
            if (value && typeof value === "object") {
                const keys = Object.keys(value);
                if (keys.length === 1 && keys[0] === "$ref") {
                    const name = String((value as Record<string, Json>).$ref);
                    if (!saved.has(name)) bad.push(`${where} uses ${name}`);
                    return;
                }
                for (const v of Object.values(value)) walk(v, where);
            }
        };
        CALLS.forEach((call, i) => {
            walk(call.args, `${call.tool} #${i}`);
            for (const name of Object.keys(call.save ?? {})) saved.add(name);
        });
        expect(bad).toEqual([]);
    });

    test("an id form names a kind the seed has", () => {
        const kinds = new Set<string>(SEED_KINDS);
        const bad: string[] = [];
        const walk = (value: Json, where: string) => {
            if (Array.isArray(value))
                return value.forEach((v) => walk(v, where));
            if (value && typeof value === "object") {
                const entries = Object.entries(value);
                if (entries.length === 1 && entries[0]![0] === "$id") {
                    const [kind, n] = entries[0]![1] as [string, number];
                    if (!kinds.has(kind) || !Number.isInteger(n))
                        bad.push(`${where}: ${kind} ${n}`);
                    return;
                }
                for (const v of Object.values(value)) walk(v, where);
            }
        };
        CALLS.forEach((call, i) => walk(call.args, `${call.tool} #${i}`));
        expect(bad).toEqual([]);
    });

    test("the sharing tools are also called with the flag off, where they are not there", () => {
        const off = CALLS.filter((c) => c.flags === "off")
            .map((c) => c.tool)
            .sort();
        expect(off).toEqual(["create_share_link", "list_share_links"]);
    });

    test("every kind of caller makes calls: owner, admin, member, the household's bot, and a person with no household", () => {
        expect([...new Set(CALLS.map((c) => c.as))].sort()).toEqual([
            "admin",
            "household",
            "member",
            "nohome",
            "owner",
        ]);
    });
});

// The person rule (mcp/shared.ts actorUserId, writeUserId, ownPersonId): who may
// read or write for whom. The sets below come from the recorded schemas, so a
// tool that takes a person added later has to be called here too.
describe("who may act for whom", () => {
    type Entry = {
        household?: { inputSchema: { properties: Record<string, unknown> } };
        user?: { inputSchema: { properties: Record<string, unknown> } };
    };
    const schemas: Record<string, Entry> = {};
    for (const path of walk(join(GOLDENS, "domains")))
        Object.assign(
            schemas,
            json<{ tools: Record<string, Entry> }>(path).tools,
        );
    const keys = (e: Entry["user"]) =>
        JSON.stringify(Object.keys(e?.inputSchema.properties ?? {}));
    /** The tools whose input schema the bot's token sees differently: they take a person. */
    const personScoped = Object.entries(schemas)
        .filter(
            ([, e]) =>
                e.household &&
                e.user &&
                JSON.stringify(e.household.inputSchema) !==
                    JSON.stringify(e.user.inputSchema),
        )
        .map(([tool]) => tool)
        .sort();
    const withTargetMember = Object.entries(schemas)
        .filter(
            ([, e]) =>
                "target_member" in (e.user?.inputSchema.properties ?? {}),
        )
        .map(([tool]) => tool)
        .sort();

    const MIA = seedId("user", 3);
    const ALICE = seedId("user", 1);
    const idOf = (v: Json | undefined): string | undefined =>
        v && typeof v === "object" && !Array.isArray(v) && "$id" in v
            ? seedId(
                  ...((v as { $id: [string, number] }).$id as [string, number]),
              )
            : undefined;
    const named = (
        tool: string,
        as: string,
        field: "user_id" | "target_member",
        who: string,
    ) =>
        CALLS.filter(
            (c) =>
                c.tool === tool &&
                c.as === as &&
                idOf((c.args as Record<string, Json>)[field]) === who,
        );

    test("the schemas show 30 tools that take a person, and 11 that also take target_member", () => {
        expect(personScoped).toHaveLength(30);
        expect(withTargetMember).toHaveLength(11);
        expect(keys(schemas.get_meals?.user)).toContain("user_id");
    });

    test("the bot's token names a member (not the owner) in a call to every tool that takes a person", () => {
        const missing = personScoped.filter(
            (t) => named(t, "household", "user_id", MIA).length === 0,
        );
        expect(missing).toEqual([]);
    });

    test("a person's own token names that member in a call to every tool that takes a person: a peer read, or a refused write (oauth_mismatch)", () => {
        const missing = personScoped.filter(
            (t) => named(t, "owner", "user_id", MIA).length === 0,
        );
        expect(missing).toEqual([]);
    });

    test("every tool that takes target_member is called with another member's id, by a person's token and by the bot, and refused", () => {
        const bad: string[] = [];
        for (const tool of withTargetMember) {
            const own = named(tool, "owner", "target_member", MIA);
            const bot = named(tool, "household", "target_member", MIA);
            if (own.length === 0 || !own.every((c) => c.expect === "refused"))
                bad.push(`${tool}: a person's token naming a member`);
            if (bot.length === 0 || !bot.every((c) => c.expect === "refused"))
                bad.push(`${tool}: the bot naming a member`);
        }
        expect(bad).toEqual([]);
    });

    test("the person an agent acts for is let through by target_member, and by the bot for the owner", () => {
        expect(
            named("log_water", "owner", "target_member", ALICE).map(
                (c) => c.expect,
            ),
        ).toEqual(["ok"]);
        expect(
            named("log_meal", "household", "target_member", ALICE).map(
                (c) => c.expect,
            ),
        ).toEqual(["ok"]);
        expect(
            named("log_water", "household", "user_id", ALICE).map(
                (c) => c.expect,
            ),
        ).toContain("ok");
    });

    test("someone who is not in the household is named, by either token and either way of naming", () => {
        const NOBODY = seedId("user", 4);
        const GHOST = seedId("user", 99999);
        for (const who of [NOBODY, GHOST]) {
            const calls = CALLS.filter((c) =>
                [
                    (c.args as Record<string, Json>).user_id,
                    (c.args as Record<string, Json>).target_member,
                ].some((v) => idOf(v) === who),
            );
            expect(calls.length, who).toBeGreaterThan(0);
            expect(
                calls.every((c) => c.expect === "refused"),
                who,
            ).toBe(true);
        }
        // The bot's token and a person's own token both try.
        const outsiders = CALLS.filter(
            (c) => idOf((c.args as Record<string, Json>).user_id) === NOBODY,
        ).map((c) => c.as);
        expect(outsiders).toContain("household");
        expect(outsiders).toContain("owner");
        // And a person with no household names a member.
        expect(
            named("get_meals", "nohome", "user_id", ALICE).map((c) => c.expect),
        ).toEqual(["refused"]);
    });

    test("user_id and target_member that name two people are refused", () => {
        const both = CALLS.filter((c) => {
            const a = c.args as Record<string, Json>;
            return (
                a.user_id !== undefined &&
                a.target_member !== undefined &&
                idOf(a.user_id) !== idOf(a.target_member)
            );
        });
        expect(both.map((c) => c.as).sort()).toEqual(["household", "owner"]);
        expect(both.every((c) => c.expect === "refused")).toBe(true);
    });
});

// The role rules (domain/permissions.ts): which role may do what. The rules
// come from the server's source (role-rules.ts), so a tool that asks "may this
// role" added later has to be called here too.
describe("who may do what", () => {
    const reqs = requirements();
    const called = (tools: string[], as: string, expect: "ok" | "refused") =>
        CALLS.some(
            (c) =>
                tools.includes(c.tool) &&
                c.as === as &&
                (expect === "ok" ? c.expect === "ok" : c.expect === "refused"),
        );

    test("the source holds the rules the recording is checked against", () => {
        // Seven tools ask for a manager, and six of the guarded ones need one.
        const why = reqs.map((r) => r.why).join("\n");
        for (const tool of [
            "create_store",
            "update_store",
            "reorder_stores",
            "set_store_sections",
            "delete_store",
            "update_household_config",
            "set_household_rules",
            "dismiss_notice",
            "snooze_notice",
        ])
            expect(why, tool).toContain(`${tool}:`);
        expect(reqs.length).toBeGreaterThan(30);
        // The three actions `can()` aims at a person are all checked.
        for (const action of [
            "rules.edit_person",
            "notification.act",
            "recipe.edit_person",
        ])
            expect(why, action).toContain(action);
    });

    test("every role rule has a refusal for a role that lacks the right and a success for the lowest role that has it", () => {
        const missing = reqs
            .filter((r) => !called(r.tools, r.role, r.outcome))
            .map((r) => `${r.why} (${r.tools.join(" | ")} as ${r.role})`);
        expect(missing).toEqual([]);
    });

    test("a person other than the owner who is let through a guarded tool runs it with her own switch On: the seed has it Off", () => {
        const guarded = new Set(
            Object.keys(TOOL_ACTIONS).filter(
                (t) => !GUARDED_SINCE_RECORDING.includes(t),
            ),
        );
        // These three reach the guard only for the destructive form (a
        // dismissal or a snooze for everyone, a cleared goal): a member's
        // own copy is a plain write.
        const sometimes = new Set([
            "dismiss_notice",
            "snooze_notice",
            "set_nutrition_goals",
        ]);
        const bad = CALLS.filter(
            (c) =>
                guarded.has(c.tool) &&
                c.expect === "ok" &&
                (c.as === "member" || c.as === "admin") &&
                !(sometimes.has(c.tool) && c.as === "member") &&
                c.switches?.person !== "on",
        ).map((c) => `${c.tool} as ${c.as}`);
        expect(bad).toEqual([]);
    });
});

// The owner's household-wide "Any agent can delete" (households.household_preferences
// agents.destructive_allowed): when Off, no agent deletes, whoever's own switch
// is On. The seed has it On, so a recording state has it Off.
describe("the household's delete switch Off", () => {
    const off = CALLS.filter((c) => c.switches?.household === "off");

    test("every guarded tool is called by the owner with the switch Off, and refused", () => {
        const guarded = Object.keys(TOOL_ACTIONS)
            .filter((t) => !GUARDED_SINCE_RECORDING.includes(t))
            .sort();
        expect(guarded.length).toBe(27);
        const missing = guarded.filter(
            (tool) =>
                !off.some(
                    (c) =>
                        c.tool === tool &&
                        c.as === "owner" &&
                        c.expect === "refused",
                ),
        );
        expect(missing).toEqual([]);
    });

    test("a call with the switch Off is the owner's or the bot's: her own switch is On, so only the household's can refuse", () => {
        expect([...new Set(off.map((c) => c.as))].sort()).toEqual(["owner"]);
        expect(off.every((c) => c.switches?.person === undefined)).toBe(true);
    });

    test("the notification list is read with the switch Off: nothing can be dismissed for everyone", () => {
        expect(
            off.some((c) => c.tool === "list_notices" && c.expect === "ok"),
        ).toBe(true);
    });
});

// What a tool answers depends on the person asking: goals, alcohol tracking,
// hidden nutrients, widgets. The seed has those people on purpose; each calls a
// tool that reads their state.
describe("a person's own state is recorded for the admin and the member", () => {
    const okBy = (as: string, tool: string) =>
        CALLS.some((c) => c.as === as && c.tool === tool && c.expect === "ok");

    test("the admin (no goals, alcohol off, caffeine hidden) logs and edits a meal and reads her totals, goals and trends", () => {
        const missing = [
            "log_meal",
            "update_meal",
            "get_nutrition_summary",
            "get_goal_progress",
            "get_trends",
        ].filter((tool) => !okBy("admin", tool));
        expect(missing).toEqual([]);
    });

    test("the member (widgets off) starts a meal import and logs a meal", () => {
        const missing = ["start_meal_import", "log_meal"].filter(
            (tool) => !okBy("member", tool),
        );
        expect(missing).toEqual([]);
    });
});
