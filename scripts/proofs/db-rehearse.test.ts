import { describe, expect, test } from "bun:test";
import { rehearsalArgs, report } from "./db-rehearse.ts";

const byName = (r: ReturnType<typeof report>) =>
    Object.fromEntries(r.checks.map((c) => [c.name, c.ok]));

describe("rehearsalArgs", () => {
    test("runs the base's db-rehearse on the head's migrations", () => {
        expect(rehearsalArgs("/base/", "/head")).toEqual([
            "/base/scripts/db-rehearse.ts",
            "--migrations-dir",
            "/head/db/migrations",
        ]);
    });
});

describe("report", () => {
    test("declares exactly the history and applies checks", () => {
        expect(report(0, "").checks.map((c) => c.name)).toEqual([
            "history",
            "applies",
        ]);
    });

    test("nothing pending passes both", () => {
        const r = report(
            0,
            "nothing pending: production has applied all 103 migrations in this checkout (latest 20261128120000)\n",
        );
        expect(byName(r)).toEqual({ history: true, applies: true });
        expect(r.checks[1]!.detail).toContain("nothing pending");
    });

    test("a passing dry run passes both", () => {
        const r = report(
            0,
            "pending on production: 1 (20261201000000)\n  ok   20261201000000_x.sql\n\ndry run passed\n",
        );
        expect(byName(r)).toEqual({ history: true, applies: true });
        expect(r.checks[0]!.detail).toContain("pending on production: 1");
    });

    test("a failing migration fails applies only", () => {
        const r = report(
            1,
            "pending on production: 1 (20261201000000)\n  FAIL 20261201000000_x.sql\nERROR: syntax error\n",
        );
        expect(byName(r)).toEqual({ history: true, applies: false });
        expect(r.checks[1]!.detail).toContain("FAIL 20261201000000_x.sql");
    });

    test("a history problem fails both, applies as not run", () => {
        const r = report(
            1,
            "production has applied 20261202000000, which this checkout does not have; rebase on origin/main\n",
        );
        expect(byName(r)).toEqual({ history: false, applies: false });
        expect(r.checks[0]!.detail).toContain("rebase on origin/main");
        expect(r.checks[1]!.detail).toContain("not run");
    });

    test("exit 0 without a recognised outcome never passes", () => {
        expect(byName(report(0, "something else\n"))).toEqual({
            history: false,
            applies: false,
        });
    });

    test("a missing head directory fails both", () => {
        expect(byName(report(null, "FLOW_PROOF_HEAD_DIR is not set"))).toEqual({
            history: false,
            applies: false,
        });
    });

    test("detail is bounded", () => {
        const r = report(
            1,
            `pending on production: 1 (x)\n${"e".repeat(5000)}`,
        );
        expect(r.checks[1]!.detail.length).toBeLessThanOrEqual(1200);
    });
});
