import { now as clockNow } from "./clock.js";

function cachedFormatter(
    locale: string,
    options: Intl.DateTimeFormatOptions,
): (timeZone: string) => Intl.DateTimeFormat {
    const formatters = new Map<string, Intl.DateTimeFormat>();
    return (timeZone) => {
        const cached = formatters.get(timeZone);
        if (cached) return cached;
        const formatter = new Intl.DateTimeFormat(locale, {
            ...options,
            timeZone,
        });
        if (formatters.size >= 128) {
            const oldest = formatters.keys().next();
            if (!oldest.done) formatters.delete(oldest.value);
        }
        formatters.set(timeZone, formatter);
        return formatter;
    };
}

const dateFormatter = cachedFormatter("en-CA", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
});
const wallClockFormatter = cachedFormatter("en-US", {
    hour12: false,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
});
const weekdayFormatter = cachedFormatter("en-US", { weekday: "long" });

export function validateTz(tz: string): boolean {
    try {
        // The TZ constructor throws RangeError on unknown identifiers.
        dateFormatter(tz);
        return true;
    } catch {
        return false;
    }
}

/** Current local date (YYYY-MM-DD) in the given IANA timezone. */
export function todayInTz(tz: string): string {
    return dateFormatter(tz).format(clockNow());
}

/** Local date (YYYY-MM-DD) of an absolute instant in the given IANA timezone. */
export function dateInTz(instant: Date | string, tz: string): string {
    const d = instant instanceof Date ? instant : new Date(instant);
    return dateFormatter(tz).format(d);
}

/**
 * Local wall-clock timestamp ("YYYY-MM-DD HH:mm:ss") of an absolute instant in
 * the given IANA timezone. With tz="UTC" this yields the raw UTC time.
 */
export function formatLocalDateTime(
    instant: Date | string,
    tz: string,
): string {
    const d = instant instanceof Date ? instant : new Date(instant);
    const parts = wallClockFormatter(tz).formatToParts(d);
    const get = (t: string) => parts.find((p) => p.type === t)!.value;
    const hour = get("hour") === "24" ? "00" : get("hour");
    return `${get("year")}-${get("month")}-${get("day")} ${hour}:${get("minute")}:${get("second")}`;
}

/**
 * The meal slot a log made at `now` most likely belongs to, by the local hour
 * in `tz`: breakfast before 11, lunch before 15, snack before 17, else dinner.
 */
export function guessMealType(tz: string, now: Date = clockNow()): string {
    const hour = Number(formatLocalDateTime(now, tz).slice(11, 13));
    if (hour < 11) return "breakfast";
    if (hour < 15) return "lunch";
    if (hour < 17) return "snack";
    return "dinner";
}

/** Local weekday name ("Monday") of an absolute instant in the given IANA timezone. */
export function weekdayInTz(instant: Date | string, tz: string): string {
    const d = instant instanceof Date ? instant : new Date(instant);
    return weekdayFormatter(tz).format(d);
}
/**
 * Wall-clock fields of an absolute instant in `tz`, re-encoded as a UTC
 * timestamp. This is the primitive the offset math is built on: the zone's
 * offset at instant `t` is `wallAsUtc(t) - t`.
 */
function wallAsUtc(instantMs: number, tz: string): number {
    const parts = wallClockFormatter(tz).formatToParts(new Date(instantMs));
    const get = (t: string) => Number(parts.find((p) => p.type === t)!.value);
    const hour = get("hour") === 24 ? 0 : get("hour");
    return Date.UTC(
        get("year"),
        get("month") - 1,
        get("day"),
        hour,
        get("minute"),
        get("second"),
    );
}

/**
 * UTC instant for a local wall-clock time in `tz`.
 *
 * Two-candidate resolution. A single offset probe is not enough: probing at the
 * wall time re-read as UTC samples the offset at the wrong instant whenever a
 * transition falls between that probe and the real answer, which is the normal
 * case for zones that switch at or near local midnight (Australia/Lord_Howe,
 * Asia/Gaza, Africa/Cairo, Asia/Tehran, Pacific/Fiji). Iterating naively
 * instead breaks zones that spring forward exactly at midnight
 * (America/Havana), so we generate both candidates and keep the ones whose
 * wall clock actually round-trips.
 *
 * `gap` marks a wall time that does not exist (skipped by spring-forward); the
 * later candidate is returned, i.e. the clock jumps forward as it does in
 * reality. `ambiguous` marks a wall time that occurs twice (fall-back); the
 * earlier instant is returned. Note only gaps are detected reliably —
 * detecting every fold would need a wider search, and a fold is a <=1h
 * difference that never changes the calendar day, so it does not affect
 * day bucketing.
 */
export function zonedWallClockToUtc(
    y: number,
    mo: number,
    d: number,
    hh: number,
    mi: number,
    se: number,
    tz: string,
): { instant: Date; gap: boolean; ambiguous: boolean } {
    const want = Date.UTC(y, mo - 1, d, hh, mi, se);
    const c1 = want - (wallAsUtc(want, tz) - want);
    const c2 = want - (wallAsUtc(c1, tz) - c1);
    const candidates = c1 === c2 ? [c1] : [c1, c2];
    const valid = candidates.filter((c) => wallAsUtc(c, tz) === want);

    if (valid.length === 0) {
        // Nonexistent local time: take the later candidate so the result sits
        // after the jump rather than before it.
        return {
            instant: new Date(Math.max(c1, c2)),
            gap: true,
            ambiguous: false,
        };
    }
    if (valid.length > 1) {
        return {
            instant: new Date(Math.min(...valid)),
            gap: false,
            ambiguous: true,
        };
    }
    return { instant: new Date(valid[0]!), gap: false, ambiguous: false };
}

/** Parse a YYYY-MM-DD string into numeric parts, throwing on junk. */
function splitDate(date: string): [number, number, number] {
    const [y, m, d] = date.split("-").map(Number);
    if (y == null || m == null || d == null || Number.isNaN(y + m + d)) {
        throw new Error(`Invalid date string: ${date}`);
    }
    return [y, m, d];
}

/**
 * UTC instant corresponding to 00:00:00 local on `date` in `tz`.
 * Works correctly across DST transitions, including midnight ones.
 */
export function zonedDayStartUtc(date: string, tz: string): Date {
    const [y, m, d] = splitDate(date);
    return zonedWallClockToUtc(y, m, d, 0, 0, 0, tz).instant;
}
/** Shift a local YYYY-MM-DD date by N days, returning YYYY-MM-DD. No TZ needed. */
export function shiftLocalDate(date: string, days: number): string {
    const [y, m, d] = date.split("-").map(Number);
    if (y == null || m == null || d == null) {
        throw new Error(`Invalid date string: ${date}`);
    }
    const next = new Date(Date.UTC(y, m - 1, d));
    next.setUTCDate(next.getUTCDate() + days);
    return next.toISOString().slice(0, 10);
}
