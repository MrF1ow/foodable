import {
    type ScoreChoice,
    type ScoreChoicePreset,
    type ScoreWeights,
} from "./product-score.js";
export type ViewerScoreSettings = {
    /** The member's own choice; null when they follow the household. */
    member: ScoreChoice | null;
    householdDefault: ScoreChoice | null;
    weights: ScoreWeights;
    /** Which preset the weights come from: the one a viewer would call theirs. */
    preset: ScoreChoicePreset;
    warnTraces: boolean;
    compareGoals: boolean;
};

/** A choice that yields weights: a preset, or custom with usable weights. */
export function isUsableChoice(
    choice: ScoreChoice | null,
): choice is ScoreChoice {
    return (
        choice != null && (choice.preset !== "custom" || choice.weights != null)
    );
}
