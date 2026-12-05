// No recording touches the network. Open Food Facts answers from canned JSON
// (the same files the Python replay serves, apps/api/tests/fixtures/off/), the
// local api the web reads from (`API_URL`) answers for itself, and every other
// host is refused the way an unreachable one is.
import { readFileSync } from "node:fs";
import { join } from "node:path";

/** The canned Open Food Facts answers, shared with the api's tests and its parity runs. */
export const OFF_FIXTURES_DIR = join(
    import.meta.dir,
    "..",
    "..",
    "..",
    "api",
    "tests",
    "fixtures",
    "off",
);

function json(body: unknown, status = 200): Response {
    return new Response(JSON.stringify(body), {
        status,
        headers: { "content-type": "application/json" },
    });
}

export function installNetworkStub(): () => void {
    const real = globalThis.fetch;
    const stub = (async (input: Request | string | URL, init?: RequestInit) => {
        const url = new URL(
            typeof input === "string" || input instanceof URL
                ? String(input)
                : input.url,
        );
        if (url.hostname === "parity.local") {
            return real(input as Request, init);
        }
        // The real api the web reads from (P15), on this machine.
        const api = process.env.API_URL;
        if (api && url.origin === new URL(api).origin) {
            return real(input as Request, init);
        }
        if (url.hostname === "world.openfoodfacts.org") {
            const product = /\/api\/v2\/product\/(\d+)\.json$/.exec(
                url.pathname,
            );
            if (product) {
                try {
                    return json(
                        JSON.parse(
                            readFileSync(
                                join(
                                    OFF_FIXTURES_DIR,
                                    `product-${product[1]}.json`,
                                ),
                                "utf8",
                            ),
                        ),
                    );
                } catch {
                    return json({
                        status: 0,
                        status_verbose: "product not found",
                    });
                }
            }
            if (url.pathname === "/cgi/search.pl") {
                return json(
                    JSON.parse(
                        readFileSync(
                            join(OFF_FIXTURES_DIR, "search.json"),
                            "utf8",
                        ),
                    ),
                );
            }
        }
        throw new TypeError(`parity run: network is off (${url.hostname})`);
    }) as typeof fetch;
    globalThis.fetch = stub;
    return () => {
        globalThis.fetch = real;
    };
}
