import { expect, test } from "bun:test";
import type { Meal, MealItem } from "../../../view/lib/nutrition.js";
import { renderTodayEditSheet } from "./today-edit-sheet.js";

function meal(fields: Partial<Meal> = {}): Meal {
    return {
        id: "11111111-1111-4111-8111-111111111111",
        user_id: "u1",
        logged_at: "2026-03-01T12:00:00.000Z",
        meal_type: "lunch",
        description: "Pasta plate",
        calories: 600,
        protein_g: 40,
        carbs_g: 80,
        fat_g: 20,
        fiber_g: null,
        sugar_g: null,
        alcohol_g: null,
        caffeine_mg: null,
        notes: null,
        idempotency_key: null,
        ...fields,
    };
}

function render(m: Meal): string {
    return renderTodayEditSheet(m, { day: "2026-03-01", tz: "UTC" });
}

function servingsValue(html: string): string | null {
    const input = /<input[^>]*name="servings"[^>]*>/.exec(html)?.[0];
    return input ? (/value="([^"]*)"/.exec(input)?.[1] ?? null) : null;
}

test("a quick meal with no stored servings opens at one", () => {
    expect(servingsValue(render(meal()))).toBe("1");
    expect(servingsValue(render(meal({ servings: null })))).toBe("1");
});

test("a quick meal reopens at the servings last saved", () => {
    const html = render(meal({ servings: 2.5 }));
    expect(servingsValue(html)).toBe("2.5");
    // The tiles and the script's base stay the saved totals at those servings.
    expect(html).toContain('data-fd-calories="600"');
});

test("an item-backed meal has item steppers and no servings stepper", () => {
    const item: MealItem = {
        id: "22222222-2222-4222-8222-222222222222",
        meal_id: "11111111-1111-4111-8111-111111111111",
        user_id: "u1",
        household_id: "h1",
        food_id: "33333333-3333-4333-8333-333333333333",
        recipe_id: null,
        label: "Egg",
        amount: 2,
        unit: "each",
        grams: 100,
        portions: null,
        calories: 160,
        protein_g: 12,
        carbs_g: 1,
        fat_g: 10,
        fiber_g: null,
        sugar_g: null,
        alcohol_g: null,
        caffeine_mg: null,
        sort_order: 0,
        created_at: "2026-03-01T12:00:00.000Z",
    };
    const html = render(meal({ items: [item], servings: null }));
    expect(servingsValue(html)).toBeNull();
    expect(html).toContain(`name="item_amount_${item.id}"`);
    expect(html).toMatch(/name="item_amount_[^"]*" value="2"/);
});

const QUICK_ITEM_ID = "44444444-4444-4444-8444-444444444444";

function quickItem(
    fields: Partial<MealItem> & { typed_totals?: boolean } = {},
) {
    return {
        id: QUICK_ITEM_ID,
        meal_id: "11111111-1111-4111-8111-111111111111",
        user_id: "u1",
        household_id: "h1",
        food_id: "55555555-5555-4555-8555-555555555555",
        recipe_id: null,
        label: "Burrito",
        amount: 1,
        unit: "each",
        grams: null,
        portions: null,
        calories: 850,
        protein_g: 40,
        carbs_g: 90,
        fat_g: 30,
        fiber_g: null,
        sugar_g: null,
        alcohol_g: null,
        caffeine_mg: null,
        sort_order: 0,
        created_at: "2026-03-01T12:00:00.000Z",
        typed_totals: true,
        ...fields,
    } as MealItem;
}

function amountInput(html: string, itemId = QUICK_ITEM_ID): string {
    const input = new RegExp(
        `<input[^>]*name="item_amount_${itemId}"[^>]*>`,
    ).exec(html)?.[0];
    expect(input).toBeDefined();
    return input!;
}

function attr(tag: string, name: string): string | null {
    return new RegExp(`\\s${name}="([^"]*)"`).exec(tag)?.[1] ?? null;
}

function stepperRoot(html: string, itemId = QUICK_ITEM_ID): string {
    const at = html.indexOf(`name="item_amount_${itemId}"`);
    const start = html.lastIndexOf('<div class="fd-stepper"', at);
    return html.slice(start, html.indexOf(">", start) + 1);
}

function quickLogSheet(amount: number): string {
    return render(
        meal({
            description: "Burrito",
            calories: 850 * amount,
            items: [quickItem({ amount })],
        }),
    );
}

test("a quick log's item reads Servings, from 0.25 in steps of 0.25", () => {
    const html = quickLogSheet(1);
    const input = amountInput(html);
    expect(attr(input, "aria-label")).toBe("Servings");
    expect(attr(input, "value")).toBe("1");
    expect(html).toContain('aria-label="Decrease Servings"');
    expect(html).toContain('aria-label="Increase Servings"');
    expect(html).toContain(">Servings</span>");
    const root = stepperRoot(html);
    expect(attr(root, "data-fd-button-step")).toBe("0.25");
    expect(attr(root, "data-fd-button-min")).toBe("0.25");
    // The item's own "each" and its name are not what the amount is called.
    expect(html).not.toContain(">each</span>");
    expect(html).not.toContain('aria-label="Burrito"');
});

test("a quick log's amount field takes any amount from 0.01, on no grid, and refuses 0 or less", () => {
    for (const amount of [0.25, 0.1, 1.1, 1.3]) {
        const input = amountInput(quickLogSheet(amount));
        expect(attr(input, "value")).toBe(String(amount));
        expect(attr(input, "step")).toBe("any");
        // The bound every other item has: the browser stops a 0 or a -2.
        expect(attr(input, "min")).toBe("0.01");
        expect(attr(input, "max")).toBeNull();
    }
});

test("a quick log at 0.25 servings has its minus off, one above has it on", () => {
    const minus = (html: string) =>
        /fd-stepper__btn--minus"[^>]*?(disabled)?[^>]*>/.exec(html)?.[0] ?? "";
    expect(minus(quickLogSheet(0.25))).toContain("disabled");
    expect(minus(quickLogSheet(0.5))).not.toContain("disabled");
    // Below the floor, it is the buttons that stop; the value is still shown.
    expect(minus(quickLogSheet(0.1))).toContain("disabled");
    expect(minus(quickLogSheet(1.1))).not.toContain("disabled");
});

test("an item with its numbers not typed keeps its own label, unit and steps", () => {
    const html = render(
        meal({
            items: [
                quickItem({
                    typed_totals: false,
                    amount: 2,
                    unit: "each",
                    label: "Egg",
                }),
            ],
        }),
    );
    const input = amountInput(html);
    expect(attr(input, "aria-label")).toBe("Egg");
    expect(attr(input, "min")).toBe("0.01");
    expect(html).toContain(">each</span>");
    expect(html).not.toContain("Servings");
    expect(attr(stepperRoot(html), "data-fd-button-min")).toBeNull();
});

test("a typed-totals item beside another is not a quick log's, so keeps its label", () => {
    const second = quickItem({
        id: "66666666-6666-4666-8666-666666666666",
        label: "Rice",
        typed_totals: false,
        amount: 100,
        unit: "g",
        sort_order: 1,
    });
    const html = render(
        meal({ items: [quickItem({ label: "Burrito" }), second] }),
    );
    expect(attr(amountInput(html), "aria-label")).toBe("Burrito");
    expect(html).not.toContain('aria-label="Servings"');
});
