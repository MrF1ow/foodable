// `bun run parity:fixtures` — refuses.
//
// It wrote the values only the TypeScript server could make (its password
// hashes, export links, advisory lock keys, idempotency digests and the id
// seam's first ids) as JSON under apps/api/tests/fixtures/, for the Python
// api's tests to read. That server is gone, so the files stay as it last wrote
// them at d3bb0311; apps/web/tests/parity/fixtures.test.ts checks what can
// still be checked without it.

export const FIXTURES_REFUSAL =
    "parity:fixtures cannot run: the TypeScript recorder was retired with the old TypeScript server it asked for hashes, links, lock keys and digests. " +
    "The files in apps/api/tests/fixtures/ stay as it wrote them; the api's tests read them as they are.";

if (import.meta.main) {
    console.error(FIXTURES_REFUSAL);
    process.exit(2);
}
