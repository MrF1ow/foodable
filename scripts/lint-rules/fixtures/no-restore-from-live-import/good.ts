import { afterAll, mock } from "bun:test";
import * as actualNet from "../../../../apps/web/src/net.js";
import * as actualTz from "../../../../apps/web/src/view/lib/tz.js";

// Snapshot BEFORE mock.module runs.
const realNet = { ...actualNet };
const realTz = { ...actualTz };

// A stub that spreads the real exports and overrides one is a mock, not a restore.
mock.module("../../../../apps/web/src/net.js", () => ({
    ...actualNet,
    lookupBarcode: async () => null,
}));
mock.module("../../../../apps/web/src/view/lib/tz.js", () => ({
    ...actualTz,
    todayInTz: () => "2026-11-09",
}));

afterAll(() => {
    mock.module("../../../../apps/web/src/net.js", () => realNet);
    mock.module("../../../../apps/web/src/view/lib/tz.js", () => realTz);
});
