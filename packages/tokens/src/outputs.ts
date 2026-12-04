// Where the generators write: the app's public/ folder and the widgets' sources.
// gen-tokens, gen-icons and the tests that compare the committed files with what
// they would write all resolve them from here, so they behave the same from any
// working directory.
import { join } from "node:path";

export const APP_PUBLIC = join(import.meta.dir, "../../../apps/server/public");
export const WIDGETS_SRC = join(import.meta.dir, "../../widgets/src");
