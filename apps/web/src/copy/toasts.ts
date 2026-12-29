/** success = green, info = blue, warning = amber, error = red. Form errors
 *  still render as banners; `error` is for actions that run in the browser. */
export type ToastKind = "success" | "info" | "warning" | "error";

export const TOASTS = {
    "fridge.item.eaten.unknown": {
        kind: "warning",
        text: "Marked as eaten. Nutrition unknown: log it in ml or set its grams per ml",
    },
    "fridge.item.already-on-grocery": {
        kind: "info",
        text: "Already on the grocery list",
    },
    "recipes.cooked.short": {
        kind: "warning",
        text: "Recipe cooked, but some ingredients were short or not counted: {names}",
    },
    "recipes.cooked.changed": {
        kind: "warning",
        text: "Recipe cooked, but your kitchen had changed since the preview: {names}",
    },
    "recipes.mention.error": { kind: "error", text: "{message}" },
    "missing.notice": { kind: "warning", text: "{message}" },
    "missing.added.unknown": {
        kind: "warning",
        text: "Added to the grocery list ({count}). Check what you have of: {names}",
    },
    "missing.sheet.none": {
        kind: "info",
        text: "Nothing was added. Tick a food first.",
    },
    // What the Logged sheet's add did, one sentence a field (a field holds 80
    // characters): the success ones when the foods are on the list, the warning
    // ones when a ticked food really wasn't added.
    "missing.sheet.1": { kind: "success", text: "{s1}" },
    "missing.sheet.2": { kind: "success", text: "{s1} {s2}" },
    "missing.sheet.3": { kind: "success", text: "{s1} {s2} {s3}" },
    "missing.sheet.4": { kind: "success", text: "{s1} {s2} {s3} {s4}" },
    "missing.sheet.warn.1": { kind: "warning", text: "{s1}" },
    "missing.sheet.warn.2": { kind: "warning", text: "{s1} {s2}" },
    "missing.sheet.warn.3": { kind: "warning", text: "{s1} {s2} {s3}" },
    "missing.sheet.warn.4": { kind: "warning", text: "{s1} {s2} {s3} {s4}" },
    "notice.added.check": {
        kind: "warning",
        text: "Added {name} to the grocery list. Check what you have",
    },
    "notice.error": { kind: "warning", text: "{message}" },
    "recipes.unverified.blocked": {
        kind: "info",
        text: "This recipe is a draft. Save it before you cook it.",
    },
    "recipes.import.duplicate": {
        kind: "info",
        text: "You already imported this.",
    },
} as const satisfies Record<string, { kind: ToastKind; text: string }>;

export type ToastKey = keyof typeof TOASTS;
