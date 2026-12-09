import { createHash } from "node:crypto";
import { secretBytes } from "./ids.js";

/**
 * Public read-only share links. A link grants one object to anyone holding
 * the token: a recipe, or the grocery list. The token is 32 random bytes; only
 * its SHA-256 is stored, so a leaked database does not leak working links.
 *
 * Pure: no database import. `src/db/share-links.ts` is the Postgres adapter.
 */

export const SHARE_KINDS = ["recipe", "grocery_list"] as const;
export type ShareKind = (typeof SHARE_KINDS)[number];
/**
 * A stored link. It never carries the token or its hash: the token is shown
 * once at creation, and nothing that lists links needs the hash.
 */
export type ShareLink = {
    id: string;
    householdId: string;
    kind: ShareKind;
    /**
     * The recipe id; null for the grocery list (there is one per household).
     * Polymorphic, so no foreign key backs it: whoever loads the shared object
     * must load it scoped to `householdId` (`getRecipe(link.householdId, id)`),
     * never by id alone as the system, or a link could reach another
     * household's recipe.
     */
    targetId: string | null;
    createdBy: string | null;
    createdAt: string;
    expiresAt: string | null;
    revokedAt: string | null;
};
/** 32 random bytes as base64url: 43 characters, shown to the member once. */
export function mintShareToken(): string {
    return secretBytes(32).toString("base64url");
}

/** The public address a visitor opens: `<origin>/s/<token>`. */
export function shareLinkUrl(origin: string, token: string): string {
    return `${origin.replace(/\/+$/, "")}/s/${token}`;
}

/** SHA-256 of the token as lowercase hex, the only form that is stored. */
export function hashToken(token: string): string {
    return createHash("sha256").update(token, "utf8").digest("hex");
}
export type SharedRecipe = {
    kind: "recipe";
    recipe: {
        name: string;
        portions: number;
        instructions: string | null;
        tags: string[];
        ingredients: {
            name: string;
            amount: number | null;
            unit: string | null;
            note: string | null;
        }[];
    };
};

export type SharedGroceryList = {
    kind: "grocery_list";
    list: {
        stores: {
            name: string;
            lines: {
                name: string;
                amount: number;
                unit: string;
                checked: boolean;
            }[];
        }[];
    };
};

export type ShareView = SharedRecipe | SharedGroceryList;
