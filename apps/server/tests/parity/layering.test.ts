// P2 layering rule: the db adapters and the web app never reach into the MCP
// layer. The Python api is ported domain by domain, and a `db/` or `web/` file
// that imports `mcp/` would drag tool code into every domain's port.
//
// `settings-ai.db.test.ts` keeps `handleMcp` until the AI-connections page is
// rewired (a test file, so the rule does not bind it).
import { expect, test } from "bun:test";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";

const SRC = join(import.meta.dir, "..", "..", "src");

function sourceFiles(dir: string): string[] {
    const out: string[] = [];
    for (const name of readdirSync(dir)) {
        const path = join(dir, name);
        if (statSync(path).isDirectory()) out.push(...sourceFiles(path));
        else if (name.endsWith(".ts") && !name.endsWith(".test.ts"))
            out.push(path);
    }
    return out;
}

/** Every module specifier a file imports, exports from or dynamically imports. */
function specifiers(text: string): string[] {
    const found: string[] = [];
    const pattern =
        /(?:\bfrom\s+|\bimport\s*\(\s*|\bimport\s+)["']([^"']+)["']/g;
    for (let m = pattern.exec(text); m; m = pattern.exec(text)) {
        found.push(m[1]!);
    }
    return found;
}

function importsMcp(file: string): string[] {
    const dir = join(file, "..");
    return specifiers(readFileSync(file, "utf8")).filter((spec) => {
        if (!spec.startsWith(".")) return false;
        const target = relative(SRC, join(dir, spec));
        return /^mcp(\.js|\.ts)?$/.test(target) || target.startsWith("mcp/");
    });
}

test("the scan sees the layers it guards", () => {
    expect(sourceFiles(join(SRC, "db")).length).toBeGreaterThan(20);
    expect(sourceFiles(join(SRC, "web")).length).toBeGreaterThan(50);
});

test("no non-test file under db/ or web/ imports from mcp/", () => {
    const leaks = [
        ...sourceFiles(join(SRC, "db")),
        ...sourceFiles(join(SRC, "web")),
    ]
        .flatMap((file) =>
            importsMcp(file).map((spec) => `${relative(SRC, file)} -> ${spec}`),
        )
        .sort();
    expect(leaks).toEqual([]);
});

test("domain/ never imports mcp/ or web/ either", () => {
    const leaks = sourceFiles(join(SRC, "domain"))
        .flatMap((file) => {
            const dir = join(file, "..");
            return specifiers(readFileSync(file, "utf8"))
                .filter((spec) => spec.startsWith("."))
                .filter((spec) => {
                    const target = relative(SRC, join(dir, spec));
                    return (
                        target.startsWith("mcp/") ||
                        target.startsWith("web/") ||
                        /^mcp(\.js|\.ts)?$/.test(target)
                    );
                })
                .map((spec) => `${relative(SRC, file)} -> ${spec}`);
        })
        .sort();
    expect(leaks).toEqual([]);
});
