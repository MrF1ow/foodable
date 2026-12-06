// `bun run parity:record` — refuses (P18): the TypeScript server it recorded
// is gone. See apps/web/tests/parity/record.ts.
import { RECORD_REFUSAL } from "../../apps/web/tests/parity/record.js";

console.error(RECORD_REFUSAL);
process.exit(2);
