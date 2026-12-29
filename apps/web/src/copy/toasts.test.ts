import { expect, test } from "bun:test";
import { TOASTS } from "./toasts.js";

/**
 * A toast shows only when something failed or did not do what it looked like.
 * Every success toast is gone: the screen already shows it. The one exception is
 * the Logged sheet's add, whose page does not show the grocery list. Adding a
 * key here is a decision, so it is listed by name.
 */
const KEEP_LIST = [
    "fridge.item.eaten.unknown",
    "fridge.item.already-on-grocery",
    "recipes.cooked.short",
    "recipes.cooked.changed",
    "recipes.mention.error",
    "missing.notice",
    "missing.added.unknown",
    "missing.sheet.none",
    "missing.sheet.1",
    "missing.sheet.2",
    "missing.sheet.3",
    "missing.sheet.4",
    "missing.sheet.warn.1",
    "missing.sheet.warn.2",
    "missing.sheet.warn.3",
    "missing.sheet.warn.4",
    "notice.added.check",
    "notice.error",
    "recipes.unverified.blocked",
    "recipes.import.duplicate",
];

test("TOASTS holds exactly the keep list", () => {
    expect(Object.keys(TOASTS).sort()).toEqual([...KEEP_LIST].sort());
});

test("no keep-list toast announces a success but the Logged sheet's add", () => {
    const successes = Object.entries(TOASTS)
        .filter(([, entry]) => entry.kind === "success")
        .map(([key]) => key);
    expect(successes).toEqual([
        "missing.sheet.1",
        "missing.sheet.2",
        "missing.sheet.3",
        "missing.sheet.4",
    ]);
});

test("the blocked-recipe toast names no control the app lacks", () => {
    const text = TOASTS["recipes.unverified.blocked"].text;
    expect(text).not.toContain("check again");
    // A cook of a draft lands here; the recipe page has Save.
    expect(text).toBe("This recipe is a draft. Save it before you cook it.");
});

test("the cooked-short toast is true for a shortfall and an uncounted ingredient alike", () => {
    // `cookSheetToastFlash` puts both under this one key, so "short" alone
    // would mislabel the ingredients that were never counted.
    expect(TOASTS["recipes.cooked.short"].text).toBe(
        "Recipe cooked, but some ingredients were short or not counted: {names}",
    );
});
