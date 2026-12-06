import { type AdditiveRisk } from "./additive-risk.js";

export type { AdditiveRisk };

export type OffProductQuality = {
    nutriscore_grade: "a" | "b" | "c" | "d" | "e" | null;
    nova_group: 1 | 2 | 3 | 4 | null;
    ecoscore_grade: "a-plus" | "a" | "b" | "c" | "d" | "e" | "f" | null;
    additives_tags: string[] | null;
    allergens_tags: string[] | null;
    traces_tags: string[] | null;
    ingredients_analysis_tags: string[] | null;
    labels_tags: string[] | null;
    fetched_at: string;
};
