// The commands that record (`parity:record`, `parity:pages`, `parity:fixtures`)
// need the parity seams on: the frozen clock and the repeatable ids. The seams
// are off wherever NODE_ENV=production or RAILWAY_ENVIRONMENT is set (the image,
// a `railway run` or `railway ssh` shell), whatever else is set
// (src/domain/parity-seams.ts). A recording made there would run on the real
// clock with random ids, say it wrote the goldens and exit 0, and without --out
// it would replace the committed goldens with unstable ones. So each command
// calls `startParityRun` first and refuses to start.
import {
    parityAllowed,
    PARITY_RUN_ENV,
} from "../../src/view/lib/parity-seams.js";

type Env = Record<string, string | undefined>;

/** The two variables that turn the seams off, whatever else is set. */
const DEPLOY_VARIABLES = ["NODE_ENV", "RAILWAY_ENVIRONMENT"] as const;

/**
 * Why `script` may not record in this environment, or null when it may. Asks
 * with the run variable set, the way `startParityRun` leaves it. Sets nothing.
 */
export function parityRunRefusal(
    script: string,
    env: Env = process.env,
): string | null {
    if (parityAllowed({ ...env, [PARITY_RUN_ENV]: "1" })) return null;
    const culprits = [
        env.NODE_ENV === "production" ? "NODE_ENV=production" : null,
        env.RAILWAY_ENVIRONMENT
            ? `RAILWAY_ENVIRONMENT=${env.RAILWAY_ENVIRONMENT}`
            : null,
    ].filter((c): c is string => c !== null);
    return (
        `${script} refuses to run: ${culprits.join(" and ")} is set, which turns the parity seams off ` +
        `(the frozen clock and the repeatable ids). A recording made here would use the real clock ` +
        `and random ids, report success, and, without --out, replace the committed goldens. ` +
        `Unset ${DEPLOY_VARIABLES.join(" and ")} (a plain shell is enough) and run it again.`
    );
}

/**
 * Marks this process as a parity run (FOODABLE_PARITY_RUN=1) and exits 1,
 * before anything is started or written, where the seams cannot take effect.
 */
export function startParityRun(script: string, env: Env = process.env): void {
    env[PARITY_RUN_ENV] = "1";
    const refusal = parityRunRefusal(script, env);
    if (refusal === null) return;
    console.error(refusal);
    process.exit(1);
}
