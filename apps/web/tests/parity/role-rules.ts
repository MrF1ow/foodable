// The role rules the tools enforce, read from the api's own tool source (the
// TS tools went with P18's drain), so a rule added later cannot ship without
// recorded calls (C26). Three places hold them: the `TOOL_ACTIONS` guard
// table, `ctx.require_can("<action>")` calls, and
// `ctx.caller_manager_household_id()` calls (manager-only tools). `can()` and
// `ROLE_ACTIONS` say which role holds each action, so nothing here repeats
// the table.
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import {
    can,
    PERMISSION_ROLES,
    ROLE_ACTIONS,
    TOOL_ACTIONS,
    type Action,
    type PermissionRole,
} from "../../src/view/lib/permissions.js";
import { REPO } from "./golden-files.js";

const DOMAINS_DIR = join(REPO, "apps", "api", "foodable_api", "domains");

/** What a manager-only tool answers a member (`callerManagerHouseholdId`). */
export const MANAGER_REFUSAL =
    "only the household owner or an admin may call this";

/** What a person's agent is told for another person's entries (`runDestructive`'s target check). */
export const OTHER_PERSON_REFUSAL =
    "An agent can only add, change or delete the entries of the person it acts for.";

/**
 * Each tool's handler text: the top-level `async def` in a domain's
 * `tools.py` that ends in `ctx.analytics("<tool>", …)`.
 */
export function handlerBodies(): Map<string, string> {
    const out = new Map<string, string>();
    for (const domain of readdirSync(DOMAINS_DIR, { withFileTypes: true })) {
        if (!domain.isDirectory()) continue;
        let text: string;
        try {
            text = readFileSync(
                join(DOMAINS_DIR, domain.name, "tools.py"),
                "utf8",
            );
        } catch {
            continue;
        }
        const starts = [...text.matchAll(/^(?:async )?def \w+\(/gm)];
        starts.forEach((m, i) => {
            const body = text.slice(
                m.index,
                starts[i + 1]?.index ?? text.length,
            );
            for (const a of body.matchAll(/ctx\.analytics\(\s*"(\w+)"/g))
                out.set(a[1]!, (out.get(a[1]!) ?? "") + body);
        });
    }
    return out;
}

export type Site = {
    tool: string;
    action: Action;
    how: "guard" | "requireCan" | "manager";
};

/** Every place a tool asks "may this role do that", from the source. */
export function sites(): Site[] {
    const out: Site[] = [];
    for (const [tool, action] of Object.entries(TOOL_ACTIONS))
        out.push({ tool, action, how: "guard" });
    for (const [tool, body] of handlerBodies()) {
        for (const m of body.matchAll(/require_can\(\s*"([a-z_.]+)"/g))
            out.push({ tool, action: m[1] as Action, how: "requireCan" });
        if (body.includes("caller_manager_household_id()"))
            out.push({ tool, action: "household.manage", how: "manager" });
    }
    return out;
}

/**
 * Actions `can()` narrows by who they are aimed at, and the tools that take a
 * person and so ask. These are not in the three places above: the check is in
 * the domain (`notification.act`), in `requireRecipePersonId` and the guard's
 * `othersAction` (`recipe.edit_person`) or in `requireCan` with a target
 * (`rules.edit_person`). A test checks each name is still in the source.
 */
export const TARGET_RULES: { action: Action; tools: string[] }[] = [
    { action: "rules.edit_person", tools: ["set_household_rules"] },
    {
        action: "notification.act",
        tools: ["dismiss_notice", "snooze_notice", "mark_notices_read"],
    },
    {
        action: "recipe.edit_person",
        tools: [
            "set_recipe_portion",
            "set_recipe_variant",
            "clear_recipe_variant",
        ],
    },
];

export type Requirement = {
    /** The tools that may carry it: one of them must have the call. */
    tools: string[];
    role: PermissionRole;
    outcome: "refused" | "ok";
    /** A refusal says one of these (a lower-case match on the text). */
    texts: string[];
    why: string;
};

const holds = (role: PermissionRole, action: Action) =>
    ROLE_ACTIONS[role].includes(action);

/**
 * The calls the recording must hold. For every rule a role can fail: a
 * refusal as the lowest role that lacks the right (and as the highest, when
 * another lacks it too), and a success as the lowest role that has it. For
 * every action all roles hold: one success as a member. A snooze for everyone
 * is a branch, not a refusal: a member's snooze is her own copy.
 */
export function requirements(): Requirement[] {
    const found: Requirement[] = [];
    // One requirement per rule: two rules on one tool each need a call of
    // their own, so they are told apart by `why`.
    const push = (r: Requirement) => {
        if (!found.some((f) => f.why === r.why))
            found.push({ ...r, texts: [...new Set(r.texts.filter(Boolean))] });
    };
    const managerTools = new Set(
        sites()
            .filter((s) => s.how === "manager")
            .map((s) => s.tool),
    );
    const everyday = new Map<Action, Set<string>>();
    for (const { tool, action } of sites()) {
        const lacking = PERMISSION_ROLES.filter((r) => !holds(r, action));
        const having = PERMISSION_ROLES.filter((r) => holds(r, action));
        if (lacking.length === 0) {
            (
                everyday.get(action) ??
                everyday.set(action, new Set()).get(action)!
            ).add(tool);
            continue;
        }
        const reason = (role: PermissionRole) => {
            const v = can({ userId: "me", role }, action);
            return v.ok ? "" : v.reason;
        };
        if (action === "notification.snooze_everyone") {
            // A member's snooze is her own copy: it works, for herself only.
            push({
                tools: [tool],
                role: lacking[0]!,
                outcome: "ok",
                texts: [],
                why: `${tool}: a ${lacking[0]} snoozes her own copy`,
            });
        } else {
            for (const role of new Set([lacking[0]!, lacking.at(-1)!]))
                push({
                    tools: [tool],
                    role,
                    outcome: "refused",
                    texts: [
                        reason(role).toLowerCase(),
                        ...(managerTools.has(tool) ? [MANAGER_REFUSAL] : []),
                    ],
                    why: `${tool}: ${action} is refused to a ${role}`,
                });
        }
        push({
            tools: [tool],
            role: having[0]!,
            outcome: "ok",
            texts: [],
            why: `${tool}: ${action} is let through for a ${having[0]}`,
        });
    }
    for (const [action, tools] of everyday)
        push({
            tools: [...tools].sort(),
            role: "member",
            outcome: "ok",
            texts: [],
            why: `${action} is held by every role: a member does it`,
        });
    for (const { action, tools } of TARGET_RULES) {
        const other = { userId: "someone-else" };
        const self = { userId: "me" };
        const verdict = (role: PermissionRole, target: { userId: string }) =>
            can({ userId: "me", role }, action, target);
        const refusing = PERMISSION_ROLES.filter((r) => !verdict(r, other).ok);
        const mayOther = PERMISSION_ROLES.find((r) => verdict(r, other).ok);
        const maySelf = PERMISSION_ROLES.find((r) => verdict(r, self).ok);
        for (const tool of tools) {
            for (const role of new Set([refusing[0], refusing.at(-1)])) {
                if (!role) continue;
                const v = verdict(role, other);
                push({
                    tools: [tool],
                    role,
                    outcome: "refused",
                    texts: [
                        !v.ok ? v.reason.toLowerCase() : "",
                        OTHER_PERSON_REFUSAL.toLowerCase(),
                    ],
                    why: `${tool}: ${action} aimed at someone else is refused to a ${role}`,
                });
            }
            if (mayOther)
                push({
                    tools: [tool],
                    role: mayOther,
                    outcome: "ok",
                    texts: [],
                    why: `${tool}: ${action} aimed at someone else is let through for a ${mayOther}`,
                });
        }
        if (maySelf)
            push({
                tools: [...tools].sort(),
                role: maySelf,
                outcome: "ok",
                texts: [],
                why: `${action} aimed at oneself is let through for a ${maySelf}`,
            });
    }
    return found;
}
