import { expect, test } from "bun:test";
import { getAppCss, getAppJs, getAppV2Css, getAppV2Js } from "../widgets.js";
import {
    createHouseholdFormHtml,
    forbiddenDashboardHtml,
    notAllowedHtml,
    notFoundHtml,
    ownerFirst,
    refusalHtml,
} from "./loaders.js";

test("create-household form posts name fields and has no widgets", () => {
    const html = createHouseholdFormHtml();
    expect(html).toContain(
        '<form method="POST" action="/create-household" class="fd-auth__form">',
    );
    expect(html).toContain('name="household_name"');
    expect(html).toContain('name="display_name"');
    expect(html).toContain('placeholder="Household name"');
    expect(html).toContain('placeholder="Your name"');
    expect(html).toContain("Name your household");
    expect(html).toContain(
        '<h1 class="fd-visually-hidden">Create household</h1>',
    );
    expect(html).not.toContain("<iframe");
});

test("the gates are the Brand hero and one column: no bar, no Log out in a corner", () => {
    for (const html of [
        createHouseholdFormHtml(),
        forbiddenDashboardHtml(),
        notAllowedHtml(),
        notFoundHtml(),
    ]) {
        expect(html).toContain("fd-brand-hero__title");
        expect(html).toContain('<main id="main" class="fd-auth native">');
        expect(html).toContain('<body class="fd-body fd-auth-body">');
        expect(html).not.toContain("app-bar");
        expect(html).not.toContain("bottom-nav");
        expect(html).not.toContain("fd-bell");
    }
    // Only the pages for someone with no household offer Log out; a member who
    // is refused, or looks for a missing page, goes back to Today.
    expect(notAllowedHtml()).not.toContain("/logout");
    expect(notFoundHtml()).not.toContain("/logout");
    for (const html of [createHouseholdFormHtml(), forbiddenDashboardHtml()]) {
        expect(html).toContain('href="/logout"');
        expect(html).toContain('data-turbo="false"');
    }
});

test("a gate names what is missing and where to go", () => {
    const forbidden = forbiddenDashboardHtml();
    expect(forbidden).toContain("No household yet");
    expect(forbidden).toContain("Ask the owner for an invite code");
    expect(forbidden).not.toContain('href="/"');
    const refused = notAllowedHtml(
        "Only an owner or admin can change the household default.",
    );
    expect(refused).toContain("Not allowed");
    expect(refused).toContain(
        "Only an owner or admin can change the household default.",
    );
    expect(refused).toContain(
        '<a class="fd-btn fd-btn--primary" data-fd-btn href="/">',
    );
    expect(refused).not.toContain("Ask the owner for an invite code");
    expect(refused).not.toContain("No household yet");
    const missing = notFoundHtml();
    expect(missing).toContain("Page not found");
    expect(missing).toContain("It may have moved or been deleted");
    expect(missing).toContain(
        '<a class="fd-btn fd-btn--primary" data-fd-btn href="/">',
    );
    expect(notFoundHtml("Store")).toContain("Store not found");
    expect(notFoundHtml("Pair")).toContain("Pair not found");
});

test("gates load the shell's four assets, not the deleted marketing one, and escape what they show", async () => {
    await Promise.all([getAppCss(), getAppJs(), getAppV2Css(), getAppV2Js()]);
    const html = createHouseholdFormHtml("Enter a <name>.");
    expect(html).toMatch(
        /<link rel="stylesheet" href="\/app\.css\?v=[a-f0-9]{12}" data-turbo-track="reload" \/>/,
    );
    expect(html).toMatch(
        /<link rel="stylesheet" href="\/app-v2\.css\?v=[a-f0-9]{12}" data-turbo-track="reload" \/>/,
    );
    expect(html).toMatch(
        /<script src="\/app\.js\?v=[a-f0-9]{12}" defer data-turbo-track="reload"><\/script>/,
    );
    expect(html).toMatch(
        /<script src="\/app-v2\.js\?v=[a-f0-9]{12}" defer data-turbo-track="reload"><\/script>/,
    );
    expect(html).not.toContain("/styles.css");
    expect(html).not.toContain("<style>");
    expect(html).toContain(
        '<p class="fd-auth__error" role="alert">Enter a &lt;name&gt;.</p>',
    );
    expect(html).not.toContain("Enter a <name>");
    expect(html).toContain(
        '<div id="toast-region" class="toast-region" role="status" aria-live="polite" data-turbo-permanent></div>',
    );
});

test("a refusal is No household for someone with none and Not allowed for a member", () => {
    expect(refusalHtml(null)).toContain("No household yet");
    expect(refusalHtml(undefined)).toContain('href="/logout"');
    const member = { userId: "u1", role: "member" } as never;
    const refused = refusalHtml(member, "Not yours.");
    expect(refused).toContain("Not allowed");
    expect(refused).toContain("Not yours.");
    expect(refused).not.toContain("/logout");
});

test("gates stamp data-theme when preview asks", () => {
    const light = createHouseholdFormHtml(undefined, "light");
    const dark = createHouseholdFormHtml(undefined, "dark");
    expect(light).toContain('data-theme="light"');
    expect(dark).toContain('data-theme="dark"');
    expect(light).not.toBe(dark);
    expect(forbiddenDashboardHtml("light")).toContain('data-theme="light"');
    expect(notAllowedHtml(undefined, "dark")).toContain('data-theme="dark"');
    expect(notFoundHtml("Page", "dark")).toContain('data-theme="dark"');
});

test("ownerFirst puts the owner first and keeps the others in their order", () => {
    const people = [
        { name: "Adele", role: "admin" },
        { name: "Bob", role: "member" },
        { name: "Zed", role: "owner" },
        { name: "Cara", role: "member" },
    ];
    expect(ownerFirst(people).map((p) => p.name)).toEqual([
        "Zed",
        "Adele",
        "Bob",
        "Cara",
    ]);
    // Nothing is dropped or reordered when there is no owner in the list.
    expect(ownerFirst(people.slice(0, 2)).map((p) => p.name)).toEqual([
        "Adele",
        "Bob",
    ]);
    expect(people.map((p) => p.name)).toEqual(["Adele", "Bob", "Zed", "Cara"]);
});
