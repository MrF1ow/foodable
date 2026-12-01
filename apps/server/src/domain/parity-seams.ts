/**
 * Where the parity seams (the frozen clock in `clock.ts`, the repeatable ids
 * and secrets in `ids.ts`) may take effect: in a test, or in a run of the
 * parity scripts, and never in the deploy.
 *
 * They exist so a recording of today's server can be made again byte for byte.
 * In the household's service the same variables would be harmful: a frozen
 * clock, and ids and share-link and invite tokens that repeat after every
 * restart and can be guessed. So a seam is honoured only when
 *
 *   - the process is a test (`bun test` sets NODE_ENV=test, or BUN_ENV=test),
 *     or the parity scripts say so with FOODABLE_PARITY_RUN=1; and
 *   - it is not a production-like process: the image runs with
 *     NODE_ENV=production and Railway sets RAILWAY_ENVIRONMENT, and either
 *     one turns every seam off, whatever else is set.
 *
 * The entrypoint calls `assertParitySeamsAllowed()` and refuses to start when
 * a parity variable is set where it may not be, so a stray variable is loud
 * instead of being quietly ignored.
 */

export const PARITY_NOW_ENV = "FOODABLE_PARITY_NOW";
export const PARITY_IDS_ENV = "FOODABLE_PARITY_IDS";
/** Set to 1 by `bun run parity:record`, `parity:pages` and `parity:fixtures`. */
export const PARITY_RUN_ENV = "FOODABLE_PARITY_RUN";

type Env = Record<string, string | undefined>;

/** True in a test or a parity run, false in the deploy. */
export function parityAllowed(env: Env = process.env): boolean {
    if (env.RAILWAY_ENVIRONMENT || env.NODE_ENV === "production") return false;
    return (
        env.NODE_ENV === "test" ||
        env.BUN_ENV === "test" ||
        env[PARITY_RUN_ENV] === "1"
    );
}

/**
 * Throws when a parity variable is set (any non-empty value, "0" too) where a
 * seam may not take effect. Called once, at startup.
 */
export function assertParitySeamsAllowed(env: Env = process.env): void {
    if (parityAllowed(env)) return;
    const set = [PARITY_NOW_ENV, PARITY_IDS_ENV, PARITY_RUN_ENV].filter(
        (name) => env[name],
    );
    if (set.length === 0) return;
    throw new Error(
        `${set.join(" and ")} ${set.length === 1 ? "is" : "are"} set, but the parity seams are for tests and parity runs only: ` +
            `a frozen clock and repeatable ids and tokens do not belong in the running service. ` +
            `Unset ${set.length === 1 ? "it" : "them"}.`,
    );
}
