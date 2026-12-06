/** A share token is 32 random bytes in base64url. */
const TOKEN = "[A-Za-z0-9_-]{43}";
const PAGE_PATH = new RegExp(`^/s/(${TOKEN})(?:\\.json)?$`);
/**
 * Whether a pasted link has the shape of a Foodable share link (a path of
 * `/s/<token>` or `/s/<token>.json`), on any host and scheme. The household
 * app uses it to send such a link to this importer instead of reading it as a
 * recipe website; `parseSharedRecipeInput` then decides whether it may be
 * fetched, and says why not when it may not.
 */
export function looksLikeSharedRecipeLink(raw: string): boolean {
    try {
        return PAGE_PATH.test(new URL(raw.trim()).pathname);
    } catch {
        return false;
    }
}
