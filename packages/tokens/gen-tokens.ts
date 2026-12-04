// Writes the token stylesheets from packages/tokens/src/tokens.ts, into
// apps/server/public/ and packages/widgets/src/:
//
//   bun run gen:tokens
//
// packages/tokens/src/tokens.test.ts and tokens-v2.test.ts fail when a committed file
// differs from what this would write, so an edit to a stylesheet instead of the module is caught.
import {
    renderBrandCss,
    renderTokensCss,
    renderV2TokensCss,
    renderWidgetV2TokensCss,
} from "./src/tokens.js";
import { APP_PUBLIC, WIDGETS_SRC } from "./src/outputs.js";

// Each output: its folder, the path under it, and the name it is reported by.
const OUTPUTS: [string, string, string, () => string][] = [
    [WIDGETS_SRC, "shared/tokens.css", "packages/widgets/src", renderTokensCss],
    [APP_PUBLIC, "app/brand.css", "apps/server/public", renderBrandCss],
    [APP_PUBLIC, "app/v2/tokens.css", "apps/server/public", renderV2TokensCss],
    [
        WIDGETS_SRC,
        "shared/v2/tokens.css",
        "packages/widgets/src",
        renderWidgetV2TokensCss,
    ],
];

for (const [dir, path, shown, render] of OUTPUTS) {
    await Bun.write(`${dir}/${path}`, render());
    console.log(`wrote ${shown}/${path}`);
}
