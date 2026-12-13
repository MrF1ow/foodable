import { describe, expect, test } from "bun:test";
import { shortDayLabel } from "./day-label.js";

describe("shortDayLabel", () => {
    test("a day reads as weekday, date and month", () => {
        expect(shortDayLabel("2026-11-11")).toBe("Wed 11 Nov");
        expect(shortDayLabel("2026-11-30")).toBe("Mon 30 Nov");
        expect(shortDayLabel("2027-01-01")).toBe("Fri 1 Jan");
    });

    test("anything that is not a day comes back as it was", () => {
        expect(shortDayLabel("")).toBe("");
        expect(shortDayLabel("soon")).toBe("soon");
        expect(shortDayLabel("2026-11-11T09:00:00Z")).toBe(
            "2026-11-11T09:00:00Z",
        );
    });
});
