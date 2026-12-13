// Recipes list: the search field. Typing filters the rows on the page (the
// server stays the source on load and on Enter), reads "N of M recipes" in the
// heading and shows the clear X; a pasted recipe link swaps the
// lead icon for the link, shows Go and hides the filter, and Enter or Go posts
// the link to /recipes/import through the page's own import form.
const bound = new WeakSet();

function isLink(text) {
    return /^https?:\/\/\S+$/i.test(String(text ?? "").trim());
}

function bindSearch(form) {
    if (bound.has(form)) return;
    bound.add(form);
    const input = form.querySelector(".fd-search-field__input");
    const box = form.querySelector(".fd-search-field");
    const go = form.querySelector("[data-fd-recipes-import-go]");
    const importForm = document.querySelector("[data-fd-recipes-import]");
    const clearButton = form.querySelector("[data-fd-search-clear]");
    if (!(input instanceof HTMLInputElement) || !box) return;
    const section = document.querySelector("[data-fd-recipes-total]");
    const label = section?.querySelector(".fd-section-header__label");
    const count = section?.querySelector(".fd-section-header__count");
    const total = Number(section?.getAttribute("data-fd-recipes-total"));
    // The heading the server drew, to put back when the field is emptied.
    const headLabel = label ? label.textContent : "";
    const headCount = count ? count.textContent : "";

    function sync() {
        const link = isLink(input.value);
        if (link) box.setAttribute("data-link-detected", "");
        else box.removeAttribute("data-link-detected");
        if (go) go.hidden = !link;
        if (clearButton) clearButton.hidden = input.value === "";
        return link;
    }

    // Typing narrows "All recipes" to "N of M recipes" for the rows left, as
    // the server's answer to Enter does; emptying the field restores it.
    function head(narrowed, shown) {
        if (!label) return;
        if (narrowed && Number.isFinite(total)) {
            label.textContent = `${shown} of ${total} recipes`;
            if (count) count.hidden = true;
        } else {
            label.textContent = headLabel;
            if (count) {
                count.textContent = headCount;
                count.hidden = false;
            }
        }
    }

    function importLink() {
        const url = input.value.trim();
        const target = importForm?.querySelector('input[name="url"]');
        if (!importForm || !target) return;
        target.value = url;
        importForm.requestSubmit();
    }

    input.addEventListener("input", () => {
        const link = sync();
        const text = input.value.trim().toLowerCase();
        let shown = 0;
        for (const row of document.querySelectorAll(".fd-recipes-row")) {
            const title = row.querySelector(".fd-item-row__title");
            row.hidden =
                !link &&
                text !== "" &&
                !(title?.textContent ?? "").toLowerCase().includes(text);
            if (!row.hidden) shown += 1;
        }
        head(!link && text !== "", shown);
    });
    form.addEventListener("submit", (event) => {
        if (!isLink(input.value) || !importForm) return;
        event.preventDefault();
        importLink();
    });
    form.addEventListener("click", (event) => {
        if (!event.target.closest?.("[data-fd-search-clear]")) return;
        input.value = "";
        sync();
        form.requestSubmit();
    });
    sync();
}

// A day as the Log sheet's rows read it: Today, Tomorrow, or "Wed 11 Nov".
const MONTHS = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
];
const WEEKDAYS = [
    "Sunday",
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
];

function dayLabel(day, today) {
    const at = new Date(`${day}T00:00:00Z`);
    if (Number.isNaN(at.getTime())) return day;
    if (day === today) return "Today";
    const next = new Date(`${today}T00:00:00Z`);
    next.setUTCDate(next.getUTCDate() + 1);
    if (day === next.toISOString().slice(0, 10)) return "Tomorrow";
    return `${WEEKDAYS[at.getUTCDay()].slice(0, 3)} ${at.getUTCDate()} ${MONTHS[at.getUTCMonth()].slice(0, 3)}`;
}

// The importer's first landing on a draft asks before anything leaves it: the
// "Discard this recipe?" sheet opens instead (Keep editing closes it; Discard
// posts the discard route). It holds a link click, a Turbo visit that is not
// a link click, and a form that leaves (a GET to another path, Log out). The
// page's own actions go through: a form posting under the recipe's own path
// (Save, the menu's Discard, the ingredient ⋯ actions) and a visit back to
// this same page. The browser's back button and a closed tab cannot be held
// reliably, so they are not tried; the sheet's words hold for every path.
// The sheet is only on that landing, so every handler is inert elsewhere.
let leaveGuarded = false;
let ownSubmit = false;
let discarding = false;

function leaveSheet() {
    return document.getElementById("fd-recipe-leave-sheet");
}

function openLeaveSheet(sheet) {
    if (!sheet.open) sheet.showModal();
}

// Where a form posts, as a path: its submitter's `formaction` wins.
function formPath(form, submitter) {
    const action =
        (submitter && submitter.formAction) ||
        form.action ||
        form.getAttribute("action") ||
        "";
    try {
        return new URL(action, "http://fd.invalid").pathname;
    } catch (_) {
        return "";
    }
}

// The recipe's own routes: the sheet's discard form posts under them.
function ownPrefix() {
    const form = document.getElementById("fd-recipe-leave-form");
    const path = form ? formPath(form, null) : "";
    return path.endsWith("/discard")
        ? path.slice(0, path.length - "discard".length)
        : null;
}

function isDiscardPath(path) {
    return /\/discard$/.test(path) && path.startsWith("/recipes/");
}

function guardLeaving() {
    if (leaveGuarded) return;
    leaveGuarded = true;
    document.addEventListener(
        "click",
        (event) => {
            const sheet = leaveSheet();
            if (!sheet || event.defaultPrevented || event.button !== 0) return;
            if (
                event.metaKey ||
                event.ctrlKey ||
                event.shiftKey ||
                event.altKey
            ) {
                return;
            }
            const link =
                event.target instanceof Element
                    ? event.target.closest("a[href]")
                    : null;
            if (!link || sheet.contains(link)) return;
            const target = link.getAttribute("target");
            if (target && target !== "_self") return;
            if (link.hasAttribute("download")) return;
            const href = link.getAttribute("href") || "";
            if (href === "" || href.startsWith("#")) return;
            event.preventDefault();
            event.stopPropagation();
            openLeaveSheet(sheet);
        },
        true,
    );
    document.addEventListener(
        "submit",
        (event) => {
            const form = event.target;
            if (!form || !form.getAttribute) return;
            const path = formPath(form, event.submitter);
            // A discard, from the sheet or the menu, is the page's own, and
            // Turbo's back button must not bring the deleted draft back.
            if (isDiscardPath(path)) discarding = true;
            const sheet = leaveSheet();
            if (!sheet || sheet.contains(form)) {
                if (sheet) ownSubmit = true;
                return;
            }
            const own = ownPrefix();
            if (own && path.startsWith(own)) {
                ownSubmit = true;
                return;
            }
            const method = (form.method || "get").toLowerCase();
            const leaves =
                path === "/logout" ||
                (method === "get" && path !== location.pathname);
            // Any other form (a log sheet's water, the bell) is the person
            // acting: it is sent, and its redirect is let through too.
            if (!leaves) {
                ownSubmit = true;
                return;
            }
            event.preventDefault();
            event.stopPropagation();
            openLeaveSheet(sheet);
        },
        true,
    );
    document.addEventListener("turbo:before-visit", (event) => {
        const sheet = leaveSheet();
        if (!sheet) return;
        if (ownSubmit) {
            ownSubmit = false;
            return;
        }
        const url = event.detail && event.detail.url;
        try {
            if (new URL(url, location.href).pathname === location.pathname) {
                return; // our own 303 back to this page
            }
        } catch (_) {
            return;
        }
        event.preventDefault();
        openLeaveSheet(sheet);
    });
    document.addEventListener("turbo:submit-end", (event) => {
        if (event.detail && event.detail.success === false) {
            ownSubmit = false;
            discarding = false;
        }
    });
    document.addEventListener("turbo:load", () => {
        ownSubmit = false;
        if (!discarding) return;
        discarding = false;
        if (typeof Turbo !== "undefined" && Turbo.cache) Turbo.cache.clear();
    });
}

// The Log sheet: "Log for N" counts the ticked people (and is off at none), and
// a day picked in the Day or Through row is what that row reads. The rows are
// plain date inputs under the words, so the form posts with no script.
const boundLogs = new WeakSet();

// A person's portions as the Log sheet's frame reads them: halves, thirds and
// quarters as fractions ("1½"), any other amount as its number. The same table
// as formatFractionAmount (src/web/pages/v2/amount-text.ts), which draws the
// figure on the server.
const PORTION_FRACTIONS = [
    [1 / 4, "¼"],
    [1 / 3, "⅓"],
    [1 / 2, "½"],
    [2 / 3, "⅔"],
    [3 / 4, "¾"],
];

function fractionText(text) {
    const amount = Number(text);
    if (text === "" || !Number.isFinite(amount) || amount <= 0) return text;
    const whole = Math.floor(amount);
    const part = amount - whole;
    if (part < 0.005) return String(whole);
    const hit = PORTION_FRACTIONS.find((f) => Math.abs(part - f[0]) < 0.01);
    if (!hit) return String(amount);
    return whole > 0 ? whole + hit[1] : hit[1];
}

function bindLog(form) {
    if (boundLogs.has(form)) return;
    boundLogs.add(form);
    // The stylesheet shows the portions as fractions only while this runs: with
    // no script the number input shows, so what a person typed is what they see.
    form.setAttribute("data-fd-log-ready", "");
    const submit = document.querySelector(
        '[data-fd-log-submit][form="' + form.id + '"]',
    );
    const today = form.getAttribute("data-today") || "";
    function count() {
        if (!submit) return;
        let n = 0;
        for (const box of form.querySelectorAll('input[name="person"]')) {
            if (box.checked) n += 1;
        }
        const text = submit.querySelector(".fd-btn__label") || submit;
        text.textContent = "Log for " + n;
        submit.disabled = n === 0;
    }
    form.addEventListener("input", (event) => {
        // The stepper's buttons and typing both fire `input` on the number.
        const target = event.target;
        const name =
            target && target.getAttribute ? target.getAttribute("name") : null;
        if (!name || name.indexOf("portions_") !== 0) return;
        const shown = target
            .closest(".fd-item-row")
            ?.querySelector("[data-fd-portions-shown]");
        if (shown) shown.textContent = fractionText(target.value);
    });
    form.addEventListener("change", (event) => {
        const target = event.target;
        if (!target || !target.getAttribute) return;
        if (target.getAttribute("name") === "person") {
            count();
            return;
        }
        const through = target.hasAttribute("data-fd-log-through");
        if (!through && !target.hasAttribute("data-fd-log-day")) return;
        const words = target
            .closest(".fd-item-row")
            ?.querySelector(".fd-item-row__value");
        if (!words) return;
        words.textContent =
            target.value === ""
                ? through
                    ? "Just that day"
                    : "Pick a day"
                : dayLabel(target.value, today);
    });
    form.addEventListener("click", (event) => {
        // The input lies over its row, so a press on the row asks for the picker.
        const target = event.target;
        // A tap on the fractions ("1½") is a tap on the number behind them.
        const figure = target?.closest?.("[data-fd-portions-shown]");
        if (figure) {
            figure.parentElement
                ?.querySelector('input[name^="portions_"]')
                ?.focus();
            return;
        }
        if (
            target?.hasAttribute?.("data-fd-log-day") ||
            target?.hasAttribute?.("data-fd-log-through")
        ) {
            try {
                target.showPicker?.();
            } catch (_) {
                // Not allowed here: the input's own press still works.
            }
        }
    });
    count();
}

// The cook sheet's chips under "Ate it logs a portion for": each person rides in
// the form as a hidden `person` field that posts only while their chip is on.
// The chip group fires `change` (it bubbles) with the values that are on
// (src/web/client/v2/chips.js). The fields start right, so the form posts with no script.
const boundCooks = new WeakSet();

function bindCook(form) {
    if (boundCooks.has(form)) return;
    boundCooks.add(form);
    form.addEventListener("change", (event) => {
        const group = event.target;
        if (!group?.hasAttribute?.("data-fd-cook-people")) return;
        const on = new Set(event.detail?.values || []);
        for (const field of form.querySelectorAll(
            "input[data-fd-cook-person]",
        )) {
            field.disabled = !on.has(field.value);
        }
    });
}

FoodableApp.onLoad((root) => {
    for (const form of root.querySelectorAll("[data-fd-cook-form]")) {
        bindCook(form);
    }
    for (const form of root.querySelectorAll("[data-fd-log-form]")) {
        bindLog(form);
    }
    for (const form of root.querySelectorAll("[data-fd-recipes-search]")) {
        bindSearch(form);
    }
    guardLeaving();
});
