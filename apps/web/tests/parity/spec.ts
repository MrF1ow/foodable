// Resolves the `$` forms in a call spec (scripts/parity/README.md) against the
// frozen instant and the values earlier calls saved.
import type { Json } from "../../../../scripts/parity/calls.js";

export const SEED_KINDS = [
    "user",
    "household",
    "store",
    "section",
    "location",
    "food",
    "fridge",
    "line",
    "recipe",
    "ingredient",
    "plan",
    "meal",
    "mealitem",
    "notification",
    "share",
    "rule",
    "water",
    "weight",
    "override",
    "rulep",
    "client",
    "movement",
    "dismissal",
    "action",
    "allergen",
    "dislike",
    "planrule",
    "import",
] as const;

/** The seed's id for `<kind> <n>`, as pg_temp.u() in seed.sql makes it. */
export function seedId(kind: string, n: number): string {
    const index = SEED_KINDS.indexOf(kind as (typeof SEED_KINDS)[number]) + 1;
    if (index === 0) throw new Error(`unknown seed kind ${kind}`);
    return `00000000-0000-4000-8000-${index.toString(16).padStart(2, "0")}${n.toString(16).padStart(10, "0")}`;
}

export const HOUSEHOLD_TZ = "America/New_York";

/** `YYYY-MM-DD` of an instant in the household's zone. */
export function localDate(instant: Date, tz = HOUSEHOLD_TZ): string {
    const parts = new Intl.DateTimeFormat("en-CA", {
        timeZone: tz,
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
    }).formatToParts(instant);
    const get = (t: string) => parts.find((p) => p.type === t)!.value;
    return `${get("year")}-${get("month")}-${get("day")}`;
}

export function addDays(date: string, n: number): string {
    const d = new Date(`${date}T12:00:00Z`);
    d.setUTCDate(d.getUTCDate() + n);
    return d.toISOString().slice(0, 10);
}

export type Saved = Record<string, unknown>;

export function resolveSpec(
    spec: Json,
    instant: string,
    saved: Saved,
): unknown {
    if (Array.isArray(spec)) {
        return spec.map((v) => resolveSpec(v, instant, saved));
    }
    if (spec && typeof spec === "object") {
        const keys = Object.keys(spec);
        if (keys.length === 1) {
            const [key] = keys;
            const value = (spec as Record<string, Json>)[key!]!;
            if (key === "$id") {
                const [kind, n] = value as [string, number];
                return seedId(kind, n);
            }
            if (key === "$date") {
                return addDays(localDate(new Date(instant)), value as number);
            }
            if (key === "$iso") {
                return new Date(
                    Date.parse(instant) + (value as number) * 1000,
                ).toISOString();
            }
            if (key === "$ref") {
                const name = String(value);
                if (!(name in saved)) {
                    throw new Error(`call spec refers to unsaved "${name}"`);
                }
                return saved[name];
            }
        }
        return Object.fromEntries(
            Object.entries(spec).map(([k, v]) => [
                k,
                resolveSpec(v, instant, saved),
            ]),
        );
    }
    return spec;
}

/** A dotted path into a value; numeric segments index arrays. */
export function pick(value: unknown, path: string): unknown {
    let cur: unknown = value;
    for (const seg of path.split(".")) {
        if (cur === null || cur === undefined) return undefined;
        cur = (cur as Record<string, unknown>)[seg];
    }
    return cur;
}
