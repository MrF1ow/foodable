// Calendar days for the web's database tests.

const DAY_MS = 86_400_000;
const dayNumber = (date: string) =>
    Math.round(Date.parse(`${date}T00:00:00Z`) / DAY_MS);
const dateOfDayNumber = (day: number) =>
    new Date(day * DAY_MS).toISOString().slice(0, 10);

/** `date` moved by `days` calendar days. */
export function shiftDate(date: string, days: number): string {
    return dateOfDayNumber(dayNumber(date) + days);
}

/** Today in a household with no time zone set (UTC), as the api counts it. */
export function utcToday(): string {
    return new Date().toISOString().slice(0, 10);
}
