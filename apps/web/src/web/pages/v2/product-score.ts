import type { ApiSchemas } from "@foodable/contract";
import {
    parseOffNutrientLevel,
    type Food,
    type FoodQuality,
    type NutrientLevel,
} from "../../../view/lib/foods.js";
import type { Notice } from "../../../view/lib/notices.js";
import { productMemberReasonShort } from "../../../copy/product-member-reason.js";
import {
    OFF_ALLERGEN_TAG_TO_CODE,
    checkProductForMember,
    type ProductCheckInput,
    type ProductCheckMember,
    type ProductCheckToday,
} from "../../../view/lib/product-checks.js";
import type { NamedAllergen } from "../../../view/lib/rules.js";
import type { Html } from "../../components/v2/html.js";
import { itemRow } from "../../components/v2/item-row.js";
import { listGroup } from "../../components/v2/list-group.js";
import { scoreCard } from "../../components/v2/score-card.js";
import { sectionHeader } from "../../components/v2/section-header.js";
import { initialsOf } from "../../shell-v2.js";

type ScorePart = "nutrition" | "processing" | "additives" | "environment";

const SCORE_PART_LABELS: Record<ScorePart, string> = {
    nutrition: "Nutri-Score",
    processing: "Processing",
    additives: "Additives",
    environment: "Green-Score",
};

const NOVA_LABEL: Record<1 | 2 | 3 | 4, string> = {
    1: "NOVA 1 · unprocessed",
    2: "NOVA 2 · processed culinary",
    3: "NOVA 3 · processed",
    4: "NOVA 4 · ultra-processed",
};

function formatEco(grade: NonNullable<FoodQuality["ecoscoreGrade"]>): string {
    return grade === "a-plus" ? "A+" : grade.toUpperCase();
}

function additivesLabel(list: NonNullable<FoodQuality["additives"]>): string {
    if (list.length === 0) return "None";
    const high = list.filter((row) => row.risk === "high").length;
    return high > 0
        ? `${list.length} additive(s), ${high} high risk`
        : `${list.length} additive(s)`;
}

/**
 * What the breakdown shows for one part: its label and the value as the app
 * words it. Null when the product has no data for that part.
 */
function breakdownValue(
    part: ScorePart,
    quality: FoodQuality,
): { label: string; value: string } | null {
    const label = SCORE_PART_LABELS[part];
    if (part === "nutrition" && quality.nutriscoreGrade != null) {
        return { label, value: quality.nutriscoreGrade.toUpperCase() };
    }
    if (part === "processing" && quality.novaGroup != null) {
        return { label, value: NOVA_LABEL[quality.novaGroup] };
    }
    if (part === "additives" && quality.additives != null) {
        return { label, value: additivesLabel(quality.additives) };
    }
    if (part === "environment" && quality.ecoscoreGrade != null) {
        return { label, value: formatEco(quality.ecoscoreGrade) };
    }
    return null;
}

/**
 * The level shown beside a nutrient's amount: Open Food Facts' own word when
 * the product has one, else the UK FSA solid-food bands per 100 g (sugars low
 * at 5 g or less, high above 22.5 g; saturated fat low at 1.5 g or less, high
 * above 5 g).
 */
function nutrientLevel(
    kind: "sugars" | "saturated-fat",
    per100g: number | null,
    offLevels: Record<string, string> | null,
): NutrientLevel | null {
    const raw = offLevels?.[kind];
    if (raw != null) {
        const level = parseOffNutrientLevel(raw);
        if (level) return level;
    }
    if (per100g == null) return null;
    if (kind === "sugars") {
        if (per100g <= 5) return "low";
        if (per100g > 22.5) return "high";
        return "moderate";
    }
    if (per100g <= 1.5) return "low";
    if (per100g > 5) return "high";
    return "moderate";
}

type ProductInfoRow = {
    kind: "sugars" | "saturated-fat";
    per100g: number | null;
    level: NutrientLevel | null;
};

function productInfoRows(food: Food): ProductInfoRow[] {
    return [
        {
            kind: "sugars",
            per100g: food.sugarG,
            level: nutrientLevel("sugars", food.sugarG, food.offNutrientLevels),
        },
        {
            kind: "saturated-fat",
            per100g: food.saturatedFatG,
            level: nutrientLevel(
                "saturated-fat",
                food.saturatedFatG,
                food.offNutrientLevels,
            ),
        },
    ];
}

type MemberProductVerdict = "good" | "careful" | "avoid";

function memberProductVerdict(
    notices: readonly Notice[],
): MemberProductVerdict {
    if (notices.some((n) => n.severity === "block")) return "avoid";
    if (notices.some((n) => n.severity === "warn")) return "careful";
    return "good";
}

export type ProductMemberCard = {
    id: string;
    name: string;
    initials: string;
    verdict: MemberProductVerdict;
    reason: string;
    /** Set when the profile-pictures flag is on (null version = no picture). */
    avatar?: { userId: string; version: Date | null };
};

/** What the score section draws: the api's number and how much it rests on. */
export type ProductScoreSection = {
    score: number | null;
    partsUsed: number;
    partsTotal: number;
    presetLabel: string;
    memberCards: ProductMemberCard[];
    /**
     * The api's sugar and saturated fat rows. A food whose numbers are one
     * serving's reads these and nothing of its own: they are per 100 g, which
     * a serving is not.
     */
    infoRows?: readonly ProductInfoRow[];
};

function formatInfoAmount(g: number | null): string {
    if (g == null) return "–";
    // Frame 389805: "4 g · low", "2 g · moderate"; the level is per 100 g.
    const rounded = Math.round(g * 10) / 10;
    return `${Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1)} g`;
}

function pushInfoRow(
    rows: Html[],
    info: ProductInfoRow | undefined,
    label: string,
) {
    if (info == null || (info.per100g == null && info.level == null)) return;
    const amount = formatInfoAmount(info.per100g);
    const level = info.level != null ? ` · ${info.level}` : "";
    rows.push(itemRow({ title: label, value: `${amount}${level}` }));
}

/** The score parts in the order the page lists them; a part with no data is named last. */
const SCORE_PARTS = ["nutrition", "processing", "additives"] as const;

const VERDICT_LABEL: Record<MemberProductVerdict, string> = {
    good: "Good",
    careful: "Careful",
    avoid: "Avoid",
};

export function whyScoreRows(
    food: Food,
    /** The api's rows; read instead of the food's own for one serving's numbers. */
    apiInfoRows?: readonly ProductInfoRow[],
): Html[] {
    if (food.offQuality == null) return [];
    const quality = food.offQuality;
    const rows: Html[] = [];
    const missing: string[] = [];
    const part = (name: (typeof SCORE_PARTS)[number] | "environment") => {
        const row = breakdownValue(name, quality);
        if (row) rows.push(itemRow({ title: row.label, value: row.value }));
        else missing.push(SCORE_PART_LABELS[name]);
    };
    for (const name of SCORE_PARTS) part(name);
    const infos = food.perServing ? (apiInfoRows ?? []) : productInfoRows(food);
    pushInfoRow(
        rows,
        infos.find((row) => row.kind === "sugars"),
        "Sugar",
    );
    pushInfoRow(
        rows,
        infos.find((row) => row.kind === "saturated-fat"),
        "Saturated fat",
    );
    // The Green-Score sits after the nutrients, as the design lists it.
    part("environment");
    // Parts with no data stay in the list, last, so the gap is stated.
    return [
        ...rows,
        ...missing.map((label) => itemRow({ title: label, value: "No data" })),
    ];
}

export function buildProductMemberCards(
    food: Food,
    members: readonly ProductCheckMember[],
    noticesByMember: ReadonlyMap<string, Notice[]>,
    /** Picture versions by user id; given only when pictures are on. */
    avatarVersions?: ReadonlyMap<string, Date>,
): ProductMemberCard[] {
    return members.map((member) => {
        const notices = noticesByMember.get(member.id) ?? [];
        return {
            id: member.id,
            name: member.name,
            initials: initialsOf(member.name),
            verdict: memberProductVerdict(notices),
            // Nothing to say is nothing shown: "Good" alone says it.
            reason:
                notices.length === 0 ? "" : productMemberReasonShort(notices),
            ...(avatarVersions
                ? {
                      avatar: {
                          userId: member.id,
                          version: avatarVersions.get(member.id) ?? null,
                      },
                  }
                : {}),
        };
    });
}

/** What a fixture states for the api's score section; Balanced and complete when not given. */
export type ProductScoreViewer = {
    score?: number;
    partsUsed?: number;
    partsTotal?: number;
    presetLabel?: string;
};

/**
 * Fixture helper: the section the api would send for `food`, with the score the
 * fixture states (the api scores in the app). Null when the food has no quality.
 */
export function buildProductScoreSection(
    food: Food,
    memberCards: ProductMemberCard[],
    viewer: ProductScoreViewer = {},
): ProductScoreSection | null {
    if (food.offQuality == null) return null;
    return {
        score: viewer.score ?? 96,
        partsUsed: viewer.partsUsed ?? 4,
        partsTotal: viewer.partsTotal ?? 4,
        presetLabel: viewer.presetLabel ?? "Balanced",
        memberCards,
    };
}

export function renderProductScoreSection(
    food: Food,
    section: ProductScoreSection,
): string {
    const { score, partsUsed, partsTotal, presetLabel, memberCards } = section;
    const partial = partsUsed < partsTotal;
    const note = partial
        ? `Scored on ${partsUsed} of ${partsTotal}`
        : `Your weights: ${presetLabel}`;
    const whyRows = whyScoreRows(food, section.infoRows);
    const memberRows = memberCards.map((card) =>
        itemRow({
            title: card.name,
            subtitle: card.reason,
            value: VERDICT_LABEL[card.verdict],
            lead: {
                kind: "avatar",
                initials: card.initials,
                picture: card.avatar,
            },
        }),
    );
    const why =
        whyRows.length > 0
            ? `<div class="fd-product-group">${sectionHeader({ label: "Why this score", rule: false })}${listGroup({ rows: whyRows, label: "Score breakdown" })}</div>`
            : "";
    const household =
        memberRows.length > 0
            ? `<div class="fd-product-group">${sectionHeader({ label: "For your household", rule: false })}${listGroup({ rows: memberRows, label: "Household members" })}</div>`
            : "";
    return `<section class="fd-product-score" aria-label="Product score">${scoreCard({ score, note })}${why}${household}</section>`;
}

/** The api's score section of a product page (`ProductPageScore`) as the page draws it. */
export function productScoreSectionOf(
    out: ApiSchemas["ProductPageScore"],
    /** Picture versions by user id; given only when pictures are on. */
    avatarVersions?: ReadonlyMap<string, Date>,
): ProductScoreSection {
    const memberCards = out.checks.map((check): ProductMemberCard => ({
        id: check.user_id,
        name: check.name,
        initials: initialsOf(check.name),
        verdict: check.verdict,
        reason: check.short_reason,
        ...(avatarVersions
            ? {
                  avatar: {
                      userId: check.user_id,
                      version: avatarVersions.get(check.user_id) ?? null,
                  },
              }
            : {}),
    }));
    return {
        score: out.score ?? null,
        partsUsed: out.parts_used,
        partsTotal: out.parts_total,
        presetLabel: out.preset_label,
        memberCards,
        infoRows: (out.info_rows ?? []).map((row) => ({
            kind: row.kind,
            per100g: row.per_100g,
            level: row.level,
        })),
    };
}

const OFF_TAG_FOR_NAMED: Partial<Record<NamedAllergen, string>> = (() => {
    const out: Partial<Record<NamedAllergen, string>> = {};
    for (const [tag, code] of Object.entries(OFF_ALLERGEN_TAG_TO_CODE)) {
        if (out[code] == null) out[code] = tag;
    }
    return out;
})();

function allergenTagsForFood(food: Food): string[] | null {
    const offTags = food.offQuality?.allergensTags ?? [];
    const tags = new Set<string>(offTags);
    const wheatFromGluten =
        offTags.includes("en:gluten") && !offTags.includes("en:wheat");
    for (const code of food.allergens) {
        if (code === "other") continue;
        if (code === "wheat" && wheatFromGluten) continue;
        const tag = OFF_TAG_FOR_NAMED[code as NamedAllergen];
        if (tag) tags.add(tag);
    }
    return tags.size > 0 ? [...tags] : null;
}

function productCheckFromFood(food: Food): ProductCheckInput {
    const q = food.offQuality;
    return {
        id: food.id,
        name: food.name,
        allergensTags: allergenTagsForFood(food),
        tracesTags: q?.tracesTags ?? null,
        ingredientsText: null,
        per100g: {
            calories: food.calories,
            proteinG: food.proteinG,
            carbsG: food.carbsG,
            fatG: food.fatG,
            fiberG: food.fiberG,
            sugarG: food.sugarG,
            alcoholG: food.alcoholG,
            caffeineMg: food.caffeineMg,
        },
        servingGrams: food.gramsPerEach,
    };
}

/** Fixture helper: build member cards without a database. */
export function previewMemberCards(
    food: Food,
    members: ProductCheckMember[],
): ProductMemberCard[] {
    const product = productCheckFromFood(food);
    const noticesByMember = new Map<string, Notice[]>();
    for (const member of members) {
        const today: ProductCheckToday = { remaining: {} };
        noticesByMember.set(
            member.id,
            checkProductForMember(product, member, today),
        );
    }
    return buildProductMemberCards(food, members, noticesByMember);
}
