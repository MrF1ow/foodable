/**
 * Destructive agent changes and how the household gets them back.
 *
 * An agent may delete, clear or overwrite without asking first. The price is
 * that every such change is recorded, with the rows as they were, and can be
 * undone for 24 hours. Each person has their own switch for the agents they
 * connected (off until they turn it on), the owner's household switch turns
 * every person's agents off at once, and an agent never does more than its
 * person's role can in the app.
 *
 * `withAgentAction` is the one guard a destructive tool goes through: it
 * checks the switches and the role, runs the write, and records the entry plus
 * a snapshot in the same transaction. `undoAgentAction` replays the snapshot. The snapshot
 * is a generic before-image of rows (`{ table, op, row }`), so no tool needs
 * its own undo code: it names the rows it is about to change and the module can
 * put them back. `captureCascade` names a row and records everything deleting
 * it would take with it or clear.
 *
 * Undo does not depend on the order a tool recorded its changes in. It puts
 * `deleted` rows back parents first, then restores `updated` rows, then
 * removes `inserted` rows children first, using the order of
 * `AGENT_SNAPSHOT_TABLES`. It never overwrites or removes data it did not
 * itself change: an updated row gets back only the columns the action changed
 * (a jsonb object key by key), and only while they still hold what the write
 * left, so a column or a key a person changed since is left alone; an inserted
 * row is only removed while it is still exactly what the write left (a person
 * who renamed or hid it since keeps it) and nothing points at it. A fridge
 * item whose food or amount the action changed is not put back once stock
 * movements have been written for it since, and a row that names a food (its
 * `food_id`, or a food's `generic_food_id` or `usual_product_id`) is not put
 * back onto a food that was merged away or deleted since the action began; a
 * food that was already archived then is exactly what the row pointed at, so
 * the row goes back. `updated_at` is the one
 * column never compared or restored: it is bookkeeping that every edit moves.
 * Anything else is a conflict the household is told about.
 *
 * The put-back runs as the member the agent acted as (or as the household for
 * the household token), whoever clicked Undo, so the tables whose policy is
 * "your own rows" take the rows back. What the module cannot see it cannot
 * capture: rows owned by another member that a policy hides from the acting
 * session, and tables that are not undoable at all (`recipe_favourites` is
 * one: a recipe delete cascades into every member's favourites). A tool whose
 * write can reach such rows must say so in the entry's summary (the cascade
 * report lists the tables), so the household is not told the whole action can
 * be undone when it cannot.
 */
/** The record as the activity list shows it: no snapshot, plus `canUndo`. */
export type AgentActionEntry = {
    id: string;
    householdId: string;
    memberId: string | null;
    connection: string;
    tool: string;
    summary: string;
    createdAt: string;
    undoExpiresAt: string;
    undoneAt: string | null;
    canUndo: boolean;
};

/**
 * What the owner's household-wide switch is called on Settings › AI
 * connections. The page, the MCP refusal, the guard's error and the server
 * instructions all read it from here, so an agent is never sent to a name the
 * page does not show.
 */
export const AGENT_DESTRUCTIVE_SETTING = "Any agent can delete";

/** What each person's own switch is called on the same page. */
export const AGENT_PERSONAL_SETTING = "Your agents can delete";
