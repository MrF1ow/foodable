/**
 * Select several rows, act once: the bulk twins of the single-row actions on
 * the Saved foods & recipes list. Each one calls the same domain function the
 * one-row action does, once per selected row, so a bulk and a row-by-row run end in the same state.
 *
 * A batch is all or nothing. Every id is checked before the first write, and
 * the live adapter (`src/db/bulk.ts`) runs the whole batch in one transaction,
 * so a throw part way leaves every row as it was.
 *
 * A repeat is not an error. When none of the ids has anything left to do (a
 * double submit, or a page that was stale), the answer is `already` and
 * nothing is written. A batch where some ids have work and others are gone is
 * refused whole: the page the person selected on is out of date.
 */

/** More rows than a person selects by hand; a bigger post is a mistake or abuse. */
export const BULK_MAX_IDS = 200;

export class BulkSelectionError extends Error {
    readonly code = "bulk_selection" as const;

    constructor(message: string) {
        super(message);
        this.name = "BulkSelectionError";
    }
}
const UUID_SHAPE =
    /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
/**
 * The ids a form posted (`ids`, once or many): each uuid once, in order.
 * Anything that is not a uuid fails the whole batch, so a bad id never reaches
 * a uuid-typed query as a cast error.
 */
export function parseBulkIds(raw: unknown): string[] {
    const values = Array.isArray(raw) ? raw : raw == null ? [] : [raw];
    const ids: string[] = [];
    for (const value of values) {
        if (typeof value !== "string") {
            throw new BulkSelectionError("That selection is not valid.");
        }
        const id = value.trim();
        if (!UUID_SHAPE.test(id)) {
            throw new BulkSelectionError("That selection is not valid.");
        }
        if (!ids.includes(id)) ids.push(id);
    }
    if (ids.length === 0) {
        throw new BulkSelectionError("Select at least one item.");
    }
    if (ids.length > BULK_MAX_IDS) {
        throw new BulkSelectionError(
            `Select ${BULK_MAX_IDS} items or fewer at a time.`,
        );
    }
    return ids;
}
