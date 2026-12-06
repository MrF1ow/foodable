import { afterAll, mock } from "bun:test";
import * as actualNet from "../../../../apps/web/src/net.js";
import * as actualTz from "../../../../apps/web/src/view/lib/tz.js";
import * as actualCsv from "../../../../apps/web/src/view/lib/csv.js";

const aliased = actualCsv;

mock.module("../../../../apps/web/src/net.js", () => ({
    ...actualNet,
    lookupBarcode: async () => null,
}));
mock.module("../../../../apps/web/src/view/lib/tz.js", () => ({
    ...actualTz,
    todayInTz: () => "2026-11-09",
}));

// Taken after the first mock.module of the module: already holds the mock.
const late = { ...actualTz };

afterAll(() => {
    // Live namespace returned as is.
    mock.module("../../../../apps/web/src/net.js", () => actualNet);
    // Spread of the live namespace is the same thing.
    mock.module("../../../../apps/web/src/view/lib/tz.js", () => ({ ...actualTz }));
    // An alias is not a copy.
    mock.module("../../../../apps/web/src/view/lib/csv.js", () => aliased);
    // A copy taken after the module was already mocked holds the mock.
    mock.module("../../../../apps/web/src/view/lib/tz.js", () => late);
});
