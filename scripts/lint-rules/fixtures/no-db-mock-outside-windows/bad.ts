import * as bt from "bun:test";
import { mock } from "bun:test";

// Not a sanctioned window: this file must not stub a db module.
mock.module("../../../../apps/server/src/db/tokens.js", () => ({}));
mock.module("../../../../apps/server/src/db/sql", () => ({}));
mock.module("../../../../apps/server/src/db/testing/pg.js", () => ({}));
bt.mock.module("../../../../apps/server/src/db/users.js", () => ({}));
