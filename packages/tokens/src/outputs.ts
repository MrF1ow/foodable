// Where the generators write: the app's public/ folder. gen-tokens, gen-icons
// and the tests that compare the committed files with what they would write all
// resolve it from here, so they behave the same from any working directory.
import { join } from "node:path";

export const APP_PUBLIC = join(import.meta.dir, "../../../apps/server/public");
