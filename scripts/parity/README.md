# Parity recordings

The tool recorder is retired. `bun run parity:record` recorded what the
TypeScript server did for every tool, on a throwaway Postgres seeded from
`seed.sql`, at one frozen Monday instant (`clock.sql`), into
`apps/api/tests/parity/goldens/`. That server is gone, so the command now prints
why and exits 2 (`apps/web/tests/parity/record.ts`), and `bun run
parity:fixtures` does the same (`fixtures.ts`). The tool goldens stay as
recorded: the api's `apps/api/tests/parity/test_parity.py` replays the same
calls and must match byte for byte, and a golden that seems wrong is a question
for the owner, never an edit by hand.

`bun run parity:pages` still records: it runs the web on the same seed and
frozen instant (`clock.sql`, the web's `apps/web/src/view/lib/clock.ts` and
`apps/web/src/view/lib/ids.ts`) and writes every GET page route to
`apps/web/tests/parity/pages/`.

## Where the commands run

`parity:pages` needs the seams on (as the retired recorders did), and the seams are off wherever `NODE_ENV=production` or `APP_ENV=production` is set (the images, or a shell given the deploy's variables). A recording made there would use the real clock and random ids, say it wrote the goldens and exit 0, and without `--out` it would replace the committed ones. So the command, and the recorder it starts, sets `FOODABLE_PARITY_RUN=1` and refuses to start when the seams would still be off: it prints which of `NODE_ENV` and `APP_ENV` is set, exits 1 and writes nothing (`apps/web/tests/parity/run-guard.ts`). Run them in a plain shell.

## Files

| file             | what                                                                                                                                               |
| ---------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| `seed.sql`       | one household: owner, admin, member, a person with no household; foods, fridge, groceries, recipes, plan, meals, notices                           |
| `clock.sql`      | the frozen clock for SQL (`now()`, `now_utc()`), deterministic `gen_random_uuid()` defaults and the pinned `TimeZone` (UTC); parity databases only |
| `calls.ts`       | every call the recorder makes: at least one success and one refusal per tool                                                                       |
| `domains.ts`     | the api domain of each tool (goldens keep `tool_schemas.json` per domain)                                                                          |
| `record.ts`      | `bun run parity:record`, retired: prints why and exits 2                                                                                           |
| `fixtures.ts`    | `bun run parity:fixtures`, retired the same way                                                                                                    |
| `page-routes.ts` | every page route `parity:pages` records, and its query cases                                                                                       |
| `pages.ts`       | `bun run parity:pages`                                                                                                                             |

## The database's timezone

`to_jsonb` and `::text` print every `timestamptz` in the session's `TimeZone`, and a Postgres cluster takes that from the `TZ` of the host that ran `initdb`. So the parity database pins it: `alter database … set timezone = 'UTC'` in `clock.sql`, again in `database.ts` (database settings are not copied from a template), and a recording made in New York, Tokyo or on a UTC runner is byte-identical (`goldens-fresh.test.ts` records under `TZ=Asia/Tokyo` and compares). The goldens show a row's time as `+00:00`, never `[local hh:mm]`. **The Python replay must pin its database the same way** (`alter database … set timezone = 'UTC'`), or its rows print in the host's zone and fail the gate.

## Call specs

`calls.ts` is data, so the Python replay reads the same calls from the goldens.
A call also carries `as` (who: `owner`, `admin`, `member`, `household` the bot's token, `nohome` a person with no household), `expect`, `flags` (`"off"` runs it with every flag at production's default, sharing off) and `switches`, see "The delete switches". A value in an argument is plain JSON or one of four forms:

- `{"$id": ["food", 3]}` the seed id `00000000-0000-4000-8000-<kind><n>`. Kinds, in order: `user household store section location food fridge line recipe ingredient plan meal mealitem notification share rule water weight override rulep client movement dismissal action allergen dislike planrule import`; `<kind>` is the 1-based index as two hex digits, `<n>` ten hex digits.
- `{"$date": n}` the household's local date (America/New_York) n days from the frozen day, `YYYY-MM-DD`.
- `{"$iso": secs}` the frozen instant plus `secs` seconds, as `YYYY-MM-DDTHH:MM:SS.sssZ`.
- `{"$ref": "name"}` a value an earlier call saved: `save: {name: "path.in.structuredContent"}`.

## Who may act for whom

The person rule is recorded, not assumed. 30 tools advertise another input schema to the household's bot token (`user_id` is required: "Writes: owner only; reads: any member"), and `calls.ts` has a section for it, with every call valid in every way but the person it names:

| token                 | names                                                    | recorded                                                                                                                                                                                                 |
| --------------------- | -------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| the bot (`household`) | a member (`user_id` = Mia)                               | a read answers with Mia's data (12 read tools, `lookup_barcode` and `export_all_data` too); a write is refused with the "only the person it acts for" text (the 16 write tools, `start_meal_import` too) |
| the bot               | the owner                                                | `log_water` and `log_meal` (also with `target_member`) write for the owner                                                                                                                               |
| the bot               | nobody, a person outside the household, an id nobody has | each is refused (`user_id` missing, "not a household member")                                                                                                                                            |
| a person's own token  | a member, as a peer                                      | the owner reads Mia's data (the same answer the bot gets); a member reads the owner's                                                                                                                    |
| a person's own token  | another person, for a write                              | refused as `oauth_mismatch` ("user_id must match the signed-in user"), for every write tool                                                                                                              |
| either                | `target_member` (11 tools)                               | another member is refused; the person it acts for passes; `user_id` and `target_member` that disagree are refused                                                                                        |

`calls.test.ts` derives the 30 tools from the recorded schemas, so a person-scoped tool added later cannot ship without these calls.

## The delete switches

Settings › AI connections has two switches for an agent that deletes: the owner's household-wide **Any agent can delete** (`households.household_preferences` key `agents.destructive_allowed`; unset reads as On) and each person's own **Your agents can delete** (`household_members.agents_can_delete`). A guarded tool (`TOOL_ACTIONS` in `apps/web/src/view/lib/permissions.ts`, the api's `core/permissions.py`) checks the household's first, then the person's role, then her own. The seed has the household's On, the owner's own On and every other person's Off.

A call (or a page request, `switches` on a route of `page-routes.ts`) can run under a different setting. `switches: { household: "off" }` turns the household's Off; `switches: { person: "on" }` turns the acting person's own On. The recorder sets it with plain SQL before the call's first snapshot and puts the seed's value back after its last (`apps/web/tests/parity/switches.ts`), so the switch is never one of the rows a call changed; the Python replay does the same two statements:

```sql
-- household "off", and back
update public.households set household_preferences = jsonb_set(coalesce(household_preferences, '{}'::jsonb), '{agents.destructive_allowed}', 'false'::jsonb);
update public.households set household_preferences = household_preferences - 'agents.destructive_allowed';
-- person "on" (the acting person), and back to the seed's value (true for the owner, false for everyone else)
update public.household_members set agents_can_delete = true where user_id = <her id>;
```

Recorded under the household's switch Off (the section "the household's delete switch Off" in `calls.ts`): every one of the 29 guarded tools, called by the owner on a row that is there, answers `AGENT_ACTIONS_OFF_TEXT` as a tool error and writes nothing, not even an `agent_actions` row; `list_notices` shows no notification as dismissable for everyone; and `/settings/ai-connections` is recorded for every signed-in viewer (`settings/ai-connections/household-off.<viewer>.html`). An admin or member who is let through a guarded tool does it with her own switch On (`person: "on"`), since the seed has it Off.

## Who may do what

The role rules (`can()` and `ROLE_ACTIONS`, in `apps/web/src/view/lib/permissions.ts`) are enforced in three places in the tools: the `TOOL_ACTIONS` guard, `ctx.require_can("<action>")` (the TS server's `requireCan`), and `ctx.caller_manager_household_id()` (its `callerManagerHouseholdId`) for the managers' tools. A port that weakens one passes every golden unless the rule is called both ways, so `calls.ts` has a section "role rules: who may do what": for every rule, a refusal for the lowest role that lacks the right (and the highest, when another lacks it too) and a success for the lowest role that has it. An admin is let through the stores' tools, the household's settings, store rules, another person's rules and a dismissal or snooze for everyone; a member is refused them, and snoozes only her own copy. A member or the owner acting on someone else's notification is told it belongs to someone else. Changing someone else's version of a recipe or their portions is the owner's: the admin and a member are refused. The actions every role holds (grocery, recipe, fridge, nutrition and food edits) are done by a member with her switch On.

`calls.test.ts` derives the list from the api's tool source (`role-rules.ts`: `TOOL_ACTIONS`, the `ctx.require_can` and `ctx.caller_manager_household_id` call sites, and `can()` for the three actions it aims at a person), and `goldens.test.ts` checks each refusal says the rule that refused it and each success wrote. A rule added later cannot ship without these calls.

## Normalization

Only ids and clock values are rewritten, so a real difference is never hidden:

- an id that is not in the seed becomes `{{id:N}}`, N by first sight in that call (arguments, then outcome, then rows, keys in sorted order);
- an ISO timestamp becomes `{{ts:±Nd HH:MM:SS|<form>}}`: days from the frozen local day, the household's wall time (so a daylight-saving change between two recordings moves nothing), and the form it was written in, e.g. `YYYY-MM-DDTHH:MM:SS+00:00`, `YYYY-MM-DDTHH:MM:SS.fffZ`, `YYYY-MM-DD HH:MM:SS+00`. A zone that is the household's own offset at that instant is written `[local hh:mm]` (also `hhmm`, `hh`), so the form does not change with the season; any other offset stays as written;
- a `YYYY-MM-DD` date becomes `{{date:±N}}` and "Nov 29" becomes `{{md:±N|<form>}}` (`Mon D`, `D Mon`, `Month D`, `DD Mon`), days from the frozen local day;
- a content hash in `auto:…` and `import:…` idempotency keys becomes `{{digest}}`, the HMAC of an export link `{{hmac}}` (both derive from a time; `apps/api/tests/fixtures/` pins how).

The form stays in the placeholder because it is part of what the app says: `…Z` and `…+00:00` are one instant and two strings, and a client sees the string. Only the clock value is erased, never how it is written, so a Python `isoformat()` with microseconds or a `-05:00` rendering fails the gate instead of passing it.

The text `A plan date must be a day like 2026-11-12.` is a literal in the app's source and stays as it is.

## Viewers

Five recorded for `tools/list` and `resources/list`: `household` (the bot token), `owner` (widgets on, goals set), `admin` (no goals, alcohol off, caffeine hidden), `member` (widgets off, a Chicago day, kilograms), `flags-off` (the owner with `mcp-share-links` off, as production runs).

What a tool answers also follows the person, so the admin and the member make calls that read their own state: the admin logs and edits a meal and reads her totals, goals and trends (the no-goals text, `has_goals: false`, `hidden_nutrients: ["caffeine"]`, no drink unit); the member starts a meal import (widgets off) and logs a meal (her goals, her progress).

## What a recording writes

What the retired tool recorder wrote (each protocol era ran in its own process), and the api's `test_parity.py` reads:

| path under `apps/api/tests/parity/goldens/` | holds                                                                                                                                                                                                                                                                                                                                                                       |
| ------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `<tool>.json` (107)                         | the tool's `tools/list` entry for each of the five viewers (`null` where that viewer does not have the tool), and every call: `as`, `expect`, `flags` and `switches` where it runs under them, the `spec`, the resolved `args`, the `outcome` (`result` or `error`) and the `rows` it changed (`inserted`, `updated` as `{key, changes: {column: [from, to]}}`, `deleted`)  |
| `lists/<viewer>.json`                       | the viewer's whole tool list (names in order, size in characters), `resources/list`, and every `resources/read` (a widget as its hash and size, a text resource in full)                                                                                                                                                                                                    |
| `domains/<domain>/tool_schemas.json`        | each tool's advertised `inputSchema` and `outputSchema`, per token kind (`household`, `user`)                                                                                                                                                                                                                                                                               |
| `oauth/discovery.json`                      | the six discovery documents, `/register` (accepted, a redirect outside the allowlist, a body that is not JSON) and a browser's `OPTIONS /register` preflight, each as `{status, headers, body}`: the body is the raw text the server wrote (key order and all), the headers are `content-type`, `cache-control`, `vary` and `access-control-*`, asked from a browser origin |
| `oauth/token-use.json`                      | every access token at the end of a run, secret as a short hash: its `last_used_at`, which the bearer check stamps as a session opens (outside any one call's rows)                                                                                                                                                                                                          |
| `protocol/envelope.json`                    | what the 2026-07-28 era adds to every result's `_meta` (the server's identity), kept out of each outcome                                                                                                                                                                                                                                                                    |
| `protocol/handshake.json`                   | the raw answer to the handshake, per era: `initialize` (2025-11-25: `protocolVersion`, `capabilities`, `serverInfo`, `instructions`) and `server/discover` (2026-07-28: `supportedVersions`, `capabilities`, `instructions`, `resultType`, `ttlMs`, `cacheScope`, `_meta`); `instructions` is `SERVER_INSTRUCTIONS` byte for byte                                           |
| `protocol/lists.json`                       | what each `tools/list`, `resources/list` and `resources/read` carries besides its entries (`resultType`, `ttlMs`, `cacheScope`, `_meta`), grouped by the viewers it went to                                                                                                                                                                                                 |

A value both protocol eras agree on is stored once; one they disagree on is stored as `{"by_era": {...}}`. Today none disagrees, except each call's `envelope`: the fields of its result besides the tool's payload (`content`, `structuredContent`, `isError`, `_meta`), which the 2026-07-28 era adds `resultType: "complete"` to (`null` for a JSON-RPC error, which `outcome` holds).

**What an agent is shown keeps the server's own key order.** The MCP client reorders keys and drops fields it does not know, so the recorder read each answer off the wire before the client saw it (`mcp-driver.ts`). A tool's `tools/list` entry, its `inputSchema` and `outputSchema` (so `inputSchema.properties` lists a tool's arguments as the server does: `add_fridge_item` starts `location_id, kind, amount`), the `resources/list` entries, the handshake and the list envelopes are written in that order. Everything else in a golden has sorted keys (`canonical()` in `goldens.ts`; `ordered(…)` marks the parts that keep the server's). A port is byte-equal to them or it is not. `serverInfo.version` is `package.json`'s version, so a release PR re-records the goldens.

A call's `rows` come from a snapshot of every table before and after it, minus infrastructure no tool reports (rate limits, bans, login handshakes, the flag tables; each reason is in `snapshot.ts`). `tool_analytics` rows are kept without `invoked_at` and `duration_ms` (the real clock), and `oauth_tokens` with the token shown as a short hash. A person's `last_seen_at` is left out (the site middleware stamps it on a web request, not a tool).

`bun run parity:pages` writes `apps/web/tests/parity/pages/<path>.<viewer>.html` for the owner, the admin (the managers' rights, none of the owner's, no goals: the first-run Today and Trends), a member and a signed-in person with no household, and `anon` (no cookie) for the pages a signed-out visitor sees in full: `/` (every app path answers the same sign-in page; there is no `/login` route), the public `/s/:file` share pages and `/authorize`. Every other route is asked for with no cookie too, and `signed-out.json` keeps what it answered by file name: the request path, the first line and the sha256 and length of the normalized body (the sign-in page, one hash, or a redirect: `/settings/display`, `/settings/export`, `/settings/household-settings`, `/logout`, `/nutrition/layout`).

The web's own data routes are recorded the same way for the owner and a member: the log sheet's JSON (`/api/log/search`, `/api/log/meal/:id`, `/api/foods/search`, with a search word, a brand, a barcode and meal ids), `/share/probe`, `/logout` (its redirect and its `set-cookie`, not the session) and `/nutrition/layout` (a redirect). `/avatars/:userId` keeps its status and headers and, in place of the image, `sha256=… bytes=…` (the seed gives Adam Admin a 1×1 picture). The body of a JSON route is its text, after the first line. `/authorize` is recorded as `authorize/<case>.<viewer>.html`: `valid` (the sign-in page for the seed's registered client; the owner gets the same page, since there is no separate consent step) and one refusal per way it says no (`unknown-client`, `bad-redirect`, `no-challenge`, `wrong-method`, `wrong-type`, `missing-state`). The first line is `<!-- parity: status=… content-type=… [location=…] cache-control=… content-security-policy=… x-frame-options=… x-content-type-options=… referrer-policy=… vary=… [route-specific headers] -->`: the static security headers are part of what a page answers. `.flag-on.html` is the same page with `mcp-share-links` on, kept only where it differs. A request that changed rows also has `<path>.<viewer>.rows.json`, and a query that changes a page has its own `<path>/<name>.<viewer>.html` (see "Replaying the pages" and "The page queries" below). `assets.json` holds each asset's size and sha256.

## Replaying the pages

A page golden is what the app answered at that point of one run, not what a request answers on its own. A replay that renders one page alone (the natural shape of a test per page) disagrees with a correct port. To reproduce the goldens, replay the run:

1. **One process, one database.** Migrate and seed a database (`seed.sql`, `clock.sql`), start the app once, and make every request of one flag state against it. `mcp-share-links` off and on are two runs, each in a fresh process on a fresh database (the on run adds `.flag-on` files only where it differs).
2. **The viewer order.** `owner`, `admin`, `member`, `nohome`, `anon` (`PAGE_VIEWERS`). A signed-out visitor is asked for every request, after the four signed-in viewers.
3. **The file order.** Within a viewer, the requests in the order of their golden file names, sorted as strings (`pageRequests()`; a named query case sorts right after its route's default page). The id seam's call index is the request's position in the whole run, counted over all viewers; each request resets the id counter, and the limiter's clock moves two minutes a request.
4. **Assets last.** The asset hashes (`assets.json`) are taken after every page, in the flag-off run only.

Two things make a page depend on the requests before it:

- **The asset `?v=` hashes.** Every `<link>` and `<script>` for `/app.css`, `/app.js`, `/app-v2.css` and `/app-v2.js` carries `?v=<content hash>`, and the app hashes the four files the first time something needs them: boot (`warmWidgets`), rendering the sign-in page (`renderLoginPage`) or serving an asset. The run imports the app instead of booting it, so the recorder hashes the four before the first request. On 767f9128 the owner's `authorize/valid` did it, the web's sign-in page sorting before every app page; now that the api serves `/authorize`, that page is the api's redirect to `/login?ls=` and hashes nothing. A page rendered in a fresh process before any of these has bare hrefs, and so does a replay that skips the recorder's warm-up. The lazy scanner chunk is not warmed (the goldens never had its `?v=`). The hash is a function of the file's bytes, so a port that serves other bytes changes every page.
- **The notification sync and mark-read.** The first signed-in request that reads a household's notifications brings them up to date and inserts them (21 rows, `foods/by-barcode/0000000000000.owner.rows.json`: the first request of the run to do so, which depends on the file order), and `/notifications` marks what it shows as read (`notifications.<viewer>.rows.json`). Every page after that draws the bell without its unread dot, and a page before it draws the dot. A replay in another order, or one that skips `/notifications`, shows the dot on different pages.

**The rows a page writes are recorded too.** A request's `rows` are what changed since the request before it, taken from the same snapshot a tool call's are (every table before and after, minus the infrastructure `snapshot.ts` lists), written by the same normalizer (`normalizeRows` in `goldens.ts`), as `<path>.<viewer>.rows.json` beside the page (`.flag-on.rows.json` where the flag changes them; a signed-out visitor's rows are in `signed-out.json`). A page with no rows file wrote nothing, and a port that writes where the server does not, or the other way round, differs. Today four requests write: the first notification sync (`notifications` inserted), `/notifications` as the owner, the admin and a member (`read_at` set on what the inbox lists), and the barcode search `/api/foods/search?q=0096619000013` (`food_cache` filled from the stubbed Open Food Facts).

**Decided:** the order is written down, not removed. Making each page independent of the order would mean changing the app (hash the assets at start, sync notifications outside the page), which the production code may not do here; the contract above is the smaller safe change, and it is checked: `goldens-fresh.test.ts` records the pages again and compares every file, rows files included.

## The page queries

The route table records each page at its default query string and again for each query that changes what it shows, as `<path>/<name>.<viewer>.html`, with seeded ids (`{user:3}`, `{day:2}`, see `page-routes.ts`). The viewers are those it differs for: the owner always; the admin and a member where her view differs (a version, a sheet with controls, another person's data); a person with no household where the query names another person. `/settings/ai-connections` is also recorded with the household's delete switch Off (`household-off`, see "The delete switches"), for every signed-in viewer.

| page                        | queries recorded                                                                                                                               |
| --------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| `/`                         | `?member=` (Mia, and a stranger's id), `?date=`                                                                                                |
| `/trends`                   | `?member=` (Mia, the owner, a stranger), `?range=` (7, 90, 365), `?month=` (read and ignored)                                                  |
| `/notifications`            | `?bucket=personal`, `?bucket=household`                                                                                                        |
| `/recipes`                  | `?q=`, `?filter=` (one and two), `?plan_date=`                                                                                                 |
| `/recipes/:id`              | `?member=` (Mia's version, the owner's, a stranger), `?cook=1` (also with `member=`), `?ingredient=`, `?add=1`, `?plan=1&date=`, `?imported=1` |
| `/recipes/:id/cook/preview` | `?servings=` (2, 0, 1000) and, for a version, `/:version?servings=`                                                                            |
| `/recipes/:id/compare`      | `?make=`                                                                                                                                       |
| `/kitchen/fridge`           | `?item=`, `?add=1`                                                                                                                             |
| `/kitchen/groceries`        | `?line=`, `?put-away=1`, `?store=` (one and two)                                                                                               |
| `/kitchen/usuals`           | `?store=`, `?q=`, `?food=`; `/kitchen/usuals/add/barcode/:code?store=`                                                                         |
| `/settings/saved`           | `?q=`; `/settings/household/items?q=` redirects with it                                                                                        |

Some cases answer what the default does, on purpose: a member who asks for her own version, a person with no household who asks for anyone's, and `?month=` (the page reads it and has no month card). Each is a refusal or an ignored input a port must also ignore; `pages.test.ts` lists them.

## The seams

- `apps/web/src/view/lib/clock.ts`: `now()` is the wall clock unless `FOODABLE_PARITY_NOW` is set to an instant. Timers (deadlines, TTL caches, rate-limit windows, cookie expiry) keep the real clock.
- `apps/web/src/view/lib/ids.ts`: `newId()` is `crypto.randomUUID()` unless `FOODABLE_PARITY_IDS` is exactly `1`, and then `uuid5("887d0ea7-3a11-5c73-9e62-07b97e42f916", "<call>#<n>")`; `secretBytes(n)` does the same for a share link's and an invite's token. The recorder calls `setParityCall(i)` before call `i`.
- SQL: `clock.sql` shadows `now()` and `gen_random_uuid()` in the parity database only (see the file). The production statements are unchanged. A row whose id has version nibble `0` was named by that default, not by `newId()`; the recorder prints the tables where that happens (none today).

**Only in a test or a parity run.** A seam is honoured only when the process is a test (`bun test` sets `NODE_ENV=test`) or a parity run (the scripts set `FOODABLE_PARITY_RUN=1`), and never when `APP_ENV` or `NODE_ENV` is `production` (the images set them). In the service the variables are ignored, and `apps/web/src/index.ts` refuses to start when one is set (`apps/web/src/view/lib/parity-seams.ts`): ids and share-link and invite tokens that repeat after every restart would collide and be guessable. The api keeps the same rule for its own seam variables (`apps/api/foodable_api/core/clock.py`).

**The exception: SQL functions pinned to `search_path = ''`.** `clock.sql` shadows `now()` in the `public` schema, which a `SECURITY DEFINER` function with an empty `search_path` never reads: its `now()` is `pg_catalog.now()`, the real clock. Today that is `rotate_household_mcp_token` (`household_mcp_tokens.issued_at`, `db/migrations/20260919140100_household_mcp_token.sql`) and `sync_auth_user_to_public_users` (`20261101120000_users.sql`). No recorded call reaches either, and the migrations stay untouched; a recording that adds a call to one would carry the real time in that column, so its golden must be made without that column or `clock.sql` must replace the function.

Ids a writer names (rather than the column default) matter wherever a reader orders by `created_at, id`: meals, meal items, goal days, water, weight, share links and the one-off plan a moved repeat day makes now pass `newId()`; every other writer already named its ids.

## Checks that guard the recordings

`apps/web/tests/parity/`: `goldens.test.ts` (what is recorded, and that every clock placeholder keeps its form), `normalize.test.ts` (distinct written forms of one instant stay distinct), `goldens-fresh.test.ts` (a new page recording matches the committed one, and so does one made on a host in Tokyo; each runs on its own Postgres), `pages.test.ts` (every route that can answer a GET, `all()` and `on()` ones included, is a page with goldens or listed as not one), `fixtures.test.ts`, `calls.test.ts` (every tool has an ok and a refused call, the person rule, the role rules and the household's Off state), `run-guard.test.ts` (a recording refuses to start where the seams are off) and `docs.test.ts` (this README names every SQL function that escapes the clock seam, and the foodable-test skill names the parity commands). `apps/web/src/view/lib/parity-seams.test.ts` pins where the seams may work.
