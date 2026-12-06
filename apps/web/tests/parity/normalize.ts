// Normalization of a recording. Only ids and clock values are rewritten, so a
// real difference in what a tool says or does is never hidden:
//
//   - an id a recorded call minted (`newId()`'s uuid5 of "<call index>#<n>", or
//     the clock.sql default's md5 of "<call index>#<k>") becomes
//     {{id:<call>/<n>}} or {{id:<call>/db<k>}}, named by the minting call's
//     stable id (`log_water#3`), not its place in calls.ts, so a call inserted
//     before it relabels nothing. A swapped id, one minted by the wrong call or
//     the wrong way, or one made up, no longer matches its golden. This needs
//     the calls (`mintedIds`); without them, as for the pages, and for an id no
//     call minted, an id the seed does not hold becomes {{id:N}}, N by first
//     sight;
//   - an ISO timestamp becomes {{ts:±Nd HH:MM:SS|<form>}}: days from the
//     frozen local day, the household's wall time, and the form it was written
//     in (`YYYY-MM-DDTHH:MM:SS.fffZ`, `…+00:00`, `… HH:MM:SS[local hh:mm]`);
//   - a calendar date becomes {{date:±N}}, days from the frozen local day, and
//     a month and day with no year ("Nov 29") becomes {{md:±N|<form>}}
//     (`Mon D`, `D Month`).
//
// The form stays in the placeholder because it is part of what the app says: a
// timestamp that ends in `Z` and one that ends in `+00:00` are one instant and
// two different strings, and a client of the API sees the string. Only the
// clock value (which day, which wall time) is erased, never how it is written.
// A zone that is the household's own offset at that instant is written
// `[local hh:mm]` (and `hhmm`, `hh`), so the form does not change with the
// season; any other offset is kept as written.
//
// The placeholders are {{…}} because the same text is HTML (a page golden) and
// JSON, and an angle bracket would read as a tag.
//
// Seed ids stay as they are: the seed is shared, so they name the same rows
// everywhere.
//
// A derived idempotency key (`auto:…`, `import:…`) hashes a row's content,
// time included. With `rawDigests` it is kept as it is: a tool recording runs
// at one frozen instant, so the digest is repeatable and a wrong derivation
// shows. The pages, and the masks rows are sorted by, write `{{digest}}`.
// A mask (`numberIds: false`) writes every other id as {{id}}, but still
// labels a minted one, so rows that differ only in those sort one way.
import { createHash } from "node:crypto";
import { uuid5, PARITY_ID_NAMESPACE } from "../../src/view/lib/ids.js";
import { HOUSEHOLD_TZ, localDate } from "./spec.js";

const UUID = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/g;
const SEED_PREFIX = "00000000-0000-4000-8000-";
// 2026-11-30T14:00:00(.000)(Z|+00:00|+0000|-05:00); a space may stand for the T.
const TIMESTAMP =
    /(\d{4}-\d{2}-\d{2})([T ])(\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)(Z|[+-]\d{2}(?::?\d{2})?)/g;
const CLOCK = /^\d{2}:\d{2}(:\d{2})?(?:\.(\d+))?$/;
const DATE = /\b(\d{4}-\d{2}-\d{2})\b/g;
const MONTHS =
    "Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?";
const MONTH_NAMES = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(
    " ",
);
const FULL_MONTH_NAMES =
    "January February March April May June July August September October November December".split(
        " ",
    );
// "Nov 29", "Dec 1" and "30 Nov", as the app prints a day with no year.
const MONTH_DAY = new RegExp(`\\b(${MONTHS}) (\\d{1,2})\\b`, "g");
const DAY_MONTH = new RegExp(`\\b(\\d{1,2}) (${MONTHS})\\b`, "g");
// A download link: e1.<user>.<expires, epoch seconds>.{{hmac}}.
const EXPORT_LINK = /\be1\.([0-9a-f-]{36})\.(\d{9,11})\.[0-9a-f]{64}\b/g;
// Keys the server derives by hashing a row's content, which includes its time.
const CONTENT_KEY = /\b(auto|import):[0-9a-f]{64}/g;
// Dates that are written in the app's source, as examples in a message. They
// are text, not clock values, so they stay as they are.
const SOURCE_TEXT = [
    "A plan date must be a day like 2026-11-12.",
    'with an offset such as "2026-01-05T08:30:00+02:00".',
];

export type Normalizer = {
    /** Rewrite every string in `value` (keys too). */
    value<T>(value: T): T;
    /** Rewrite one string. */
    text(text: string): string;
    /** The ids met so far that no call minted, in first-seen order. */
    readonly ids: ReadonlyMap<string, number>;
};

/** Which recorded call minted an id. */
export type MintedIds = {
    /** `<call id>/<n>` (newId) or `<call id>/db<k>` (a SQL default) for an id
     *  call `upTo` or an earlier one minted; undefined for any other. */
    label(id: string, upTo: number): string | undefined;
};

// How many ids a call is searched for at first, and at most (each search
// doubles it): no recorded call mints more than a few dozen.
const MINTED_START = 8;
const MINTED_CAP = 4096;

function md5Id(name: string): string {
    const h = createHash("md5").update(name).digest("hex");
    const v = `${h.slice(0, 12)}0${h.slice(13)}`;
    return `${v.slice(0, 8)}-${v.slice(8, 12)}-${v.slice(12, 16)}-${v.slice(16, 20)}-${v.slice(20)}`;
}

/**
 * The ids each call of a recording can mint, by its stable id: `callIds[i]` is
 * the call at index i of calls.ts (`<tool>#<k>`, as the goldens name it). The
 * two seams mint differently (domain/ids.ts newId: version 5, n from 0;
 * clock.sql gen_random_uuid: version nibble 0, k from 1), so an id's version
 * says which table to search.
 */
export function mintedIds(callIds: readonly string[]): MintedIds {
    type Form = { depth: number; found: Map<string, [number, string]> };
    const forms: Record<"5" | "0", Form> = {
        "5": { depth: 0, found: new Map() },
        "0": { depth: 0, found: new Map() },
    };
    function grow(version: "5" | "0", to: number) {
        const form = forms[version];
        for (const [i, call] of callIds.entries()) {
            for (let n = form.depth; n < to; n++) {
                const id =
                    version === "5"
                        ? uuid5(PARITY_ID_NAMESPACE, `${i}#${n}`)
                        : md5Id(`${i}#${n + 1}`);
                form.found.set(
                    id,
                    version === "5"
                        ? [i, `${call}/${n}`]
                        : [i, `${call}/db${n + 1}`],
                );
            }
        }
        form.depth = to;
    }
    return {
        label(id, upTo) {
            const version = id[14];
            if (version !== "5" && version !== "0") return undefined;
            const form = forms[version];
            if (form.depth === 0) grow(version, MINTED_START);
            let hit = form.found.get(id);
            while (hit === undefined && form.depth < MINTED_CAP) {
                grow(version, form.depth * 2);
                hit = form.found.get(id);
            }
            return hit !== undefined && hit[0] <= upTo ? hit[1] : undefined;
        },
    };
}

export function makeNormalizer(
    instant: string,
    opts: {
        numberIds?: boolean;
        /** Label minted ids by their call (see `mintedIds`); `upTo` is the
         *  index of the call being normalized. */
        minted?: { ids: MintedIds; upTo: number };
        /** Keep `auto:`/`import:` digests as they are. */
        rawDigests?: boolean;
    } = {},
): Normalizer {
    const numberIds = opts.numberIds ?? true;
    const base = Date.parse(instant);
    const baseDate = localDate(new Date(instant), HOUSEHOLD_TZ);
    const baseDay = Date.parse(`${baseDate}T00:00:00Z`);
    const ids = new Map<string, number>();

    const signed = (n: number, unit: string) =>
        `${n >= 0 ? "+" : "-"}${Math.abs(n)}${unit}`;

    const wallFormat = new Intl.DateTimeFormat("en-US", {
        timeZone: HOUSEHOLD_TZ,
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hourCycle: "h23",
    });

    /** The household's offset from UTC at `at`, in minutes (-300 in winter in New York). */
    function localOffsetMinutes(at: number): number {
        const whole = Math.floor(at / 1000) * 1000;
        const p: Record<string, string> = {};
        for (const part of wallFormat.formatToParts(new Date(whole)))
            p[part.type] = part.value;
        const wall = Date.UTC(
            Number(p.year),
            Number(p.month) - 1,
            Number(p.day),
            Number(p.hour),
            Number(p.minute),
            Number(p.second),
        );
        return Math.round((wall - whole) / 60_000);
    }

    /** How a zone was written: Z, a zero or foreign offset as is, the household's own as [local …]. */
    function zoneForm(zone: string, at: number): string {
        if (zone === "Z") return "Z";
        const style =
            zone.length === 3 ? "hh" : zone.includes(":") ? "hh:mm" : "hhmm";
        const digits = zone.slice(1).replace(":", "");
        const minutes =
            (zone[0] === "-" ? -1 : 1) *
            (Number(digits.slice(0, 2)) * 60 + Number(digits.slice(2) || 0));
        if (minutes !== 0 && minutes === localOffsetMinutes(at))
            return `[local ${style}]`;
        return zone;
    }

    // An instant as days from the frozen local day and the household's wall
    // time, so a daylight-saving change between two recordings moves nothing.
    // `form` is how the text wrote it, kept so it stays visible.
    function stamp(at: number, form?: string): string {
        const local = localDate(new Date(at), HOUSEHOLD_TZ);
        const days = Math.round(
            (Date.parse(`${local}T00:00:00Z`) - baseDay) / 86_400_000,
        );
        const parts = new Intl.DateTimeFormat("en-GB", {
            timeZone: HOUSEHOLD_TZ,
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
            hourCycle: "h23",
        }).format(new Date(at));
        const ms = ((at % 1000) + 1000) % 1000;
        return `{{ts:${signed(days, "d")} ${parts}${ms ? `.${String(ms).padStart(3, "0")}` : ""}${form ? `|${form}` : ""}}}`;
    }

    /** A month word as written: `Mon`, `Month`, or the word itself ("Sept"). */
    function monthForm(word: string): string {
        const m = MONTH_NAMES.indexOf(word.slice(0, 3));
        if (word.length === 3) return "Mon";
        return word === FULL_MONTH_NAMES[m] ? "Month" : word;
    }
    const dayForm = (day: string) =>
        day.length === 2 && day.startsWith("0") ? "DD" : "D";

    /** Whole days from the frozen local day to the nearest `Mon D`. */
    function monthDayOffset(month: string, day: number): number {
        const m = MONTH_NAMES.indexOf(month.slice(0, 3));
        const year = Number(baseDate.slice(0, 4));
        let best = Number.POSITIVE_INFINITY;
        for (const y of [year - 1, year, year + 1]) {
            const at = Date.UTC(y, m, day);
            const off = Math.round((at - baseDay) / 86_400_000);
            if (Math.abs(off) < Math.abs(best)) best = off;
        }
        return best;
    }

    function text(input: string): string {
        const kept: string[] = [];
        let protectedInput = input;
        for (const phrase of SOURCE_TEXT) {
            if (protectedInput.includes(phrase)) {
                const marker = `\u0000${kept.length}\u0000`;
                protectedInput = protectedInput.replaceAll(
                    phrase,
                    () => marker,
                );
                kept.push(phrase);
            }
        }
        let out = (
            opts.rawDigests
                ? protectedInput
                : protectedInput.replace(
                      CONTENT_KEY,
                      (_all, kind: string) => `${kind}:{{digest}}`,
                  )
        ).replace(
            EXPORT_LINK,
            (_all, user: string, epoch: string) =>
                `e1.${user}.${stamp(Number(epoch) * 1000)}.{{hmac}}`,
        );
        out = out.replace(
            TIMESTAMP,
            (_all, day: string, sep: string, time: string, zone: string) => {
                const clock = time.length === 5 ? `${time}:00` : time;
                const zoned =
                    zone === "Z"
                        ? "Z"
                        : zone.length === 3
                          ? `${zone}:00`
                          : zone.length === 5
                            ? `${zone.slice(0, 3)}:${zone.slice(3)}`
                            : zone;
                const at = Date.parse(`${day}T${clock}${zoned}`);
                if (Number.isNaN(at)) return _all;
                const [, seconds, fraction] = CLOCK.exec(time)!;
                const form =
                    `YYYY-MM-DD${sep}HH:MM${seconds ? ":SS" : ""}` +
                    `${fraction ? `.${"f".repeat(fraction.length)}` : ""}` +
                    zoneForm(zone, at);
                return stamp(at, form);
            },
        );
        out = out
            .replace(
                MONTH_DAY,
                (_all, month: string, day: string) =>
                    `{{md:${signed(monthDayOffset(month, Number(day)), "")}|${monthForm(month)} ${dayForm(day)}}}`,
            )
            .replace(
                DAY_MONTH,
                (_all, day: string, month: string) =>
                    `{{md:${signed(monthDayOffset(month, Number(day)), "")}|${dayForm(day)} ${monthForm(month)}}}`,
            );
        out = out.replace(DATE, (_all, day: string) => {
            const at = Date.parse(`${day}T00:00:00Z`);
            if (Number.isNaN(at)) return _all;
            return `{{date:${signed(Math.round((at - baseDay) / 86_400_000), "")}}}`;
        });
        out = out.replace(UUID, (found) => {
            if (found.startsWith(SEED_PREFIX)) return found;
            const label = opts.minted?.ids.label(found, opts.minted.upTo);
            if (label !== undefined) return `{{id:${label}}}`;
            if (!numberIds) return "{{id}}";
            let n = ids.get(found);
            if (n === undefined) {
                n = ids.size + 1;
                ids.set(found, n);
            }
            return `{{id:${n}}}`;
        });
        return out.replace(
            /\u0000(\d+)\u0000/g,
            (_all, i: string) => kept[Number(i)]!,
        );
    }

    function value<T>(input: T): T {
        if (typeof input === "string") return text(input) as T;
        if (Array.isArray(input)) return input.map((v) => value(v)) as T;
        if (input && typeof input === "object") {
            const out: Record<string, unknown> = {};
            // Keys in sorted order: a golden is canonical JSON, and ids are
            // numbered in the order they are met.
            for (const [k, v] of Object.entries(input).sort((a, b) =>
                a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0,
            ))
                out[text(k)] = value(v);
            return out as T;
        }
        return input;
    }

    return { value, text, ids };
}
