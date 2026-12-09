import { expect, test } from "bun:test";
import { readdirSync, readFileSync } from "node:fs";
import { FLAGS } from "./view/lib/flags.js";

// The app (public/ lives here) and the repo (docs/ and .env.example live there).
const APP = new URL("../", import.meta.url);
const REPO = new URL("../../../", import.meta.url);

function read(path: string, root: URL = APP): string {
    return readFileSync(new URL(path, root), "utf8");
}

function shippedCss(): string {
    return ["public/app/", "public/app/v2/"]
        .flatMap((dir) =>
            readdirSync(new URL(dir, APP))
                .filter((name) => name.endsWith(".css"))
                .map((name) => read(`${dir}${name}`)),
        )
        .join("\n");
}

test("the app-styling vocabulary names only classes the shipped CSS still styles", () => {
    const paragraph = read("docs/agents/app-styling.md", REPO)
        .split("\n")
        .find((line) => line.startsWith("- **The vocabulary.**"));
    expect(paragraph).toBeDefined();
    const classes = [...paragraph!.matchAll(/`(\.[A-Za-z][\w-]*)`/g)].map(
        (m) => m[1]!,
    );
    expect(classes.length).toBeGreaterThan(10);
    const css = shippedCss();
    for (const cls of new Set(classes)) {
        const selector = new RegExp(`${cls.replace(".", "\\.")}(?![\\w-])`);
        expect(css, cls).toMatch(selector);
    }
});

test(".env.example's FOODABLE_FLAGS example names real flags", () => {
    const line = read(".env.example", REPO).match(
        /^#\s*FOODABLE_FLAGS=(\S+)$/m,
    );
    expect(line).not.toBeNull();
    for (const entry of line![1]!.split(",")) {
        expect(Object.keys(FLAGS), entry).toContain(entry.split(":")[0]!);
    }
});
