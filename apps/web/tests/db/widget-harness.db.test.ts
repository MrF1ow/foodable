// The widget harness's bulk_import_meals (apps/web/scripts/widget-harness.ts)
// against the real api it starts on the parity seed: Reset deletes the meals
// its imports created, so the same rows import again as new meals rather than
// as replays the api deduplicates (the api answers `results`, and the
// harness read `rows`, so Reset deleted nothing).
import { afterAll, beforeAll, expect, test } from "bun:test";
import { join } from "node:path";
import { describeDb, realApiAvailable } from "../support/db.js";

const WEB_DIR = join(import.meta.dir, "../..");

type Imported = {
    status?: string;
    summary?: { created?: number; deduplicated?: number };
    error?: string;
};

describeDb(realApiAvailable, "the widget harness's import", () => {
    let harness: Bun.Subprocess | undefined;
    let base = "";

    beforeAll(async () => {
        // A port the OS says is free, not a random guess: under parallel test
        // workers a guess can land on another worker's api or Postgres.
        const probe = Bun.serve({ port: 0, fetch: () => new Response() });
        const port = probe.port;
        probe.stop(true);
        base = `http://127.0.0.1:${port}`;
        harness = Bun.spawn(
            ["bun", "--no-env-file", "scripts/widget-harness.ts"],
            {
                cwd: WEB_DIR,
                env: { ...process.env, HARNESS_PORT: String(port) },
                stdout: "pipe",
                stderr: "inherit",
            },
        );
        const reader = (
            harness.stdout as ReadableStream<Uint8Array>
        ).getReader();
        const decoder = new TextDecoder();
        let said = "";
        while (!said.includes("widget harness on")) {
            const { done, value } = await reader.read();
            if (done) throw new Error(`the harness did not start: ${said}`);
            said += decoder.decode(value, { stream: true });
        }
        reader.releaseLock();
        // The first import starts the harness's api and database: a row of its
        // own, so the test below times only its imports.
        const warm = await fetch(`${base}/tool/bulk_import_meals`, {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({
                meals: [
                    {
                        source_line: 2,
                        description: "Harness warm-up",
                        meal_type: "snack",
                        logged_at: "2026-11-01T10:00:00",
                        calories: 100,
                    },
                ],
                expected_row_count: 1,
                expected_total_kcal: 100,
            }),
        });
        const warmed = (await warm.json()) as Imported;
        if (warmed.summary?.created !== 1) {
            throw new Error(
                `the harness's api did not import: ${JSON.stringify(warmed)}`,
            );
        }
    }, 120_000);

    afterAll(async () => {
        // SIGTERM: the harness stops its api and database before it exits.
        harness?.kill("SIGTERM");
        await harness?.exited;
    });

    async function importTwoMeals(): Promise<Imported> {
        const res = await fetch(`${base}/tool/bulk_import_meals`, {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({
                meals: [
                    {
                        source_line: 2,
                        description: "Harness oats",
                        meal_type: "breakfast",
                        logged_at: "2026-11-02T08:00:00",
                        calories: 300,
                    },
                    {
                        source_line: 3,
                        description: "Harness soup",
                        meal_type: "lunch",
                        logged_at: "2026-11-02T12:30:00",
                        calories: 250,
                    },
                ],
                expected_row_count: 2,
                expected_total_kcal: 550,
            }),
        });
        expect(res.status).toBe(200);
        return (await res.json()) as Imported;
    }

    test("Reset deletes what the harness imported, so the rows import again", async () => {
        const first = await importTwoMeals();
        expect(first.error).toBeUndefined();
        expect(first.summary?.created).toBe(2);
        // Without a reset the same rows are replays.
        expect((await importTwoMeals()).summary?.deduplicated).toBe(2);
        const reset = await fetch(`${base}/tool/reset`, { method: "POST" });
        expect(await reset.json()).toEqual({ ok: true, cleared: true });
        const again = await importTwoMeals();
        expect(again.summary).toMatchObject({ created: 2, deduplicated: 0 });
    });
});
