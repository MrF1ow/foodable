import { describe, expect, test } from "bun:test";
import { makeNormalizer, mintedIds } from "./normalize.js";

// A Monday, 09:00 in New York (UTC-5).
const INSTANT = "2026-11-30T14:00:00.000Z";
const SEED = "00000000-0000-4000-8000-060000000001";

describe("ids", () => {
    test("an id the seed does not hold is numbered by first sight; a seed id stays", () => {
        const n = makeNormalizer(INSTANT);
        const a = "11111111-1111-4111-8111-111111111111";
        const b = "22222222-2222-4222-8222-222222222222";
        expect(
            n.value({
                x: `${b} then ${a} then ${b} and ${SEED}`,
                [a]: 1,
            } as Record<string, unknown>),
        ).toEqual({
            // The key `a` sorts before `x`, so a is met first.
            x: `{{id:2}} then {{id:1}} then {{id:2}} and ${SEED}`,
            "{{id:1}}": 1,
        });
    });

    test("keys are met in sorted order, so a golden does not depend on insertion order", () => {
        const a = "11111111-1111-4111-8111-111111111111";
        const b = "22222222-2222-4222-8222-222222222222";
        expect(makeNormalizer(INSTANT).value({ z: b, a })).toEqual({
            a: "{{id:1}}",
            z: "{{id:2}}",
        });
    });

    test("masking mode names no number, so rows can be sorted before they are numbered", () => {
        const n = makeNormalizer(INSTANT, { numberIds: false });
        expect(n.text("11111111-1111-4111-8111-111111111111")).toBe("{{id}}");
    });
});

describe("ids a recorded call minted", () => {
    // Calls 0, 1 and 2 of a recording. Each id below is the one that call's seam
    // mints, worked out apart from the code: Python's uuid5 over the parity
    // namespace for newId, md5 with its 13th digit zeroed for the SQL default.
    const minted = mintedIds(["log_water#1", "get_water#1", "log_weight#1"]);
    const NEW_1_0 = "ab21511a-e4ce-5ddb-9f7b-30d33a2c5c06"; // uuid5 "1#0"
    const NEW_1_1 = "47272c2c-d95d-54f9-90ce-e7bd0f529471"; // uuid5 "1#1"
    const NEW_2_0 = "088743c0-de55-532d-b343-101a156869c9"; // uuid5 "2#0"
    const SQL_2_1 = "19055251-3f59-04c2-fa58-7f2bfadfbab7"; // md5 "2#1"
    const MADE_UP = "11111111-1111-4111-8111-111111111111";

    test("an id is named by the call that minted it and its ordinal in any later call", () => {
        const n = makeNormalizer(INSTANT, { minted: { ids: minted, upTo: 2 } });
        expect(n.text(`${NEW_1_1} ${NEW_1_0} ${NEW_2_0} ${SQL_2_1}`)).toBe(
            "{{id:get_water#1/1}} {{id:get_water#1/0}} {{id:log_weight#1/0}} {{id:log_weight#1/db1}}",
        );
    });

    test("a made-up id or one a later call mints is numbered so it never reads as a minted one", () => {
        const n = makeNormalizer(INSTANT, { minted: { ids: minted, upTo: 1 } });
        expect(n.text(`${NEW_2_0} ${MADE_UP} ${NEW_1_0}`)).toBe(
            "{{id:1}} {{id:2}} {{id:get_water#1/0}}",
        );
    });

    test("a mask names a minted id and no other so rows sort one way in every era", () => {
        const n = makeNormalizer(INSTANT, {
            numberIds: false,
            minted: { ids: minted, upTo: 2 },
        });
        expect(n.text(`${NEW_1_0} ${MADE_UP}`)).toBe(
            "{{id:get_water#1/0}} {{id}}",
        );
    });
});

describe("clock values", () => {
    const n = () => makeNormalizer(INSTANT);

    test("an instant is days from the frozen local day and the household's wall time, then its written form", () => {
        expect(n().text("2026-11-30T14:00:00.000Z")).toBe(
            "{{ts:+0d 09:00:00|YYYY-MM-DDTHH:MM:SS.fffZ}}",
        );
        expect(n().text("2026-11-30T13:59:00+00:00")).toBe(
            "{{ts:+0d 08:59:00|YYYY-MM-DDTHH:MM:SS+00:00}}",
        );
        expect(n().text("2026-12-01T02:00:00Z")).toBe(
            "{{ts:+0d 21:00:00|YYYY-MM-DDTHH:MM:SSZ}}",
        );
        expect(n().text("2026-11-29 14:00:00+00")).toBe(
            "{{ts:-1d 09:00:00|YYYY-MM-DD HH:MM:SS+00}}",
        );
        expect(n().text("2026-11-30T14:00:00.250Z")).toBe(
            "{{ts:+0d 09:00:00.250|YYYY-MM-DDTHH:MM:SS.fffZ}}",
        );
    });

    // The risk the goldens exist to catch: the same instant written another
    // way is a real difference, so each written form keeps its own placeholder.
    test("every written form of one instant stays a different placeholder", () => {
        const forms = [
            "2026-11-30T14:00:00Z",
            "2026-11-30T14:00:00.000Z",
            "2026-11-30T14:00:00.000000Z",
            "2026-11-30T14:00:00+00:00",
            "2026-11-30T14:00:00.000+00:00",
            "2026-11-30T14:00:00.000000+00:00",
            "2026-11-30T14:00:00+0000",
            "2026-11-30T14:00:00+00",
            "2026-11-30 14:00:00+00:00",
            "2026-11-30T14:00+00:00",
            "2026-11-30T09:00:00-05:00",
            "2026-11-30T09:00:00-0500",
            "2026-11-30T09:00:00-05",
            "2026-11-30 09:00:00-05:00",
            "2026-11-30T23:00:00+09:00",
        ];
        const out = forms.map((f) => n().text(f));
        expect(new Set(out).size).toBe(forms.length);
        // They are one instant, and the day and wall time say so.
        for (const o of out) expect(o).toMatch(/^\{\{ts:\+0d 09:00:00\|/);
    });

    test("an offset written in the household's own zone reads the same on either side of a daylight-saving change", () => {
        // 2026-10-31 is still summer time in New York (-04:00), 2026-11-30 is
        // winter time (-05:00): both are "the local offset", and that is the
        // lexical form a recording must not change with the season.
        expect(n().text("2026-10-31T09:00:00-04:00")).toBe(
            "{{ts:-30d 09:00:00|YYYY-MM-DDTHH:MM:SS[local hh:mm]}}",
        );
        expect(n().text("2026-11-30T09:00:00-05:00")).toBe(
            "{{ts:+0d 09:00:00|YYYY-MM-DDTHH:MM:SS[local hh:mm]}}",
        );
        expect(n().text("2026-11-30T09:00:00-0500")).toBe(
            "{{ts:+0d 09:00:00|YYYY-MM-DDTHH:MM:SS[local hhmm]}}",
        );
        // Another zone, or the wrong sign, is its own written offset.
        expect(n().text("2026-11-30T23:00:00+09:00")).toBe(
            "{{ts:+0d 09:00:00|YYYY-MM-DDTHH:MM:SS+09:00}}",
        );
        expect(n().text("2026-11-30T19:00:00+05:00")).toBe(
            "{{ts:+0d 09:00:00|YYYY-MM-DDTHH:MM:SS+05:00}}",
        );
    });

    test("log_water's instant printed in the household's zone is not the golden's text", () => {
        // What tools/water.ts prints today, and the same instant written as
        // Python's astimezone() would: the recording must tell them apart.
        const today = n().text("2026-11-30T13:59:00+00:00");
        const local = n().text("2026-11-30T08:59:00-05:00");
        expect(local).not.toBe(today);
    });

    test("a time before a daylight-saving change reads as the same wall time", () => {
        // 30 days earlier it was still summer time in New York: 09:00 EDT is
        // 13:00 UTC, and it must read as the same 09:00 as any other day.
        expect(n().text("2026-10-31T13:00:00Z")).toBe(
            "{{ts:-30d 09:00:00|YYYY-MM-DDTHH:MM:SSZ}}",
        );
    });

    test("a date is days from the frozen local day", () => {
        expect(n().text("2026-12-03")).toBe("{{date:+3}}");
        expect(n().text("from 2026-11-24 to 2026-11-30")).toBe(
            "from {{date:-6}} to {{date:+0}}",
        );
    });

    test("a month and day with no year is read nearest the frozen day, in the form it was written", () => {
        expect(n().text("Nov 29 · expired")).toBe("{{md:-1|Mon D}} · expired");
        expect(n().text("Mon 30 Nov")).toBe("Mon {{md:+0|D Mon}}");
        expect(n().text("Tue, Dec 1")).toBe("Tue, {{md:+1|Mon D}}");
        // Across the year end, Jan 2 is 33 days on, not 332 days back.
        expect(n().text("Jan 2")).toBe("{{md:+33|Mon D}}");
    });

    test("every written form of one month and day stays a different placeholder", () => {
        const forms = [
            "Dec 1",
            "Dec 01",
            "1 Dec",
            "01 Dec",
            "December 1",
            "1 December",
        ];
        const out = forms.map((f) => n().text(f));
        expect(new Set(out).size).toBe(forms.length);
        expect(out).toEqual([
            "{{md:+1|Mon D}}",
            "{{md:+1|Mon DD}}",
            "{{md:+1|D Mon}}",
            "{{md:+1|DD Mon}}",
            "{{md:+1|Month D}}",
            "{{md:+1|D Month}}",
        ]);
    });

    test("a word that only starts like a month is not one", () => {
        expect(n().text("1 notice marked read, 2 Marinades")).toBe(
            "1 notice marked read, 2 Marinades",
        );
    });

    test("the source's own example date stays as written", () => {
        expect(n().text("A plan date must be a day like 2026-11-12.")).toBe(
            "A plan date must be a day like 2026-11-12.",
        );
        expect(n().text("on 2026-11-12")).toBe("on {{date:-18}}");
    });

    test("an export link keeps its user and loses its time and signature", () => {
        const link =
            "e1.00000000-0000-4000-8000-010000000001.1796137200." +
            "a".repeat(64);
        expect(n().text(`/exports/${link}`)).toBe(
            "/exports/e1.00000000-0000-4000-8000-010000000001.{{ts:+1d 10:00:00}}.{{hmac}}",
        );
    });

    test("a derived idempotency key keeps its prefix and loses its digest", () => {
        expect(n().text(`auto:${"b".repeat(64)}`)).toBe("auto:{{digest}}");
        expect(n().text(`import:${"c".repeat(64)}:2`)).toBe(
            "import:{{digest}}:2",
        );
    });

    test("with rawDigests a derived key keeps its digest so a wrong derivation shows", () => {
        const raw = makeNormalizer(INSTANT, { rawDigests: true });
        const key = `auto:${"b".repeat(64)}`;
        expect(raw.text(key)).toBe(key);
    });

    test("two instants a whole number of days apart give the same text", () => {
        const a = makeNormalizer("2026-11-30T14:00:00.000Z");
        const b = makeNormalizer("2026-12-28T14:00:00.000Z");
        expect(a.text("Expires 2026-12-03, logged 2026-11-30T13:00:00Z")).toBe(
            b.text("Expires 2026-12-31, logged 2026-12-28T13:00:00Z"),
        );
    });

    test("the placeholders are safe inside HTML and JSON", () => {
        const text = n().text("<p>2026-12-03 Nov 29 2026-11-30T14:00:00Z</p>");
        expect(text).not.toMatch(/<(?!\/?p>)/);
    });
});
