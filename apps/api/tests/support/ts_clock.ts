// Preloaded into every TypeScript call made while recording (ts_recorded.run_bun):
// TS's `Date` tells the time of the test's pinned clock, ticking on from
// FOODABLE_TS_CLOCK_AT as real time passes, as the api's clock and the test
// database's `now()` do. Timers keep `performance.now()`.
const at = Date.parse(process.env.FOODABLE_TS_CLOCK_AT ?? "");
if (Number.isNaN(at)) {
    throw new Error("FOODABLE_TS_CLOCK_AT must be an ISO instant");
}
const RealDate = Date;
const shift = at - RealDate.now();

class TestClockDate extends RealDate {
    constructor(...args: unknown[]) {
        if (args.length === 0) super(RealDate.now() + shift);
        else super(...(args as [string]));
    }

    static override now(): number {
        return RealDate.now() + shift;
    }
}

globalThis.Date = TestClockDate as DateConstructor;
