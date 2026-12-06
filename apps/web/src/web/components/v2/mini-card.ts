/**
 * The design's Mini card (FigCraft 172377): a small raised card with a coloured
 * label above a title and an optional meta line, as in the use-soon strip. It
 * is a link when it has a `href`. With `entries` it is a day card instead: the
 * label over a stack of entries, each a button that opens its own sheet (the
 * Recipes page's planned week, one card per day).
 *
 * Styles: `public/app/v2/cards.css`.
 */
import { cls, dataAttrs, esc, raw, safeHref, type Html } from "./html.js";

export type MiniCardTone = "over" | "warn" | "muted";

export type MiniCardEntry = {
    title: string;
    /** A short line above the title ("Dinner"). */
    meta?: string;
    /** The id of the sheet the entry opens. */
    opens: string;
};

export type MiniCardOptions = {
    /** The line above the title ("Tomorrow"). */
    label: string;
    /** Left out only with `entries`. */
    title?: string;
    /** Instead of one title: several entries under the label, each opening its sheet. */
    entries?: readonly MiniCardEntry[];
    /** Show meta off when left out. */
    meta?: string;
    /** The label's colour; the design's default is `over`. */
    tone?: MiniCardTone;
    href?: string;
    /** Instead of `href`: the card is a button that opens the sheet with this id. */
    opens?: string;
    className?: string;
    /** `data-*` on the card (what a script that opens something reads). */
    data?: Readonly<Record<string, string>>;
};

export function miniCard(opts: MiniCardOptions): Html {
    const label = `<span class="fd-mini-card__label fd-mini-card__label--${opts.tone ?? "over"}">${esc(opts.label)}</span>`;
    if (opts.entries != null) {
        const entries = opts.entries
            .map(
                (entry) =>
                    `<button type="button" class="fd-mini-card__entry" commandfor="${esc(entry.opens)}" command="show-modal">` +
                    (entry.meta != null
                        ? `<span class="fd-mini-card__meta">${esc(entry.meta)}</span>`
                        : "") +
                    `<span class="fd-mini-card__title">${esc(entry.title)}</span></button>`,
            )
            .join("");
        return raw(
            `<div class="${cls("fd-mini-card", "fd-mini-card--entries", opts.className)}" role="group" aria-label="${esc(opts.label)}"${dataAttrs(opts.data)}>${label}${entries}</div>`,
        );
    }
    const inner =
        label +
        `<span class="fd-mini-card__title">${esc(opts.title ?? "")}</span>` +
        (opts.meta != null
            ? `<span class="fd-mini-card__meta">${esc(opts.meta)}</span>`
            : "");
    const classes = cls("fd-mini-card", opts.className);
    if (opts.opens != null) {
        return raw(
            `<button type="button" class="${classes}" commandfor="${esc(opts.opens)}" command="show-modal"${dataAttrs(opts.data)}>${inner}</button>`,
        );
    }
    return raw(
        opts.href != null
            ? `<a class="${classes}" href="${safeHref(opts.href)}"${dataAttrs(opts.data)}>${inner}</a>`
            : `<div class="${classes}"${dataAttrs(opts.data)}>${inner}</div>`,
    );
}
