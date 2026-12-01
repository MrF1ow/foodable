/**
 * The one clock every writer and reader in the app asks for the time.
 *
 * Outside a parity run it is the wall clock and nothing else: `now()` is
 * `new Date()` and `nowMs()` is `Date.now()`. A parity run (`bun run
 * parity:record`, `bun run parity:pages`) sets FOODABLE_PARITY_NOW to one ISO
 * instant, a Monday, and every read answers it, so a recording made on any day
 * is byte-identical (weekday names, "days left", expiry windows, the clock line
 * the agent sees).
 *
 * The seam is honoured only in a test or a parity run, never in the deploy
 * (parity-seams.ts): FOODABLE_PARITY_NOW set in the running service is ignored
 * here and refused at startup.
 *
 * SQL has no function here on purpose: the production statements keep their
 * `now()`. A parity database shadows it with `scripts/parity/clock.sql`, which
 * reads the same instant from the `foodable.now` setting.
 *
 * Not for timers: a deadline, a TTL cache, a rate-limit window or a duration
 * measures the real passage of time and keeps `Date.now()` / `performance.now()`.
 */

import { parityAllowed, PARITY_NOW_ENV } from "./parity-seams.js";

export { PARITY_NOW_ENV };

let parsedFrom: string | undefined;
let parsedMs = 0;

function frozenMs(): number | null {
    const raw = process.env[PARITY_NOW_ENV];
    if (!raw || !parityAllowed()) return null;
    if (raw !== parsedFrom) {
        const ms = Date.parse(raw);
        if (Number.isNaN(ms)) {
            throw new Error(
                `${PARITY_NOW_ENV} must be an ISO instant, got "${raw}"`,
            );
        }
        parsedFrom = raw;
        parsedMs = ms;
    }
    return parsedMs;
}

/** The current instant. A new Date on every call, so callers may mutate it. */
export function now(): Date {
    const ms = frozenMs();
    return ms === null ? new Date() : new Date(ms);
}

/** The current instant in epoch milliseconds. */
export function nowMs(): number {
    return frozenMs() ?? Date.now();
}
