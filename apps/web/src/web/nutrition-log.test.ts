import { test, expect } from "bun:test";
import { waterAmountOf } from "./form.js";

test("a water amount is whole millilitres", () => {
    expect(waterAmountOf("250")).toEqual({ ok: true, amount_ml: 250 });
    expect(waterAmountOf("249.6")).toEqual({ ok: true, amount_ml: 250 });
});

test("a missing, zero, negative or junk water amount is refused", () => {
    for (const amount_ml of [undefined, "", "0", "-5", "abc"]) {
        expect(waterAmountOf(amount_ml)).toEqual({
            ok: false,
            error: "Enter a water amount greater than zero.",
        });
    }
});
