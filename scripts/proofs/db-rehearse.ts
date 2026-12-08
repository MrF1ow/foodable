// Flow proof `db-rehearse` (.flow/blueprint.yaml): rehearse a pull request's
// migrations on a copy of production's data before it merges.
//
//   FLOW_PROOF_HEAD_DIR=<head checkout> bun scripts/proofs/db-rehearse.ts
//
// Flow runs this from a clean checkout of the base branch, with the pull
// request's tree as FLOW_PROOF_HEAD_DIR (read-only data). Only the base's
// scripts run: scripts/db-rehearse.ts reads production's migration history
// and a data-only dump through `railway ssh` (read-only), and
// scripts/migration-dryrun.ts applies the head's migration files to a
// throwaway local Postgres. The pull request's code never runs, so it never
// sees production credentials; its SQL only reaches the throwaway cluster.
//
// stdout is one JSON object, flow's proof report:
//   {"checks":[{"name":"history","ok":…,"detail":…},{"name":"applies",…}]}
// The rehearsal's own output goes to stderr.

import { join } from "node:path";

export type Check = { name: string; ok: boolean; detail: string };
export type Report = { checks: Check[] };

const MAX_DETAIL = 1200;

const ROOT = new URL("../..", import.meta.url).pathname;

/** The arguments for `bun`: the base's db-rehearse on the head's migrations. */
export function rehearsalArgs(root: string, head: string): string[] {
    return [
        `${root}scripts/db-rehearse.ts`,
        "--migrations-dir",
        join(head, "db/migrations"),
    ];
}

function tail(text: string): string {
    const lines = text
        .split("\n")
        .map((l) => l.trimEnd())
        .filter((l) => l.trim() !== "");
    const out = lines.slice(-12).join("\n");
    return out.length > MAX_DETAIL ? out.slice(-MAX_DETAIL) : out;
}

function line(text: string, prefix: string): string | undefined {
    return text
        .split("\n")
        .map((l) => l.trim())
        .find((l) => l.startsWith(prefix));
}

/**
 * The proof report for a rehearsal that exited with `code` (null: it never
 * ran) and printed `output`. Passing needs exit 0 and a recognised outcome
 * line, so a run that stops early or prints something unexpected fails.
 */
export function report(code: number | null, output: string): Report {
    const nothing = line(output, "nothing pending:");
    const pending = line(output, "pending on production:");
    const historyOk =
        code !== null && (nothing !== undefined || pending !== undefined);
    const history: Check = {
        name: "history",
        ok: historyOk,
        detail: historyOk ? (nothing ?? pending)! : tail(output),
    };
    let applies: Check;
    if (!historyOk) {
        applies = {
            name: "applies",
            ok: false,
            detail: "not run: production's history and the PR's migrations do not line up",
        };
    } else if (code === 0 && nothing !== undefined) {
        applies = { name: "applies", ok: true, detail: nothing };
    } else if (code === 0 && line(output, "dry run passed") !== undefined) {
        applies = { name: "applies", ok: true, detail: tail(output) };
    } else {
        applies = { name: "applies", ok: false, detail: tail(output) };
    }
    return { checks: [history, applies] };
}

async function main(): Promise<Report> {
    const head = process.env.FLOW_PROOF_HEAD_DIR;
    if (!head) return report(null, "FLOW_PROOF_HEAD_DIR is not set");
    const child = Bun.spawn([process.execPath, ...rehearsalArgs(ROOT, head)], {
        stdin: "ignore",
        stdout: "pipe",
        stderr: "pipe",
    });
    const [out, err, code] = await Promise.all([
        new Response(child.stdout).text(),
        new Response(child.stderr).text(),
        child.exited,
    ]);
    process.stderr.write(out + err);
    return report(code, `${out}\n${err}`);
}

if (import.meta.main) {
    let result: Report;
    try {
        result = await main();
    } catch (e) {
        result = report(null, e instanceof Error ? e.message : String(e));
    }
    console.log(JSON.stringify(result));
}
