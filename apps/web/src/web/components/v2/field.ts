/**
 * The design's Field (FigCraft 172366): a 48 px text box with a trailing icon.
 * Around the box this builder adds a label above and a hint or an error below;
 * the design draws only the box.
 *
 * A `<label>` wraps the label text and the box, so the text names the input with
 * no `for`/`id` pairing to keep in step. The hint or error sits outside it, in
 * the field's `<div>`: inside the label it would join the input's name. Classes
 * are `fd-field*`. An error marks the input
 * `aria-invalid` and is what the input is described by, in place of the hint
 * (with `keepHint`, beside it: both, the error first).
 * Styles: `public/app/v2/field.css`.
 */
import { cls, dataAttrs, esc, raw, type Html } from "./html.js";
import { icon, type IconName } from "./icon.js";

export type FieldOptions = {
    /** The input's id; the hint's and the error's ids come from it. */
    id: string;
    label: string;
    name: string;
    type?:
        | "text"
        | "email"
        | "password"
        | "search"
        | "number"
        | "tel"
        | "url"
        | "time"
        | "datetime-local"
        | "date";
    value?: string;
    placeholder?: string;
    autocomplete?: string;
    /** Phone keyboards: `none` stops the first letter being capitalised (a login). */
    autocapitalize?: "none" | "words";
    spellcheck?: boolean;
    minlength?: number;
    /** The most characters the box takes; the server keeps the same cap. */
    maxlength?: number;
    required?: boolean;
    disabled?: boolean;
    /** A number box's bounds and the step its value must sit on (`"any"` for none). */
    min?: number;
    step?: number | "any";
    /** Phone keyboards: the keypad a number box raises. */
    inputmode?: "numeric" | "decimal" | "text";
    /** Shown and copyable, not editable (a prompt to copy). */
    readonly?: boolean;
    /** Takes focus when the page renders (a field the person asked to edit). */
    autofocus?: boolean;
    /** A decorative icon at the end of the box (the eye of a password). */
    trailingIcon?: IconName;
    hint?: string;
    error?: string;
    /**
     * A hint that must stay while an error shows (a sentence the person needs
     * to read whatever happens): drawn under the error, and the input is
     * described by both. A script that clears the error leaves the hint.
     */
    keepHint?: boolean;
    /**
     * Keeps the label text as the input's accessible name but draws no label,
     * for a field that sits under a caps label of its own.
     */
    labelHidden?: boolean;
    className?: string;
    data?: Readonly<Record<string, string>>;
    /** `data-*` on the `<input>` itself (what a script watching the field reads). */
    inputData?: Readonly<Record<string, string>>;
    /**
     * A box that takes several lines (one value per line, so a value may hold a
     * comma). `rows` is how many lines show; it takes `value` as its text.
     */
    rows?: number;
    /** The id of a form the input belongs to, when it sits outside that form. */
    form?: string;
};

export function field(opts: FieldOptions): Html {
    const hint = opts.error && !opts.keepHint ? undefined : opts.hint;
    const describedBy =
        [opts.error && `${opts.id}-error`, hint && `${opts.id}-hint`]
            .filter(Boolean)
            .join(" ") || null;
    const multiline = opts.rows != null;
    const attrs = [
        `class="${cls("fd-field__input", multiline && "fd-field__input--multi")}"`,
        `id="${esc(opts.id)}"`,
        `name="${esc(opts.name)}"`,
        multiline ? `rows="${opts.rows}"` : `type="${opts.type ?? "text"}"`,
        !multiline && opts.value != null ? `value="${esc(opts.value)}"` : "",
        opts.placeholder != null
            ? `placeholder="${esc(opts.placeholder)}"`
            : "",
        opts.autocomplete != null
            ? `autocomplete="${esc(opts.autocomplete)}"`
            : "",
        opts.autocapitalize != null
            ? `autocapitalize="${opts.autocapitalize}"`
            : "",
        opts.spellcheck != null ? `spellcheck="${opts.spellcheck}"` : "",
        opts.minlength != null ? `minlength="${opts.minlength}"` : "",
        opts.maxlength != null ? `maxlength="${opts.maxlength}"` : "",
        opts.min != null ? `min="${opts.min}"` : "",
        opts.step != null ? `step="${opts.step}"` : "",
        opts.inputmode != null ? `inputmode="${opts.inputmode}"` : "",
        opts.form != null ? `form="${esc(opts.form)}"` : "",
        opts.required ? "required" : "",
        opts.disabled ? "disabled" : "",
        opts.readonly ? "readonly" : "",
        opts.autofocus ? "autofocus" : "",
        opts.inputData ? dataAttrs(opts.inputData).trim() : "",
        opts.error ? `aria-invalid="true"` : "",
        describedBy != null ? `aria-describedby="${esc(describedBy)}"` : "",
    ]
        .filter(Boolean)
        .join(" ");
    const input = multiline
        ? `<textarea ${attrs}>${esc(opts.value ?? "")}</textarea>`
        : `<input ${attrs}>`;
    const trailing = opts.trailingIcon
        ? `<span class="fd-field__icon" aria-hidden="true">${icon(opts.trailingIcon, 20)}</span>`
        : "";
    const note =
        (opts.error
            ? `<span class="fd-field__error" id="${esc(opts.id)}-error">${esc(opts.error)}</span>`
            : "") +
        (hint
            ? `<span class="fd-field__hint" id="${esc(opts.id)}-hint">${esc(hint)}</span>`
            : "");
    const label = opts.labelHidden
        ? `<span class="fd-visually-hidden">${esc(opts.label)}</span>`
        : `<span class="fd-field__label">${esc(opts.label)}</span>`;
    return raw(
        `<div class="${cls("fd-field", opts.error && "fd-field--invalid", opts.className)}"${dataAttrs(opts.data)}><label class="fd-field__control">${label}<span class="fd-field__box">${input}${trailing}</span></label>${note}</div>`,
    );
}
