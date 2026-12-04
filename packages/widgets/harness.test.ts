// The widget harness (apps/server/scripts/widget-harness.ts) on a fresh
// checkout: it renders every widget with no packages/widgets/dist built, and
// each one is the bytes `bun run widgets:build` writes, so it can never show a
// stale build after a template edit.
//
// The harness runs from a copy of the files a checkout has (the harness, the
// server's src/ it imports and inlines, and this package without dist/), so the
// real dist/ in this folder, built or not, plays no part.

import { afterAll, beforeAll, expect, test } from "bun:test";
import { cp, mkdtemp, readFile, rm, symlink } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
    buildWidgets,
    REPO_ROOT,
    WIDGET_TEMPLATES,
    WIDGETS_DIR,
} from "./build.ts";

const PORT = 18841;
let checkout = "";
let built = "";
let harness: Bun.Subprocess | undefined;

beforeAll(async () => {
    checkout = await mkdtemp(join(tmpdir(), "harness-checkout-"));
    built = join(checkout, "built");
    const server = join(REPO_ROOT, "apps/server");
    await cp(
        join(server, "scripts/widget-harness.ts"),
        join(checkout, "apps/server/scripts/widget-harness.ts"),
    );
    await cp(join(server, "src"), join(checkout, "apps/server/src"), {
        recursive: true,
    });
    await cp(
        join(WIDGETS_DIR, "build.ts"),
        join(checkout, "packages/widgets/build.ts"),
    );
    await cp(join(WIDGETS_DIR, "src"), join(checkout, "packages/widgets/src"), {
        recursive: true,
    });
    await symlink(
        join(REPO_ROOT, "node_modules"),
        join(checkout, "node_modules"),
    );
    await symlink(
        join(server, "node_modules"),
        join(checkout, "apps/server/node_modules"),
    );
    // What `bun run widgets:build` would write, from the same sources.
    await buildWidgets(built);
    harness = Bun.spawn(["bun", "--no-env-file", "scripts/widget-harness.ts"], {
        cwd: join(checkout, "apps/server"),
        env: { ...process.env, HARNESS_PORT: String(PORT) },
        stdout: "pipe",
        stderr: "pipe",
    });
    // It prints its address once it listens.
    const reader = (harness.stdout as ReadableStream<Uint8Array>).getReader();
    const decoder = new TextDecoder();
    let said = "";
    while (!said.includes("widget harness on")) {
        const { done, value } = await reader.read();
        if (done) throw new Error(`the harness did not start: ${said}`);
        said += decoder.decode(value, { stream: true });
    }
    reader.releaseLock();
});

afterAll(async () => {
    harness?.kill();
    await harness?.exited;
    if (checkout) await rm(checkout, { recursive: true, force: true });
});

test("the harness renders every widget on a checkout with no build, as the build writes it", async () => {
    const manifest = JSON.parse(
        await readFile(join(built, "manifest.json"), "utf-8"),
    ) as Record<string, { file: string }>;
    for (const key of Object.keys(WIDGET_TEMPLATES)) {
        const got = await fetch(`http://127.0.0.1:${PORT}/widget/${key}`);
        expect({ key, status: got.status }).toEqual({ key, status: 200 });
        const want = await readFile(join(built, manifest[key]!.file), "utf-8");
        expect(await got.text()).toBe(want);
    }
});
