/**
 * The one place the app makes a row id.
 *
 * Outside a parity run `newId()` is `crypto.randomUUID()`. A parity run sets
 * FOODABLE_PARITY_IDS=1 (with FOODABLE_PARITY_RUN=1, or under `bun test`) and
 * the recorder calls `setParityCall(<call index>)` before each call it makes,
 * and then every id is
 * `uuid5(PARITY_ID_NAMESPACE, "<call index>#<n>")`, `n` counting the ids that
 * call made. Two recordings, and the Python api's replay, then create the same
 * ids in the same order, so rows that are read `order by created_at, id` (every
 * row a batch writes shares one `created_at`) come back in one order.
 */
import { createHash, randomBytes, randomUUID } from "node:crypto";
import { parityAllowed, PARITY_IDS_ENV } from "./parity-seams.js";

export { PARITY_IDS_ENV };

/**
 * Whether this process makes repeatable ids: FOODABLE_PARITY_IDS is exactly 1
 * and this is a test or a parity run. In the deploy it never is, so a
 * restarted service cannot repeat an id or a token (parity-seams.ts).
 */
function repeatable(): boolean {
    const raw = process.env[PARITY_IDS_ENV];
    return raw === "1" && parityAllowed();
}

const DNS_NAMESPACE = "6ba7b810-9dad-11d1-80b4-00c04fd430c8";

/** RFC 4122 version 5: SHA-1 of the namespace bytes then the name. */
export function uuid5(namespace: string, name: string): string {
    const ns = Buffer.from(namespace.replace(/-/g, ""), "hex");
    const hash = createHash("sha1").update(ns).update(name, "utf8").digest();
    const bytes = hash.subarray(0, 16);
    bytes[6] = (bytes[6]! & 0x0f) | 0x50;
    bytes[8] = (bytes[8]! & 0x3f) | 0x80;
    const hex = bytes.toString("hex");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

/** uuid5(NAMESPACE_DNS, "parity.foodable.invalid"). */
export const PARITY_ID_NAMESPACE = "887d0ea7-3a11-5c73-9e62-07b97e42f916";

// Per instance by design: the parity recorder's call counter, which only a
// parity run reads. Production never sets FOODABLE_PARITY_IDS, and ignores it.
let callIndex = 0;
let issued = 0;
let secrets = 0;

/** Start call `index`: the next id is `<index>#0`. Parity runs only. */
export function setParityCall(index: number): void {
    callIndex = index;
    issued = 0;
    secrets = 0;
}

/** A new row id. */
export function newId(): string {
    if (!repeatable()) return randomUUID();
    return uuid5(PARITY_ID_NAMESPACE, `${callIndex}#${issued++}`);
}

/**
 * `size` random bytes for a secret a person is shown once (a share link's
 * token). In a parity run they are the first `size` bytes of sha256 of
 * "<call index>#s<n>", so a recording that names the secret is repeatable.
 */
export function secretBytes(size: number): Buffer {
    if (!repeatable()) return randomBytes(size);
    return createHash("sha256")
        .update(`${callIndex}#s${secrets++}`)
        .digest()
        .subarray(0, size);
}
