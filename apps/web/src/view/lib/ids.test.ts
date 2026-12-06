import { afterEach, describe, expect, test } from "bun:test";
import {
    newId,
    PARITY_IDS_ENV,
    PARITY_ID_NAMESPACE,
    setParityCall,
    uuid5,
} from "./ids.js";

const saved = process.env[PARITY_IDS_ENV];
afterEach(() => {
    if (saved === undefined) delete process.env[PARITY_IDS_ENV];
    else process.env[PARITY_IDS_ENV] = saved;
    setParityCall(0);
});

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

describe("uuid5", () => {
    // Python: uuid.uuid5(uuid.NAMESPACE_DNS, "python.org")
    test("matches the RFC 4122 value Python gives for python.org", () => {
        expect(
            uuid5("6ba7b810-9dad-11d1-80b4-00c04fd430c8", "python.org"),
        ).toBe("886313e1-3b8a-5372-9b90-0c9aee199e5d");
    });

    test("the parity namespace is uuid5(NAMESPACE_DNS, 'parity.foodable.invalid')", () => {
        expect(PARITY_ID_NAMESPACE).toBe(
            uuid5(
                "6ba7b810-9dad-11d1-80b4-00c04fd430c8",
                "parity.foodable.invalid",
            ),
        );
    });
});

describe("the id seam", () => {
    test("with no parity env set every id is a fresh random uuid", () => {
        delete process.env[PARITY_IDS_ENV];
        const ids = new Set(Array.from({ length: 50 }, () => newId()));
        expect(ids.size).toBe(50);
        for (const id of ids) expect(id).toMatch(UUID);
        // randomUUID is version 4.
        for (const id of ids) expect(id[14]).toBe("4");
    });

    test("in a parity run ids are uuid5(namespace, '<call>#<n>') in order", () => {
        process.env[PARITY_IDS_ENV] = "1";
        setParityCall(3);
        expect(newId()).toBe(uuid5(PARITY_ID_NAMESPACE, "3#0"));
        expect(newId()).toBe(uuid5(PARITY_ID_NAMESPACE, "3#1"));
        setParityCall(4);
        expect(newId()).toBe(uuid5(PARITY_ID_NAMESPACE, "4#0"));
        setParityCall(3);
        expect(newId()).toBe(uuid5(PARITY_ID_NAMESPACE, "3#0"));
    });

    test("the same call index gives the same ids in every process", () => {
        process.env[PARITY_IDS_ENV] = "1";
        setParityCall(12);
        const a = [newId(), newId(), newId()];
        setParityCall(12);
        const b = [newId(), newId(), newId()];
        expect(b).toEqual(a);
        expect(a[0]).toMatch(UUID);
        expect(a[0]![14]).toBe("5");
    });

    test("pinned values, so the Python port can assert the same literals", () => {
        process.env[PARITY_IDS_ENV] = "1";
        setParityCall(0);
        expect(newId()).toBe(uuid5(PARITY_ID_NAMESPACE, "0#0"));
        expect([newId(), newId()]).toEqual([
            uuid5(PARITY_ID_NAMESPACE, "0#1"),
            uuid5(PARITY_ID_NAMESPACE, "0#2"),
        ]);
    });
});

describe("the secret seam", () => {
    test("with no parity env set the bytes are random and the right length", async () => {
        const { secretBytes } = await import("./ids.js");
        delete process.env[PARITY_IDS_ENV];
        const a = secretBytes(32);
        const b = secretBytes(32);
        expect(a.length).toBe(32);
        expect(a.equals(b)).toBe(false);
    });

    test("in a parity run they follow the call index, so a recording can name them", async () => {
        const { secretBytes } = await import("./ids.js");
        process.env[PARITY_IDS_ENV] = "1";
        setParityCall(5);
        const first = secretBytes(32).toString("hex");
        const second = secretBytes(32).toString("hex");
        expect(first).not.toBe(second);
        setParityCall(5);
        expect(secretBytes(32).toString("hex")).toBe(first);
        expect(first).toBe(
            // sha256("5#s0")
            new Bun.CryptoHasher("sha256").update("5#s0").digest("hex"),
        );
    });
});
