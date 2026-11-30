// Writes the token stylesheets from packages/tokens/src/tokens.ts, into apps/server/public/:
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
import { APP_PUBLIC } from "./src/outputs.js";

// Paths are relative to the app's public/ folder.
const OUTPUTS: [string, () => string][] = [
    ["widgets/src/shared/tokens.css", renderTokensCss],
    ["app/brand.css", renderBrandCss],
    ["app/v2/tokens.css", renderV2TokensCss],
    ["widgets/src/shared/v2/tokens.css", renderWidgetV2TokensCss],
];

for (const [path, render] of OUTPUTS) {
    await Bun.write(`${APP_PUBLIC}/${path}`, render());
    console.log(`wrote apps/server/public/${path}`);
}
