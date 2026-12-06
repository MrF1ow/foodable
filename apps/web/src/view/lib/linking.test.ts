import { test, expect } from "bun:test";
import { alreadyHaveTag } from "./linking.js";
import { type Recipe } from "./recipes.js";

const verifiedRecipe = { verification: "verified" } as Recipe;

// Matching is by food_id alone. Two foods can share a display name (two
// cottage cheeses, say), and those must never net against each other.
const COTTAGE = "food-cottage";
const OTHER_COTTAGE = "food-cottage-other";

test("full cover when fridge stock meets the grocery need", () => {
    const tag = alreadyHaveTag(
        {
            quantity: { amount: 1360.8, unit: "g" },
            foodId: COTTAGE,
        },
        [
            {
                quantity: { amount: 1360.8, unit: "g" },
                foodId: COTTAGE,
            },
        ],
    );
    expect(tag).toEqual({ cover: "full" });
});

test("partial cover converts fridge grams into grocery ounces", () => {
    const tag = alreadyHaveTag(
        {
            quantity: { amount: 48, unit: "oz" },
            foodId: COTTAGE,
        },
        [
            {
                quantity: { amount: 680.4, unit: "g" },
                foodId: COTTAGE,
            },
        ],
    );
    expect(tag).toEqual({
        cover: "partial",
        have: { amount: 24, unit: "oz" },
        need: { amount: 24, unit: "oz" },
    });
});

test("two foods with the same display name do not net", () => {
    const tag = alreadyHaveTag(
        {
            quantity: { amount: 400, unit: "g" },
            foodId: COTTAGE,
        },
        [
            {
                quantity: { amount: 400, unit: "g" },
                foodId: OTHER_COTTAGE,
            },
        ],
    );
    expect(tag).toBeNull();
});

test("supply stock with a matching food covers the grocery line", () => {
    expect(
        alreadyHaveTag(
            { foodId: "supply-foil", quantity: { amount: 2, unit: "roll" } },
            [{ foodId: "supply-foil", quantity: { amount: 2, unit: "roll" } }],
        ),
    ).toEqual({ cover: "full" });
});
test("same food_id covers fridge stock", () => {
    const foodId = "food-eggs";
    expect(
        alreadyHaveTag(
            {
                quantity: { amount: 200, unit: "g" },
                foodId,
            },
            [
                {
                    quantity: { amount: 200, unit: "g" },
                    foodId,
                },
            ],
        ),
    ).toEqual({ cover: "full" });
});

test("6 eggs needed with 4 in the fridge is partial", () => {
    const foodId = "food-eggs";
    expect(
        alreadyHaveTag(
            {
                quantity: { amount: 6, unit: "each" },
                foodId,
            },
            [
                {
                    quantity: { amount: 4, unit: "each" },
                    foodId,
                },
            ],
        ),
    ).toEqual({
        cover: "partial",
        have: { amount: 4, unit: "each" },
        need: { amount: 2, unit: "each" },
    });
});

test("each vs grams compares through grams when the food has a factor", () => {
    const foodId = "food-eggs";
    const foods = new Map([[foodId, { gramsPerEach: 50, gramsPerMl: null }]]);
    expect(
        alreadyHaveTag(
            {
                quantity: { amount: 6, unit: "each" },
                foodId,
            },
            [
                {
                    quantity: { amount: 200, unit: "g" },
                    foodId,
                },
            ],
            foods,
        ),
    ).toEqual({
        cover: "partial",
        have: { amount: 4, unit: "each" },
        need: { amount: 2, unit: "each" },
    });
});

test("cross-dimension stock without a factor is unknown, not zero", () => {
    const foodId = "food-eggs";
    expect(
        alreadyHaveTag(
            {
                quantity: { amount: 6, unit: "each" },
                foodId,
            },
            [
                {
                    quantity: { amount: 200, unit: "g" },
                    foodId,
                },
            ],
        ),
    ).toBeNull();
});

test("a row without a food_id never matches", () => {
    expect(
        alreadyHaveTag({ quantity: { amount: 1, unit: "each" } }, [
            { quantity: { amount: 1, unit: "each" } },
        ]),
    ).toBeNull();
});
const SALT = "food-salt";
