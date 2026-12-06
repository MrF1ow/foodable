import * as bt from "bun:test";
import { mock } from "bun:test";

// Not a sanctioned window: this file must not stub a db module.
mock.module("../../../../apps/web/src/db/tokens.js", () => ({}));
mock.module("../../../../apps/web/src/db/sql", () => ({}));
mock.module("../../../../apps/web/src/db/testing/pg.js", () => ({}));
bt.mock.module("../../../../apps/web/src/db/users.js", () => ({}));
