// `bun run parity:record` — refuses.
//
// It recorded what the TypeScript server did for every tool in both protocol
// eras, and that server is gone: the api serves every tool now, and the goldens
// under apps/api/tests/parity/goldens/ are the record it is held to. Nothing can
// make them again, so they stay as they are; a golden that seems wrong is a
// question for the owner, never an edit by hand.

/** A Monday, 09:00 in New York: the instant every recording ran at. */
export const DEFAULT_INSTANT = "2026-11-30T14:00:00.000Z";

export const RECORD_REFUSAL =
    "parity:record cannot run: the TypeScript recorder was retired with the old TypeScript server whose tools it recorded. " +
    "The tool goldens in apps/api/tests/parity/goldens/ stay as recorded; the api's test_parity.py replays them. " +
    "Page goldens are still recorded by `bun run parity:pages`.";

if (import.meta.main) {
    console.error(RECORD_REFUSAL);
    process.exit(2);
}
