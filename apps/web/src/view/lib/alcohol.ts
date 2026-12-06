// Alcohol unit handling. Alcohol is stored canonically as grams of pure
// ethanol; these pure helpers convert between grams and the user-facing
// "standard drink" so all conversion happens server-side rather than being
// delegated to the model.
//
// Grams are canonical because a standard drink is not portable: the US and the
// UK disagree about its size by nearly a factor of two, so the same 330 mL 5%
// beer is 0.93 US drinks or 1.65 UK units. Storing drinks would bake one
// country's definition into the database; storing grams keeps the choice a
// render-time concern.

export type DrinkUnit = "us" | "uk";

export const DRINK_UNITS: readonly DrinkUnit[] = ["us", "uk"];
// NIAAA: one US standard drink is 0.6 fl oz (14 g) of pure ethanol.
export const US_STANDARD_DRINK_G = 14;

// NHS: one UK unit is 10 mL of pure ethanol. 10 mL x 0.78933 g/mL = 7.893 g.
// Carrying the extra digit of the density here (rather than 7.89) is what makes
// grams / UK_UNIT_G reproduce the NHS volumetric shortcut, units = ABV x mL /
// 1000, to within a hundredth of a unit across the realistic drink range.
export const UK_UNIT_G = 7.893;
const GRAMS_PER_DRINK: Record<DrinkUnit, number> = {
    us: US_STANDARD_DRINK_G,
    uk: UK_UNIT_G,
};
export function isDrinkUnit(x: unknown): x is DrinkUnit {
    return x === "us" || x === "uk";
}
/**
 * Convert canonical grams to standard drinks in the given unit, rounded to 2
 * decimals. Two decimals rather than one because a single drink is a large
 * quantum: rounding 13 g to "0.9" throws away more than a tenth of a beer.
 *
 * Unvalidated on purpose, matching the read side of src/units.ts — bad values
 * are rejected where they enter (gramsFromDrink, the tool schemas), not on
 * every display path.
 */
export function toDrinks(grams: number, unit: DrinkUnit): number {
    return Math.round((grams / GRAMS_PER_DRINK[unit]) * 100) / 100;
}

/** Inverse of toDrinks: grams of ethanol in N standard drinks, to 2 decimals. */
export function fromDrinks(drinks: number, unit: DrinkUnit): number {
    return Math.round(drinks * GRAMS_PER_DRINK[unit] * 100) / 100;
}
